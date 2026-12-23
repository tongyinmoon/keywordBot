"""Public-feed monitoring. All account credentials are supplied locally."""
import argparse
import asyncio
import logging
import os
import re
import sys
import tomllib
from pathlib import Path

from core import Entry, Rules, Store, plain, topic, clip_utf16
from commands import CommandManager, ModeController, command_loop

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
    # The official L channel uses an exact author/title header on the first line.
    if title and "\n" not in title:
        header = text.split("\n",1)[0].strip()
        suffix = " 在 " + title + " 中发帖"
        if header.endswith(suffix):
            prefix = header[:-len(suffix)].strip()
            if 0 < len(prefix) <= 120:
                author = prefix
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

def parse_rss(content):
    import feedparser
    parsed=feedparser.parse(content)
    if not parsed.version or (parsed.bozo and not parsed.entries):
        raise ValueError("invalid RSS")
    if parsed.bozo:
        log.warning("RSS returned recoverable parse warnings; retaining parsed entries")
    return parsed

async def rss_loop(store, site, interval, client):
    url = FEEDS[site]
    delay = interval
    key = f"rss:init:{site}"
    headers = {"User-Agent": "ForumWatch/1.0 (personal RSS reader)"}
    while True:
        try:
            r = await client.get(url, headers=headers, follow_redirects=True)
            if r.status_code == 304:
                store.health("RSS "+site,True,"HTTP 304")
                delay = interval
            elif r.status_code in (403, 429, 503):
                retry = r.headers.get("Retry-After", "")
                delay = max(300, min(7200, delay * 2), int(retry) if retry.isdigit() else 0)
                log.warning("RSS %s HTTP %s; retry in %ss", site, r.status_code, delay)
                store.health("RSS "+site,False,f"HTTP {r.status_code}")
            else:
                r.raise_for_status()
                parsed = parse_rss(r.content)
                first = store.get(key) is None
                entries = [e for x in parsed.entries if (e := rss_entry(x)) and topic(e.url)[0] == site]
                if not entries:
                    log.warning("RSS %s no recognized topics; treating as unknown",site)
                    store.health("RSS "+site,False,"无有效帖子")
                else:
                    for e in reversed(entries):
                        store.ingest(e, baseline=first)
                    store.set(key, "1")
                    if "etag" in r.headers: headers["If-None-Match"] = r.headers["etag"]
                    if "last-modified" in r.headers: headers["If-Modified-Since"] = r.headers["last-modified"]
                    log.info("RSS %s OK: %d entries",site,len(entries))
                    store.health("RSS "+site,True,"HTTP 200")
                delay = interval
        except Exception as e:
            delay = min(3600, max(interval, delay * 2))
            log.warning("RSS %s failed (%s); retry in %ss", site, type(e).__name__, delay)
            store.health("RSS "+site,False,type(e).__name__)
        await asyncio.sleep(delay)

async def tg_loop(store, interval, limit, on_ready=None):
    from telethon import TelegramClient, events
    from telethon.errors import FloodWaitError
    client = TelegramClient(str(DATA / "reader"), int(os.environ["API_ID"]), os.environ["API_HASH"])
    try:
        await client.connect()
        if not await client.is_user_authorized():
            log.error("Telegram session missing: run monitor.py login first; other sources continue")
            raise RuntimeError("Telegram session missing")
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

        if on_ready: on_ready()
        while True:
            full_batch = False
            for site,ch in chats.items():
                try:
                    key = f"tg:cursor:{site}"
                    async with lock:
                        last = int(store.get(key, "0"))
                        messages = await client.get_messages(ch, limit=limit, min_id=last, reverse=True)
                        for msg in messages:
                            await ingest(msg,site)
                            store.set(key,msg.id)
                    store.health("TG "+site,True,"历史对账正常")
                    if len(messages) >= limit:
                        full_batch = True
                        log.warning("TG %s history batch full; continuing catch-up promptly",site)
                    else:
                        log.info("TG %s replay checked: %s new messages",site,len(messages))
                except FloodWaitError as e:
                    log.warning("TG rate limited; waiting %ss",e.seconds)
                    store.health("TG "+site,False,"FloodWait")
                    await asyncio.sleep(e.seconds+1)
                except Exception as e:
                    log.warning("TG %s replay failed: %s",site,type(e).__name__)
                    store.health("TG "+site,False,type(e).__name__)
            await asyncio.sleep(2 if full_batch else interval)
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
            text = row["message"]
            if "\n" in text:
                body, tail = text.rsplit("\n",1)
                if topic(tail):
                    from core import utf16_len
                    text = clip_utf16(body,3800-utf16_len(tail)-1)+"\n"+tail
                else:
                    text = clip_utf16(text,3800)
            else:
                text = clip_utf16(text,3800)
            resp = await client.post(f"https://api.telegram.org/bot{token}/sendMessage",
                                     json={"chat_id":chat,"text":text,
                                           "link_preview_options":{"is_disabled":True}})
            if resp.is_success and resp.json().get("ok"):
                store.delivered(row)
                log.info("Delivered %s/%s",row["site"],row["id"])
            else:
                retry = None
                if resp.status_code == 429:
                    try: retry = resp.json().get("parameters",{}).get("retry_after")
                    except ValueError: pass
                if 400 <= resp.status_code < 500 and resp.status_code not in (408,429):
                    store.dead(row,f"HTTP {resp.status_code}")
                    log.warning("Permanent delivery failure %s/%s status=%s",row["site"],row["id"],resp.status_code)
                else:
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

async def supervise(name,factory,minimum=5,maximum=300):
    """Restart one failed worker without cancelling sibling tasks."""
    delay=minimum
    while True:
        started=asyncio.get_running_loop().time()
        try:
            await factory()
            log.warning("Worker %s exited; restarting",name)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("Worker %s failed (%s); restarting in %ss",name,type(e).__name__,delay)
        if asyncio.get_running_loop().time()-started >= maximum:
            delay=minimum
        await asyncio.sleep(delay)
        delay=min(maximum,delay*2)

def telegram_readiness():
    if not (os.getenv("API_ID","").isdigit() and os.getenv("API_HASH")):
        return "先填写 .env 中 API_ID / API_HASH，重新启动容器，再在 VPS 执行 docker compose run --rm monitor login。"
    if not (DATA/"reader.session").is_file():
        return "先在 VPS 执行 docker compose run --rm monitor login，完成登录后再切换。"
    return None

async def tg_mode_loop(controller,factory):
    """Have at most one active TG worker; cancel and await disconnect on RSS-only."""
    while True:
        controller.changed.clear()
        if controller.mode=="rss":
            controller.tg_state="已关闭（无 MTProto 连接）"
            await controller.changed.wait()
            continue
        async def attempt():
            controller.tg_state="正在连接"
            try:
                missing=controller.readiness()
                if missing:
                    log.warning("TG credentials/session not ready; RSS continues")
                    raise RuntimeError("Telegram not ready")
                await factory(lambda:setattr(controller,"tg_state","已连接"))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                controller.tg_state="连接失败，等待重试"
                for site in CHANNELS:
                    controller.store.health("TG "+site,False,type(e).__name__)
                raise
        worker=asyncio.create_task(supervise("telegram",attempt))
        try:
            await controller.changed.wait()
        finally:
            worker.cancel()
            await asyncio.gather(worker,return_exceptions=True)
            controller.tg_state="已关闭（无 MTProto 连接）"

async def run(args, config):
    import httpx
    DATA.mkdir(parents=True,exist_ok=True, mode=0o700)
    settings = config["monitor"]
    # Separate DB for dry runs so test deliveries never suppress live notifications.
    store = Store(DATA/("dry.sqlite" if args.dry_run else "watch.sqlite"),Rules(config["rules"]))
    if not args.dry_run and not all(os.getenv(k) for k in ("BOT_TOKEN","CHAT_ID")):
        raise ValueError("BOT_TOKEN and CHAT_ID are required")
    rss_enabled=settings.get("rss",True)
    tg_enabled=settings.get("telegram",True)
    if args.rss_only and not rss_enabled:
        raise ValueError("--rss-only requires RSS enabled")
    if not rss_enabled and not tg_enabled:
        raise ValueError("No enabled sources")
    locked=None
    if args.rss_only:
        default="rss"
        locked="使用 --rss-only 启动；本次不会建立个人 TG 连接。"
    elif not rss_enabled:
        default="tg"
        locked="配置文件关闭了 RSS；请先启用 RSS 才能动态切换。"
    else:
        default="dual" if tg_enabled else "rss"
    controller=ModeController(store,default,telegram_readiness,locked)
    manager = CommandManager(store,controller)
    async with httpx.AsyncClient(timeout=20) as client:
        tasks = []
        if rss_enabled:
            for site in FEEDS:
                tasks.append(supervise("rss:"+site,lambda site=site: rss_loop(store,site,max(60,int(settings.get("rss_interval",90))),client)))
        if not args.rss_only:
            tasks.append(tg_mode_loop(controller,lambda ready:tg_loop(
                store,max(60,int(settings.get("reconcile_interval",120))),
                max(20,min(1000,int(settings.get("history_limit",500)))),on_ready=ready)))
        tasks.append(supervise("sender",lambda:send_loop(store,client,args.dry_run)))
        if not args.dry_run and settings.get("bot_commands",True):
            try:
                owner = int(os.environ["CHAT_ID"])
            except ValueError:
                owner = 0
            if owner>0:
                tasks.append(supervise("commands",lambda:command_loop(manager,client,os.environ["BOT_TOKEN"],owner)))
            else:
                log.warning("Bot commands disabled: CHAT_ID must be a positive private user ID")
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
