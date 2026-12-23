"""Public-feed monitoring. All account credentials are supplied locally."""
import argparse
import asyncio
import logging
import os
import re
import sys
import tomllib
from pathlib import Path

from core import Entry, Rules, Store, plain, topic
from commands import CommandManager, command_loop

log = logging.getLogger("forum-watch")
FEEDS = {"NS": "https://rss.nodeseek.com/", "L": "https://linux.do/latest.rss"}
CHANNELS = {"NS": "nodeseekc", "L": "linux_do_channel"}
NS_CATEGORIES = {"daily":"日常","tech":"技术","info":"情报","review":"测评","trade":"交易",
                 "carpool":"拼车","promotion":"推广","life":"生活","dev":"Dev","photo-share":"贴图",
                 "exposure":"曝光","sandbox":"沙盒"}
URL_RE = re.compile(r"https?://[^\s<>]+")
DATA = Path(os.getenv("DATA_DIR", "data"))

def tg_entry(msg):
    # Telegram text_url entities preserve original links even when only the title is visible.
    text = msg.raw_text or ""
    urls = []
    title = ""
    for ent, label in msg.get_entities_text():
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
        if topic(url):
            return Entry(url, title or text.split("\n", 1)[0], text, author=author, source="tg")
    return None

def rss_entry(item):
    url = item.get("link", "")
    if not topic(url):
        return None
    tags = item.get("tags", [])
    category = tags[0].get("term", "") if tags else ""
    if topic(url)[0] == "NS":
        category = NS_CATEGORIES.get(category,category)
    return Entry(url, plain(item.get("title")), plain(item.get("summary")),
                 plain(category), plain(item.get("author")), "rss")

async def rss_loop(store, site, interval, client):
    import feedparser
    url = FEEDS[site]
    delay = interval
    key = f"rss:init:{site}"
    headers = {"User-Agent": "ForumWatch/1.0 (personal RSS reader)"}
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
                entries = [e for x in parsed.entries if (e := rss_entry(x)) and topic(e.url)[0] == site]
                if not entries:
                    log.warning("RSS %s no recognized topics; treating as unknown",site)
                else:
                    for e in reversed(entries):
                        store.ingest(e, baseline=first)
                    store.set(key, "1")
                    if "etag" in r.headers: headers["If-None-Match"] = r.headers["etag"]
                    if "last-modified" in r.headers: headers["If-Modified-Since"] = r.headers["last-modified"]
                    log.info("RSS %s OK: %d entries",site,len(entries))
                delay = interval
        except Exception as e:
            delay = min(3600, max(interval, delay * 2))
            log.warning("RSS %s failed (%s); retry in %ss", site, type(e).__name__, delay)
        await asyncio.sleep(delay)

async def tg_loop(store, interval, limit):
    from telethon import TelegramClient, events
    from telethon.errors import FloodWaitError
    client = TelegramClient(str(DATA / "reader"), int(os.environ["API_ID"]), os.environ["API_HASH"])
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise RuntimeError("Telegram session missing: run monitor.py login first")
    try:
        chats = {site: await client.get_entity(name) for site,name in CHANNELS.items()}
        site_map = {ch.id: site for site,ch in chats.items()}
        lock = asyncio.Lock()

        async def ingest(msg, site, baseline=False):
            e = tg_entry(msg)
            if e and topic(e.url)[0] == site:
                store.ingest(e, baseline=baseline)
            else:
                log.info("TG %s message=%s has no recognized original link",site,msg.id)

        # Establish history high-water marks before registering handler; any event missed
        # during startup is recovered by the immediate history reconciliation.
        for site,ch in chats.items():
            key = f"tg:cursor:{site}"
            if store.get(key) is None:
                latest = await client.get_messages(ch, limit=1)
                store.set(key, latest[0].id if latest else 0)

        @client.on(events.NewMessage(chats=list(chats.values())))
        async def on_new(event):
            site = site_map.get(event.message.peer_id.channel_id)
            if not site:
                return
            try:
                async with lock:
                    await ingest(event.message, site)
                # Only history reconciliation advances the cursor, so out-of-order events
                # cannot skip an earlier missed message after a disconnect.
            except Exception as e:
                log.warning("TG event processing failed: %s",type(e).__name__)

        while True:
            for site,ch in chats.items():
                try:
                    key = f"tg:cursor:{site}"
                    async with lock:
                        last = int(store.get(key, "0"))
                        messages = await client.get_messages(ch, limit=limit, min_id=last, reverse=True)
                        for msg in messages:
                            await ingest(msg,site)
                            store.set(key,msg.id)
                    if len(messages) >= limit:
                        log.warning("TG %s history batch full; next reconciliation continues",site)
                    else:
                        log.info("TG %s replay checked: %s new messages",site,len(messages))
                except FloodWaitError as e:
                    log.warning("TG rate limited; waiting %ss",e.seconds)
                    await asyncio.sleep(e.seconds+1)
                except Exception as e:
                    log.warning("TG %s replay failed: %s",site,type(e).__name__)
            await asyncio.sleep(interval)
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
        for name in CHANNELS.values():
            # Read access by public username; user should subscribe to each channel manually.
            await client.get_entity(name)
        print("Login complete. Keep data/reader.session private.")
    finally:
        await client.disconnect()

async def run(args, config):
    import httpx
    DATA.mkdir(parents=True,exist_ok=True, mode=0o700)
    settings = config["monitor"]
    # Separate DB for dry runs so test deliveries never suppress live notifications.
    store = Store(DATA/("dry.sqlite" if args.dry_run else "watch.sqlite"),Rules(config["rules"]))
    if not args.dry_run and not all(os.getenv(k) for k in ("BOT_TOKEN","CHAT_ID")):
        raise ValueError("BOT_TOKEN and CHAT_ID are required")
    manager = CommandManager(store)
    async with httpx.AsyncClient(timeout=20) as client:
        tasks = []
        if settings.get("rss",True):
            for site in FEEDS:
                tasks.append(rss_loop(store,site,max(60,int(settings.get("rss_interval",90))),client))
        if settings.get("telegram",True) and not args.rss_only:
            tasks.append(tg_loop(store,max(60,int(settings.get("reconcile_interval",120))),
                                 max(20,min(1000,int(settings.get("history_limit",500))))))
        if not tasks:
            raise ValueError("No enabled sources")
        tasks.append(send_loop(store,client,args.dry_run))
        if not args.dry_run and settings.get("bot_commands",True):
            try:
                owner = int(os.environ["CHAT_ID"])
            except ValueError:
                owner = 0
            tasks.append(command_loop(manager,client,os.environ["BOT_TOKEN"],owner))
        await asyncio.gather(*tasks)

def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(message)s")
    # httpx's INFO logging contains complete request URLs, including Bot API tokens.
    for name in ("httpx","httpcore","telethon"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    p = argparse.ArgumentParser()
    p.add_argument("command",choices=["run","login","stats"],nargs="?",default="run")
    p.add_argument("--config",default="config.toml")
    p.add_argument("--dry-run",action="store_true")
    p.add_argument("--rss-only",action="store_true")
    args = p.parse_args()
    try:
        with open(args.config,"rb") as f:
            config = tomllib.load(f)
        if args.command == "login":
            asyncio.run(login())
        elif args.command == "stats":
            import json
            db = DATA/("dry.sqlite" if args.dry_run else "watch.sqlite")
            if not db.exists():
                print("No database yet.")
                return
            print(json.dumps(Store(db,Rules(config["rules"])).stats(),ensure_ascii=False,indent=2))
        else:
            asyncio.run(run(args,config))
    except KeyboardInterrupt:
        pass
    except Exception as e:
        # Never dump untrusted exception text containing credentials.
        log.error("Stopped: %s. Check configuration and login; see README.",type(e).__name__)
        sys.exit(1)

if __name__ == "__main__":
    main()
