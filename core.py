"""Source-independent filtering, canonical topic IDs and durable delivery state."""
import html
import json
import uuid
import logging
import re
import sqlite3
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urlsplit

log = logging.getLogger(__name__)
MAX_SEND_ATTEMPTS = 12

def utf16_len(text):
    return len(text.encode("utf-16-le")) // 2

def clip_utf16(text, limit):
    # Do not split a surrogate pair, and keep the URL separately.
    return text.encode("utf-16-le")[:max(0,limit)*2].decode("utf-16-le",errors="ignore")

def notification_text(p, reason, url):
    header = f"🔔 [{p['site']}] {p['title'] or '新帖'}\n命中：{reason}\n"
    if p["category"]: header += f"分区：{p['category']}\n"
    if p["author"]: header += f"作者：{p['author']}\n"
    content = header + "\n" + clip_utf16(p["body"],1800)
    return clip_utf16(content,3800-utf16_len(url)-1) + "\n" + url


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

RULE_FIELDS = {"kw":"keywords","regex":"regex","category":"categories","author":"authors","exclude":"exclude","and":"and"}

def rule_key(field,value):
    return value if field=="regex" else value.casefold()

def enabled_rules(rule,field):
    disabled=rule.get("disabled",{}).get(field,[])
    return [v for v in rule.get(field,[]) if rule_key(field,v) not in disabled]

def combo_terms(value):
    # Spaces on both sides distinguish the separator from literal AT&T.
    terms=re.split(r"\s+&\s+",value.strip())
    if len(terms)<2 or any(not t.strip() for t in terms):
        return []
    for term in terms:
        if ":" in term:
            field,operand=term.split(":",1)
            if field.casefold() not in ("category","author","kw") or not operand.strip():
                return []
    return terms

def combo_match(value,p,text):
    terms=combo_terms(value)
    if not terms:
        return False
    for term in terms:
        prefix,sep,operand=term.partition(":")
        if not sep: prefix,operand="kw",prefix
        operand=operand.strip().casefold()
        field=prefix.casefold()
        if field=="kw":
            if operand not in text: return False
        elif not p[field] or p[field].casefold()!=operand:
            return False
    return True

class Rules:
    def __init__(self, cfg):
        self.rules = cfg
        self.compiled = {}
        for site, rule in cfg.items():
            self.compiled[site] = [re.compile(x, re.I) for x in enabled_rules(rule,"regex")]
    def match(self, p):
        rule = self.rules.get(p["site"], {})
        if rule.get("paused"):
            return "", "paused"
        text = (p["title"] + "\n" + p["body"]).casefold()
        if any(s.casefold() in text for s in enabled_rules(rule,"exclude") if s):
            return "", "excluded"
        reasons = []
        reasons.extend(k for k in enabled_rules(rule,"keywords") if k and k.casefold() in text)
        reasons.extend(r.pattern for r in self.compiled.get(p["site"], []) if r.search(text))
        if p["category"] and p["category"].casefold() in [c.casefold() for c in enabled_rules(rule,"categories")]:
            reasons.append("分区:" + p["category"])
        if p["author"] and p["author"].casefold() in [a.casefold() for a in enabled_rules(rule,"authors")]:
            reasons.append("作者:" + p["author"])
        if rule.get("giveaways") and (any(w in text for w in ("抽奖", "开奖")) or re.search(r"(?a:\bgiveaway\b)",text)):
            reasons.append("抽奖")
        reasons.extend("组合:"+r for r in enabled_rules(rule,"and") if combo_match(r,p,text))
        return ", ".join(dict.fromkeys(reasons)), ("matched" if reasons else "no_match" if p["category"] else "no_match/category_unknown")

SCHEMA = """
CREATE TABLE IF NOT EXISTS posts(
 site TEXT NOT NULL, id TEXT NOT NULL, url TEXT NOT NULL,
 title TEXT NOT NULL, body TEXT NOT NULL, category TEXT NOT NULL, author TEXT NOT NULL,
 tg INTEGER NOT NULL DEFAULT 0, rss INTEGER NOT NULL DEFAULT 0,
 baseline INTEGER NOT NULL, reason TEXT NOT NULL DEFAULT '', decision TEXT NOT NULL DEFAULT '',
 ever_matched INTEGER NOT NULL DEFAULT 0, last_match_reason TEXT NOT NULL DEFAULT '',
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
        # Upgrade existing databases without disturbing subscriptions or sent notifications.
        if "ever_matched" not in {r[1] for r in self.db.execute("PRAGMA table_info(posts)")}:
            with self.db:
                self.db.execute("ALTER TABLE posts ADD COLUMN ever_matched INTEGER NOT NULL DEFAULT 0")
                self.db.execute("""UPDATE posts SET ever_matched=1 WHERE baseline=0 AND
                    (decision='matched' OR EXISTS (SELECT 1 FROM outbox o WHERE o.site=posts.site AND o.id=posts.id))""")
        if "last_match_reason" not in {r[1] for r in self.db.execute("PRAGMA table_info(posts)")}:
            with self.db:
                self.db.execute("ALTER TABLE posts ADD COLUMN last_match_reason TEXT NOT NULL DEFAULT ''")
                self.db.execute("UPDATE posts SET last_match_reason=reason WHERE ever_matched=1 AND reason<>''")
        self.rules = rules
    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default
    def set(self, key, value):
        with self.db:
            self.db.execute("INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key,str(value)))
    def unset(self,key):
        with self.db:
            self.db.execute("DELETE FROM meta WHERE key=?",(key,))
    def ingest(self, e, baseline=False):
        key = topic(e.url)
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
            reason, decision = self.rules.match(p)
            self.db.execute("UPDATE posts SET reason=?,decision=?,ever_matched=max(ever_matched,?),last_match_reason=CASE WHEN ?<>'' AND baseline=0 THEN ? ELSE last_match_reason END WHERE site=? AND id=?", (reason,"baseline" if base else decision,int(bool(reason) and not base),reason,reason,site,ident))
            if reason and not base:
                message = notification_text(p,reason,url)
                self.db.execute("INSERT OR IGNORE INTO outbox(site,id,message,due) VALUES(?,?,?,?)", (site,ident,message,now))
            elif not reason and decision != "paused":
                # A richer source can add an exclusion before a queued alert is sent.
                self.db.execute("DELETE FROM outbox WHERE site=? AND id=? AND state='pending' AND attempts=0", (site,ident))
        log.info("topic %s/%s source=%s decision=%s", site,ident,e.source,"baseline" if base else decision)
        return True
    def health(self, source, ok, status, now=None):
        """Persist per-source failure streak and enqueue exactly one alert/recovery per outage."""
        now=time.time() if now is None else now
        key="health:"+source
        old=json.loads(self.get(key,"{}"))
        state={"failures":0 if ok else old.get("failures",0)+1,
               "status":status,"last_ok":now if ok else old.get("last_ok"),
               "alerted":old.get("alerted",False)}
        msg=None
        if ok and state["alerted"]:
            msg=f"✅ {source} 数据源已恢复；故障期间可能漏帖。"
            state["alerted"]=False
        elif not ok and state["failures"]>=3 and not state["alerted"]:
            msg=f"⚠️ {source} 连续 {state['failures']} 次检查失败（{status}）。该源可能漏帖，其他源继续运行。"
            state["alerted"]=True
        with self.db:
            self.db.execute("INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(key,json.dumps(state)))
            if msg:
                self.db.execute("INSERT INTO outbox(site,id,message,due) VALUES('HEALTH',?,?,?)",(uuid.uuid4().hex,msg,now))

    def health_status(self):
        return [(row[0][7:],json.loads(row[1])) for row in self.db.execute("SELECT key,value FROM meta WHERE key LIKE 'health:%' ORDER BY key")]

    def history(self, site, matched=False):
        condition=" AND p.ever_matched=1" if matched else ""
        return self.db.execute(f"""SELECT p.title,p.url,p.decision,p.reason,p.last_match_reason,
          coalesce(o.state,'-') delivery FROM posts p LEFT JOIN outbox o USING(site,id)
          WHERE p.site=?{condition} ORDER BY p.first_seen DESC LIMIT 10""",(site,)).fetchall()

    def pending(self, now=None):
        return self.db.execute("SELECT * FROM outbox WHERE state='pending' AND due<=? ORDER BY due LIMIT 1", (time.time() if now is None else now,)).fetchone()
    def delivered(self, row):
        with self.db:
            self.db.execute("UPDATE outbox SET state='sent',error='' WHERE site=? AND id=?", (row["site"],row["id"]))
    def dead(self,row,error):
        with self.db:
            self.db.execute("UPDATE outbox SET state='dead',attempts=attempts+1,error=? WHERE site=? AND id=?", (error,row["site"],row["id"]))
    def requeue_dead(self,site):
        with self.db:
            result=self.db.execute("UPDATE outbox SET state='pending',attempts=0,due=?,error='' WHERE site=? AND state='dead'",(time.time(),site))
            return result.rowcount
    def retry(self, row, error, delay=None):
        if row["attempts"]+1 >= MAX_SEND_ATTEMPTS:
            self.dead(row,error)
            return
        d = min(3600, 5 * 2**min(row["attempts"],10)) if delay is None else max(1,delay)
        with self.db:
            self.db.execute("UPDATE outbox SET attempts=attempts+1,due=?,error=? WHERE site=? AND id=?", (time.time()+d,error,row["site"],row["id"]))
    def stats(self):
        return [dict(r) for r in self.db.execute("""SELECT p.site,p.id,p.title,p.tg,p.rss,p.category,p.decision,p.reason,p.ever_matched,
            coalesce(o.state,'-') AS delivery,coalesce(o.attempts,0) AS attempts,coalesce(o.error,'') AS error
            FROM posts p LEFT JOIN outbox o USING(site,id) ORDER BY p.updated DESC LIMIT 80""")]
