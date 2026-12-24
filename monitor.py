"""Public-feed monitoring. All account credentials are supplied locally."""
import argparse
import asyncio
import logging
import os
import re
import sys
import hashlib
import json
import time
from pathlib import Path

from core import Entry, Store, plain, topic
from settings import ConfigState, FEEDS, CHANNELS, http_url, select_chats

log = logging.getLogger("forum-watch")
NS_CATEGORIES = {"daily":"日常","tech":"技术","info":"情报","review":"测评","trade":"交易",
                 "carpool":"拼车","promotion":"推广","life":"生活","dev":"Dev","photo-share":"贴图",
                 "exposure":"曝光","sandbox":"沙盒"}
URL_RE = re.compile(r"https?://[^\s<>]+")
DATA = Path(os.getenv("DATA_DIR", "data"))

def tg_entry(msg, chat=None):
    # Telegram text_url entities preserve original links even when only the title is visible.
    text = getattr(msg, "raw_text", "") or ""
    urls = []
    title = ""
    for ent, label in getattr(msg, "get_entities_text", lambda: [])():
        url = getattr(ent, "url", None) or (label if label.startswith("https://") else "")
        if topic(url):
            urls.append(url)
            title = title or label
    urls.extend(URL_RE.findall(text))
    author = ""
    if title and " 在 " in text and " 中发帖" in text:
        author = text.split(" 在 ", 1)[0].strip()
    for url in urls:
        url = url.rstrip(".,，。)）")
        recognized = topic(url)
        if recognized and (chat is None or recognized[0] == chat.site):
            return Entry(url, title or text.split("\n", 1)[0], text, author=author, source="tg",
                         rule_keys=chat.rule_keys if chat else (), label=chat.site if chat else "")
    if chat is not None and text.strip() and getattr(msg, "id", 0) > 0:
        return Entry(f"https://t.me/{chat.username}/{msg.id}", text.splitlines()[0][:180],
                     text, source="tg", site=f"tg:{chat.id}", ident=str(msg.id),
                     rule_keys=((chat.site,) + chat.rule_keys), label=f"TG @{chat.username}")
    return None

def rss_entry(item, site=None, feed_url=None):
    url = str(item.get("link") or "")
    recognized = topic(url)
    tags = item.get("tags", [])
    category = tags[0].get("term", "") if tags else ""
    title, body = plain(item.get("title")), plain(item.get("summary") or item.get("description"))
    author = plain(item.get("author"))
    if site is None or site in FEEDS:
        if not recognized or (site is not None and recognized[0] != site):
            return None
        if recognized[0] == "NS":
            category = NS_CATEGORIES.get(category, category)
        return Entry(url, title, body, plain(category), author, "rss")
    # GUID is preferred for feed-local dedupe. Do not fetch linked pages.
    guid = str(item.get("id") or item.get("guid") or url).strip()
    if not guid or not (title or body):
        return None
    if not http_url(url):
        url = feed_url if http_url(feed_url) else ""
    if not url:
        return None
    ident = hashlib.sha256(guid.encode("utf-8")).hexdigest()
    return Entry(url, title, body, plain(category), author, "rss",
                 site=site, ident=ident, label=site)


async def rss_loop(store, site, url, interval, client):
    import feedparser
    delay = interval
    # Preserve original baseline keys when upgrading existing installations;
    # a changed feed URL starts a new baseline.
    suffix = "" if FEEDS.get(site) == url else ":" + hashlib.sha256(url.encode()).hexdigest()[:16]
    key = f"rss:init:{site}{suffix}"
    headers = {"User-Agent": "ForumWatch/2.0 (personal RSS reader)"}
    while True:
        try:
            r = await client.get(url, headers=headers, follow_redirects=True)
            if r.status_code == 304:
                delay = interval
            elif r.status_code in (403, 429, 503):
                retry = r.headers.get("Retry-After", "")
                delay = max(300, min(7200, delay * 2), int(retry) if retry.isdigit() else 0)
                log.warning("RSS %s HTTP %s; retry in %ss", site, r.status_code, delay)
            else:
                r.raise_for_status()
                parsed = feedparser.parse(r.content)
                if parsed.bozo or not parsed.version:
                    raise ValueError("invalid RSS")
                first = store.get(key) is None
                entries = [e for x in parsed.entries if (e := rss_entry(x, site, url))]
                if not entries:
                    log.warning("RSS %s no recognized items; treating as unknown", site)
                else:
                    for e in reversed(entries):
                        store.ingest(e, baseline=first)
                    store.set(key, "1")
                    if "etag" in r.headers: headers["If-None-Match"] = r.headers["etag"]
                    if "last-modified" in r.headers: headers["If-Modified-Since"] = r.headers["last-modified"]
                    log.info("RSS %s OK: %d entries", site, len(entries))
                delay = interval
        except Exception as e:
            delay = min(3600, max(interval, delay * 2))
            log.warning("RSS %s failed (%s); retry in %ss", site, type(e).__name__, delay)
        await asyncio.sleep(delay)


async def config_loop(store, state):
    while True:
        await asyncio.sleep(state.value["config_refresh"])
        if state.reload():
            store.rules = state.value["rules"]


async def rss_supervisor(store, state, client, refresh_interval=5):
    """Reconcile RSS tasks on config reload, keeping other sources running."""
    running = {}
    try:
        while True:
            v = state.value
            desired = {k: (url, v["rss_interval"]) for k, url in v["feeds"].items()} if v["rss"] else {}
            for site in list(running):
                spec, task = running[site]
                if site not in desired or desired[site] != spec or task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    del running[site]
            for site, spec in desired.items():
                if site not in running:
                    running[site] = (spec, asyncio.create_task(rss_loop(store, site, *spec, client)))
            store.set("rss:active_sources", json.dumps(sorted(running)))
            await asyncio.sleep(refresh_interval)
    finally:
        for _, task in running.values():
            task.cancel()
        await asyncio.gather(*(task for _, task in running.values()), return_exceptions=True)


class TelegramSources:
    """Active subscription snapshot, cursor initialization and bounded history replay."""
    def __init__(self, store):
        self.store = store
        self.chats = {}
        self.replay_index = 0

    async def refresh(self, client, settings, flood_error=None):
        # Only account-owned dialog metadata is examined. No joining or stranger lookup.
        dialogs = await client.get_dialogs()
        desired = select_chats(dialogs, settings)
        previous = json.loads(self.store.get("tg:active_sources", "[]"))
        prev_ids = {int(item["id"]) for item in previous}
        removed = (set(self.chats) | prev_ids) - set(desired)
        for ident in removed:
            old = self.chats.get(ident)
            old_record = next((x for x in previous if x["id"] == ident), {})
            old_cursor = old.cursor if old is not None else old_record.get("cursor", f"tg:{ident}")
            self.chats.pop(ident, None)
            self.store.set(f"tg:inactive:{old_cursor}", "1")
        # Initialize each newly selected channel to its latest message id. New joins
        # and re-enabled sources do not flood old history. Existing cursors survive.
        for ident, chat in desired.items():
            if ident not in self.chats:
                cursor_key = f"tg:cursor:{chat.cursor}"
                inactive_key = f"tg:inactive:{chat.cursor}"
                if self.store.get(cursor_key) is None or self.store.get(inactive_key) == "1":
                    latest_id = chat.latest_id
                    if latest_id is None:
                        try:
                            latest = await client.get_messages(chat.entity, limit=1)
                        except Exception as exc:
                            if flood_error is not None and isinstance(exc, flood_error):
                                raise
                            log.warning("TG @%s initialization failed (%s); retry next sync", chat.username, type(exc).__name__)
                            continue
                        latest_id = latest[0].id if latest else 0
                    self.store.set(cursor_key, latest_id)
                self.store.set(inactive_key, "0")
            self.chats[ident] = chat
        self.store.set("tg:active_sources", json.dumps([
            {"id": ch.id, "username": ch.username, "group": ch.is_group, "cursor": ch.cursor}
            for ch in sorted(self.chats.values(), key=lambda x: x.id)
        ]))
        log.info("TG subscription sync: %d selected (%s)", len(self.chats), settings.mode)

    def deactivate(self):
        """Disable previously selected sources without replaying the disabled period."""
        for record in json.loads(self.store.get("tg:active_sources", "[]")):
            self.store.set(f"tg:inactive:{record.get('cursor', 'tg:' + str(record['id']))}", "1")
        for chat in self.chats.values():
            self.store.set(f"tg:inactive:{chat.cursor}", "1")
        self.chats.clear()
        self.store.set("tg:active_sources", "[]")

    def ingest(self, msg, chat):
        e = tg_entry(msg, chat)
        if e:
            return self.store.ingest(e)
        return False

    async def reconcile(self, client, settings, flood_error=None):
        # Rotate slowly for large accounts, avoiding a history request to every
        # chat on each tick. Live events are handled without a network query.
        ids = sorted(self.chats)
        if not ids:
            self.replay_index = 0
            return
        n = min(len(ids), settings.reconcile_batch)
        start = self.replay_index % len(ids)
        selected = (ids + ids)[start:start+n]
        self.replay_index = (start+n) % len(ids)
        for ident in selected:
            chat = self.chats.get(ident)
            if chat is None:
                continue
            key = f"tg:cursor:{chat.cursor}"
            try:
                last = int(self.store.get(key, "0"))
                messages = await client.get_messages(chat.entity, limit=settings.history_limit, min_id=last, reverse=True)
                for msg in messages:
                    if msg.id > last:
                        self.ingest(msg, chat)
                        self.store.set(key, msg.id)
                        last = msg.id
                if len(messages) >= settings.history_limit:
                    log.warning("TG @%s history batch full; reconciliation will continue", chat.username)
            except Exception as e:
                if flood_error is not None and isinstance(e, flood_error):
                    raise
                log.warning("TG @%s replay failed: %s", chat.username, type(e).__name__)


async def tg_loop(store, state):
    from telethon import TelegramClient, events, utils
    from telethon.errors import FloodWaitError
    client = TelegramClient(str(DATA / "reader"), int(os.environ["API_ID"]), os.environ["API_HASH"])
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise RuntimeError("Telegram session missing: run monitor.py login first")
    sources = TelegramSources(store)

    @client.on(events.NewMessage())
    async def on_new(event):
        # Ignore nonselected chats before reading text, and never forward DMs.
        if event.chat_id is None or not state.value["telegram_enabled"]:
            return
        ident, peer_type = utils.resolve_id(event.chat_id)
        # Telegram megagroups and broadcast channels both use PeerChannel.
        if peer_type.__name__ != "PeerChannel":
            return
        chat = sources.chats.get(ident)
        if chat is None:
            return
        current = state.value["telegram"]
        # Enforce changed exclusions immediately, even before discovery refresh.
        keys = {chat.username, str(chat.id)}
        if (chat.is_group and not current.include_groups) or keys & current.blacklist:
            return
        if current.mode == "whitelist" and not keys & current.allowlist:
            return
        try:
            sources.ingest(event.message, chat)
            # Do not advance the replay cursor on events; reconcile closes gaps.
        except Exception as e:
            log.warning("TG event processing failed: %s", type(e).__name__)

    try:
        next_sync = next_replay = 0
        revision = -1
        while True:
            settings = state.value["telegram"]
            if not state.value["telegram_enabled"]:
                if sources.chats or store.get("tg:active_sources", "[]") != "[]":
                    sources.deactivate()
                next_sync = next_replay = 0
                await asyncio.sleep(5)
                continue
            try:
                now = time.monotonic()
                if now >= next_sync or revision != state.revision:
                    await sources.refresh(client, settings, FloodWaitError)
                    revision = state.revision
                    next_sync = time.monotonic() + settings.sync_interval
                if now >= next_replay:
                    await sources.reconcile(client, settings, FloodWaitError)
                    next_replay = time.monotonic() + settings.reconcile_interval
            except FloodWaitError as e:
                log.warning("TG rate limited; waiting %ss", e.seconds)
                await asyncio.sleep(e.seconds + 1)
            except Exception as e:
                log.warning("Telegram sync failed (%s); retry in 60s", type(e).__name__)
                await asyncio.sleep(60)
            await asyncio.sleep(5)
    finally:
        await client.disconnect()

async def send_loop(store, client, dry):
    token = os.getenv("BOT_TOKEN")
    chat = os.getenv("CHAT_ID")
    while True:
        row = store.pending()
        if row is None:
            await asyncio.sleep(1)
            continue
        if dry:
            log.info("DRY RUN would send %s/%s",row["site"],row["id"])
            store.delivered(row)
            continue
        try:
            resp = await client.post(f"https://api.telegram.org/bot{token}/sendMessage",
                                     json={"chat_id":chat,"text":row["message"],
                                           "link_preview_options":{"is_disabled":True}})
            if resp.is_success and resp.json().get("ok"):
                store.delivered(row)
                log.info("Delivered %s/%s",row["site"],row["id"])
            else:
                retry = None
                if resp.status_code == 429:
                    try: retry = resp.json().get("parameters",{}).get("retry_after")
                    except ValueError: pass
                store.retry(row,f"HTTP {resp.status_code}",retry)
                log.warning("Delivery failed %s/%s status=%s",row["site"],row["id"],resp.status_code)
        except Exception as e:
            # Error strings and request objects can contain token-bearing URLs.
            store.retry(row,type(e).__name__)
            log.warning("Delivery failed %s/%s error=%s",row["site"],row["id"],type(e).__name__)
        await asyncio.sleep(1.1)

async def login():
    from telethon import TelegramClient
    DATA.mkdir(parents=True, exist_ok=True, mode=0o700)
    client = TelegramClient(str(DATA/"reader"),int(os.environ["API_ID"]), os.environ["API_HASH"])
    try:
        await client.start()
        print("Login complete. Keep data/reader.session private.")
    finally:
        await client.disconnect()

async def run(args, state):
    import httpx
    DATA.mkdir(parents=True, exist_ok=True, mode=0o700)
    settings = state.value
    store = Store(DATA/("dry.sqlite" if args.dry_run else "watch.sqlite"), settings["rules"])
    if not args.dry_run and not all(os.getenv(k) for k in ("BOT_TOKEN", "CHAT_ID")):
        raise ValueError("BOT_TOKEN and CHAT_ID are required")
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            enable_tg = settings["telegram_enabled"] and not args.rss_only
            if not enable_tg and not settings["rss"]:
                raise ValueError("No enabled sources")
            tasks = [asyncio.create_task(coro) for coro in (
                config_loop(store, state), rss_supervisor(store, state, client),
                send_loop(store, client, args.dry_run))]
            if enable_tg:
                tasks.append(asyncio.create_task(tg_loop(store, state)))
            else:
                TelegramSources(store).deactivate()
            try:
                await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        store.db.close()


def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(message)s")
    # httpx's INFO logging contains complete request URLs, including Bot API tokens.
    for name in ("httpx","httpcore","telethon"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    p = argparse.ArgumentParser()
    p.add_argument("command",choices=["run","login","stats","sources"],nargs="?",default="run")
    p.add_argument("--config", default=os.getenv("CONFIG_PATH", "config/config.toml" if Path("config/config.toml").exists() else "config.toml"))
    p.add_argument("--dry-run",action="store_true")
    p.add_argument("--rss-only",action="store_true")
    args = p.parse_args()
    try:
        state = ConfigState(args.config)
        if args.command == "login":
            asyncio.run(login())
        elif args.command in ("stats", "sources"):
            db = DATA/("dry.sqlite" if args.dry_run else "watch.sqlite")
            if not db.exists():
                print("No database yet.")
                return
            store = Store(db, state.value["rules"])
            try:
                result = (store.stats() if args.command == "stats" else {
                    "telegram": json.loads(store.get("tg:active_sources", "[]")),
                    "rss": json.loads(store.get("rss:active_sources", "[]")),
                })
                print(json.dumps(result, ensure_ascii=False, indent=2))
            finally:
                store.db.close()
        else:
            asyncio.run(run(args,state))
    except KeyboardInterrupt:
        pass
    except Exception as e:
        # Never dump untrusted exception text containing credentials.
        log.error("Stopped: %s. Check configuration and login; see README.",type(e).__name__)
        sys.exit(1)

if __name__ == "__main__":
    main()
