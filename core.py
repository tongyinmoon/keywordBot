"""Source-independent filtering, canonical topic IDs and durable delivery state."""
import html
import logging
import re
import sqlite3
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

class Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
    def handle_data(self, data):
        self.parts.append(data)

def plain(value):
    p = Text()
    p.feed(str(value or ""))
    return " ".join(" ".join(p.parts).split())

def topic(url):
    """Only public canonical topic URLs; never fetch URLs supplied by posts."""
    try:
        u = urlsplit(html.unescape(url))
    except ValueError:
        return None
    if u.scheme not in ("http", "https"):
        return None
    if u.hostname in ("nodeseek.com", "www.nodeseek.com"):
        m = re.match(r"^/post-(\d+)(?:-\d+)?/?$", u.path)
        if m:
            n = m.group(1)
            return "NS", n, f"https://www.nodeseek.com/post-{n}-1"
    if u.hostname in ("linux.do", "www.linux.do"):
        m = re.match(r"^/t/(?:topic/|[^/]+/)?(\d+)(?:/\d+)?/?$", u.path)
        if m:
            n = m.group(1)
            return "L", n, f"https://linux.do/t/topic/{n}"
    return None

@dataclass
class Entry:
    url: str
    title: str = ""
    body: str = ""
    category: str = ""
    author: str = ""
    source: str = "rss"
    # For generic sources, use a stable source/item identity instead of a forum URL.
    site: str = ""
    ident: str = ""
    rule_keys: tuple = ()
    label: str = ""

class Rules:
    """Default rules are inherited; explicit source fields replace defaults."""
    def __init__(self, cfg):
        self.rules = cfg
        self.compiled = {}
        for key, rule in cfg.items():
            self.compiled[key] = [re.compile(x, re.I) for x in rule.get("regex", [])]

    def match(self, p, rule_keys=()):
        rule = {}
        regex = []
        for key in dict.fromkeys(("default", *((p["site"],) if p["site"] not in rule_keys else ()), *rule_keys)):
            if key in self.rules:
                rule.update(self.rules[key])
                if "regex" in self.rules[key]:
                    regex = self.compiled[key]
        text = (p["title"] + "\n" + p["body"]).casefold()
        if any(s.casefold() in text for s in rule.get("exclude", []) if s):
            return "", "excluded"
        reasons = []
        reasons.extend(k for k in rule.get("keywords", []) if k and k.casefold() in text)
        reasons.extend(r.pattern for r in regex if r.search(text))
        if p["category"] and p["category"].casefold() in [c.casefold() for c in rule.get("categories", [])]:
            reasons.append("分区:" + p["category"])
        if p["author"] and p["author"].casefold() in [a.casefold() for a in rule.get("authors", [])]:
            reasons.append("作者:" + p["author"])
        if rule.get("giveaways") and any(w in text for w in ("抽奖", "开奖", "赠送", "giveaway")):
            reasons.append("抽奖")
        return ", ".join(dict.fromkeys(reasons)), ("matched" if reasons else "no_match" if p["category"] else "no_match/category_unknown")

SCHEMA = """
CREATE TABLE IF NOT EXISTS posts(
 site TEXT NOT NULL, id TEXT NOT NULL, url TEXT NOT NULL,
 title TEXT NOT NULL, body TEXT NOT NULL, category TEXT NOT NULL, author TEXT NOT NULL,
 tg INTEGER NOT NULL DEFAULT 0, rss INTEGER NOT NULL DEFAULT 0,
 baseline INTEGER NOT NULL, reason TEXT NOT NULL DEFAULT '', decision TEXT NOT NULL DEFAULT '',
 first_seen REAL NOT NULL, updated REAL NOT NULL, PRIMARY KEY(site,id));
CREATE TABLE IF NOT EXISTS outbox(
 site TEXT NOT NULL, id TEXT NOT NULL, message TEXT NOT NULL,
 attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
 error TEXT NOT NULL DEFAULT '', PRIMARY KEY(site,id));
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
"""

class Store:
    def __init__(self, path, rules):
        self.db = sqlite3.connect(path, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.rules = rules
    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default
    def set(self, key, value):
        with self.db:
            self.db.execute("INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key,str(value)))
    def ingest(self, e, baseline=False):
        key = (e.site, e.ident, e.url) if e.site and e.ident else topic(e.url)
        if not key:
            return False
        site, ident, url = key
        now = time.time()
        with self.db:
            old = self.db.execute("SELECT * FROM posts WHERE site=? AND id=?", (site,ident)).fetchone()
            # RSS often has richer metadata. Merge nonempty fields; never turn a baseline row
            # active just because its other source appears later.
            if old:
                title = e.title if e.title and (e.source == "rss" or not old["title"]) else old["title"]
                body = e.body if len(e.body) > len(old["body"]) else old["body"]
                category = e.category or old["category"]
                author = e.author or old["author"]
                base = old["baseline"]
                self.db.execute("""UPDATE posts SET title=?,body=?,category=?,author=?,
                 tg=max(tg,?),rss=max(rss,?),updated=? WHERE site=? AND id=?""",
                 (title,body,category,author,int(e.source=="tg"),int(e.source=="rss"),now,site,ident))
            else:
                base = int(baseline)
                self.db.execute("""INSERT INTO posts(site,id,url,title,body,category,author,tg,rss,baseline,first_seen,updated)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (site,ident,url,e.title,e.body,e.category,e.author,int(e.source=="tg"),int(e.source=="rss"),base,now,now))
            p = self.db.execute("SELECT * FROM posts WHERE site=? AND id=?", (site,ident)).fetchone()
            reason, decision = self.rules.match(p, e.rule_keys)
            self.db.execute("UPDATE posts SET reason=?,decision=? WHERE site=? AND id=?", (reason,"baseline" if base else decision,site,ident))
            if reason and not base:
                message = f"🔔 [{e.label or site}] {p['title'] or '新帖'}\n命中：{reason}\n"
                if p["category"]: message += f"分区：{p['category']}\n"
                if p["author"]: message += f"作者：{p['author']}\n"
                message += f"\n{p['body'][:1800]}\n{url}"
                message = message if len(message) <= 3500 else message[:max(0, 3499-len(url))] + "\n" + url[:3499]
                self.db.execute("INSERT OR IGNORE INTO outbox(site,id,message,due) VALUES(?,?,?,?)", (site,ident,message,now))
            elif not reason:
                # A richer source can add an exclusion before a queued alert is sent.
                self.db.execute("DELETE FROM outbox WHERE site=? AND id=? AND state='pending' AND attempts=0", (site,ident))
        log.info("topic %s/%s source=%s decision=%s", site,ident,e.source,"baseline" if base else decision)
        return True
    def pending(self, now=None):
        return self.db.execute("SELECT * FROM outbox WHERE state='pending' AND due<=? ORDER BY due LIMIT 1", (time.time() if now is None else now,)).fetchone()
    def delivered(self, row):
        with self.db:
            self.db.execute("UPDATE outbox SET state='sent',error='' WHERE site=? AND id=?", (row["site"],row["id"]))
    def retry(self, row, error, delay=None):
        d = min(3600, 5 * 2**min(row["attempts"],10)) if delay is None else max(1,delay)
        with self.db:
            self.db.execute("UPDATE outbox SET attempts=attempts+1,due=?,error=? WHERE site=? AND id=?", (time.time()+d,error,row["site"],row["id"]))
    def stats(self):
        return [dict(r) for r in self.db.execute("""SELECT p.site,p.id,p.title,p.tg,p.rss,p.category,p.decision,p.reason,
            coalesce(o.state,'-') AS delivery,coalesce(o.attempts,0) AS attempts
            FROM posts p LEFT JOIN outbox o USING(site,id) ORDER BY p.updated DESC LIMIT 80""")]
