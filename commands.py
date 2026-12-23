"""Single-owner Telegram commands. Rule changes persist in SQLite."""
import asyncio
import copy
import json
import logging
import re
from datetime import datetime, timezone

from core import Rules, RULE_FIELDS, rule_key, combo_terms, clip_utf16

log = logging.getLogger(__name__)
SITES = {"ns":"NS", "nodeseek":"NS", "l":"L", "ld":"L", "linux":"L", "linux.do":"L"}
FIELDS = {
    "add": ("keywords", True), "remove": ("keywords", False),
    "addregex": ("regex", True), "removeregex": ("regex", False),
    "category": ("categories", True), "uncategory": ("categories", False),
    "author": ("authors", True), "unauthor": ("authors", False),
    "and": ("and", True), "unand": ("and", False), "exclude": ("exclude", True), "unexclude": ("exclude", False),
}
LABELS = {"keywords":"关键词", "regex":"正则", "categories":"分区", "authors":"作者", "exclude":"屏蔽词", "and":"组合"}
MENU = [
    ("start","查看使用说明"),("help","命令帮助"),("add","添加关键词"),
    ("remove","删除关键词"),("list","查看订阅规则"),("category","订阅分区"),
    ("uncategory","取消分区订阅"),("categories","查看已知分区"),
    ("giveaway","抽奖提醒开关"),("addregex","添加正则"),
    ("removeregex","删除正则"),("author","关注作者"),("unauthor","取消作者关注"),
    ("exclude","添加屏蔽词"),("unexclude","取消屏蔽词"),
    ("and","添加组合条件"),("unand","删除组合条件"),("on","开启单条规则"),("off","关闭单条规则"),("history","近期帖子与命中"),("mode","切换 RSS / 双源模式"),("pause","暂停论坛提醒"),("resume","恢复论坛提醒"),("reset","恢复配置文件默认规则"),("retryfailed","重试死信"),("status","查看运行状态"),
]
HELP = """🤖 ForumWatch 命令
论坛代码：ns = NodeSeek；l = Linux.do

/add ns 家宽 — 添加关键词
/remove ns 家宽 — 删除关键词
/list ns — 查看 NS 订阅（不填则查看两个论坛）
/category ns 交易 — 订阅整个分区
/uncategory ns 交易 — 取消分区订阅
/categories ns — 查看可用分区（L 站来自已接收 RSS）
/giveaway l on — 开启抽奖提醒；off 关闭抽奖专用规则
/addregex ns AT&T|Verizon — 添加正则
/removeregex ns AT&T|Verizon — 删除正则
/author ns 用户名 — 关注作者
/unauthor ns 用户名 — 取消作者关注
/exclude ns 求购 — 屏蔽词
/unexclude ns 求购 — 移除屏蔽词
/and ns category:交易 & kw:AT&T — 同时满足（& 两侧留空格）
/unand ns category:交易 & kw:AT&T — 删除组合
/off ns kw:家宽 — 暂停单条规则；/on ns kw:家宽 恢复
/history ns — 最近 10 帖；/history ns matched 仅命中过的帖
/pause ns — 暂停新提醒
/resume ns — 恢复新提醒
/reset ns confirm — 恢复 config.toml 中的 NS 规则
/retryfailed ns confirm — 手动重试 NS 永久失败通知
/mode — 查看并切换数据源；rss 仅 RSS，dual 双源
/status — 查看接收、匹配和发送状态
/help — 查看帮助

规则即时生效，重启仍保留；已进入发送队列的提醒不撤回。"""

NS_CATEGORIES = ("日常","技术","情报","测评","交易","拼车","推广","生活","Dev","贴图","曝光","沙盒")

def owner_message(update, owner_id):
    """Only accept direct commands from the configured private-chat owner."""
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    if (owner_id > 0 and chat.get("type") == "private" and
        chat.get("id") == owner_id and sender.get("id") == owner_id and
        not sender.get("is_bot") and isinstance(message.get("text"), str)):
        return message["text"]
    return None

MODE_BUTTONS = {"⚡ 双源模式":"/mode dual","🌐 RSS 模式":"/mode rss","📊 运行状态":"/status","📋 订阅列表":"/list"}
MODE_KEYBOARD = {"keyboard":[["⚡ 双源模式","🌐 RSS 模式"],["📊 运行状态","📋 订阅列表"]],"resize_keyboard":True}
MODE_KEY = "monitor:mode"

class ModeController:
    """Persistent desired mode; worker lifetime is reconciled by the monitor."""
    def __init__(self,store,default,readiness,locked=None):
        self.store=store
        self.readiness=readiness
        self.locked=locked
        self.changed=asyncio.Event()
        saved=store.get(MODE_KEY)
        self.mode=default if locked or saved not in ("rss","dual") else saved
        self.tg_state="已关闭" if self.mode=="rss" else "等待连接"
    def describe(self):
        label={"rss":"🌐 RSS-only","dual":"⚡ TG + RSS 双源","tg":"仅 TG"}[self.mode]
        note=self.readiness() if self.mode!="rss" else None
        return "监控模式："+label+"\n频道连接："+self.tg_state+("\n"+note if note else "")+("\n"+self.locked if self.locked else "")
    def request(self, mode):
        if not mode:
            return self.describe()+"\n可点击下方模式按钮或发送 /mode rss、/mode dual。"
        if mode not in ("rss","dual"):
            return "用法：/mode rss 或 /mode dual"
        if self.locked:
            return self.describe()+"\n当前启动参数锁定了模式。"
        if mode=="dual":
            missing=self.readiness()
            if missing:
                return "未切换模式："+missing
        if mode==self.mode:
            return self.describe()
        self.store.set(MODE_KEY,mode)
        self.mode=mode
        self.tg_state="等待连接" if mode=="dual" else "正在断开"
        self.changed.set()
        return "✅ 已保存模式切换，后台正在应用。\n"+self.describe()

class CommandManager:
    def __init__(self, store, modes=None):
        self.store = store
        self.modes = modes
        self.defaults = copy.deepcopy(store.rules.rules)
        self.rules = copy.deepcopy(self.defaults)
        for site in ("NS","L"):
            saved = store.get("rules:"+site)
            if saved is not None:
                self.rules[site] = json.loads(saved)
        store.rules = Rules(self.rules)

    def save(self, site, new):
        # Compile regex before committing; on invalid input preserve old rules.
        candidate = copy.deepcopy(self.rules)
        candidate[site] = new
        compiled = Rules(candidate)
        self.store.set("rules:"+site, json.dumps(new,ensure_ascii=False))
        self.rules = candidate
        self.store.rules = compiled

    def show(self, site):
        r = self.rules.get(site,{})
        lines = [f"[{site}] {'⏸ 暂停' if r.get('paused') else '✅ 运行'}"]
        for field,label in LABELS.items():
            values = r.get(field,[])
            disabled=r.get("disabled",{}).get(field,[])
            lines.append(label + "：" + ("、".join(("⏸ " if rule_key(field,v) in disabled else "")+v for v in values) if values else "无"))
        lines.append("抽奖：" + ("开启" if r.get("giveaways") else "关闭"))
        return "\n".join(lines)

    def status(self):
        counts = self.store.db.execute("""SELECT site,count(*) total,
             sum(tg) tg,sum(rss) rss,sum(tg=1 AND rss=1) both,
             sum(decision='matched') matched,sum(ever_matched) ever_matched FROM posts GROUP BY site""").fetchall()
        q = self.store.db.execute("SELECT state,count(*) n FROM outbox GROUP BY state").fetchall()
        lines = ["📊 ForumWatch 状态（累计）"]
        if self.modes: lines.append(self.modes.describe())
        for row in counts:
            lines.append(f"{row['site']}：接收 {row['total']}，TG {row['tg']}，RSS {row['rss']}，双源 {row['both']}，当前匹配 {row['matched']}，历史命中过 {row['ever_matched']}")
        if not counts: lines.append("尚未接收到帖子")
        lines.append("队列：" + ("，".join(f"{r['state']}={r['n']}" for r in q) if q else "空"))
        for source,h in self.store.health_status():
            if source.startswith("TG ") and self.modes and self.modes.mode=="rss": continue
            stamp=datetime.fromtimestamp(h["last_ok"],timezone.utc).strftime("%m-%d %H:%M UTC") if h.get("last_ok") else "未成功"
            lines.append(f"{source}：{h['status']}，连续失败 {h['failures']}，最近成功 {stamp}")
        return "\n".join(lines)

    def handle(self, text):
        text=MODE_BUTTONS.get(text.strip(),text)
        parts = text.strip().split(maxsplit=2)
        if not parts or not parts[0].startswith("/"):
            return None
        cmd = parts[0][1:].split("@",1)[0].lower()
        if cmd in ("start","help"):
            return HELP
        if cmd == "status":
            return self.status()
        if cmd == "mode":
            if not self.modes:
                return "此实例不支持动态模式切换。"
            return self.modes.request(parts[1].lower() if len(parts)==2 else "" if len(parts)==1 else "invalid")
        if cmd == "list" and len(parts)==1:
            return self.show("NS")+"\n\n"+self.show("L")
        site = SITES.get(parts[1].casefold()) if len(parts)>=2 else None
        if site is None and cmd=="retryfailed" and len(parts)>=2 and parts[1].casefold()=="health":
            if len(parts)!=3 or parts[2].strip().casefold()!="confirm": return "确认重试故障告警：/retryfailed health confirm"
            return f"已重新排队 {self.store.requeue_dead('HEALTH')} 条故障告警"
        if site is None:
            return "请指定论坛 ns 或 l。发送 /help 查看命令。"
        if cmd=="list":
            return self.show(site)
        if cmd=="history":
            arg=parts[2].strip().casefold() if len(parts)==3 else ""
            if arg not in ("","matched"): return "用法：/history ns [matched]"
            rows=self.store.history(site,arg=="matched")
            return "\n\n".join(f"{clip_utf16(p['title'],100)}\n{p['decision']}/{p['delivery']} 命中：{clip_utf16(p['last_match_reason'] or p['reason'] or '-',100)}\n{p['url']}" for p in rows) or "暂无记录"
        if cmd=="categories":
            known = [r[0] for r in self.store.db.execute(
                "SELECT DISTINCT category FROM posts WHERE site=? AND category<>'' ORDER BY category",(site,))]
            if site=="NS": known = list(dict.fromkeys(NS_CATEGORIES+tuple(known)))
            return f"[{site}] 已知分区：\n"+("、".join(known) if known else "暂未收到带分类的 RSS 帖子")
        new=copy.deepcopy(self.rules.get(site,{}))
        if cmd in ("pause","resume"):
            new["paused"] = cmd=="pause"
            self.save(site,new)
            return f"[{site}] 已{'暂停' if new['paused'] else '恢复'}新提醒。"
        val = parts[2].strip() if len(parts)==3 else ""
        if cmd in ("on","off"):
            prefix,sep,value=val.partition(":")
            field=RULE_FIELDS.get(prefix.casefold()) if sep else None
            value=value.strip()
            if not field or not value:
                return "用法：/off ns kw:家宽（支持 kw/regex/category/author/exclude/and）"
            key=rule_key(field,value)
            if not any(rule_key(field,v)==key for v in new.get(field,[])):
                return "没有找到该规则；先用 /list 查看"
            disabled=new.setdefault("disabled",{}).setdefault(field,[])
            if cmd=="off" and key not in disabled: disabled.append(key)
            if cmd=="on" and key in disabled: disabled.remove(key)
            self.save(site,new)
            return f"[{site}] 已{'关闭' if cmd=='off' else '开启'}：{value}"
        if cmd=="reset":
            if val.lower()!="confirm":
                return f"恢复 {site} 规则会删除你的 Bot 自定义订阅；确认请发送 /reset {site.lower()} confirm"
            candidate=copy.deepcopy(self.rules)
            candidate[site]=copy.deepcopy(self.defaults.get(site,{}))
            compiled=Rules(candidate)
            self.store.unset("rules:"+site)
            self.rules=candidate
            self.store.rules=compiled
            return f"[{site}] 已恢复启动时加载的 config.toml 规则；重启后将读取最新文件。"
        if cmd=="retryfailed":
            if val.lower()!="confirm":
                return f"重新投递死信前请先修复接收端问题。确认请发送 /retryfailed {site.lower()} confirm"
            count=self.store.requeue_dead(site)
            return f"[{site}] 已重新排队 {count} 条失败通知。"
        if cmd=="giveaway":
            if val.casefold() not in ("on","off"):
                return "用法：/giveaway ns on 或 /giveaway ns off"
            new["giveaways"]=val.casefold()=="on"
            self.save(site,new)
            return f"[{site}] 抽奖专用规则已{'开启' if new['giveaways'] else '关闭'}。"
        if cmd not in FIELDS:
            return "未知命令，发送 /help 查看。"
        field, add = FIELDS[cmd]
        if not val or len(val)>200:
            return "请输入 1–200 字符的规则。"
        if field=="and" and add and not combo_terms(val):
            return "组合规则至少两个条件，使用两侧有空格的 &；可用 kw:、category:、author:"
        if field=="regex" and add:
            try: re.compile(val,re.I)
            except re.error: return "正则表达式无效，原规则未修改。"
        values=list(new.get(field,[]))
        existing=next((x for x in values if (x==val if field=="regex" else x.casefold()==val.casefold())),None)
        if add:
            if existing is not None: return f"[{site}] {LABELS[field]}已存在：{existing}"
            if len(values)>=100: return "该类规则已达到 100 条上限。"
            values.append(val)
        else:
            if existing is None: return f"[{site}] 没有找到该{LABELS[field]}。"
            values.remove(existing)
            disabled=new.get("disabled",{}).get(field,[])
            key=rule_key(field,existing)
            if key in disabled: disabled.remove(key)
        new[field]=values
        self.save(site,new)
        return f"[{site}] 已{'添加' if add else '删除'}{LABELS[field]}：{val}"

async def api(client, token, method, payload, timeout=40):
    return await client.post(f"https://api.telegram.org/bot{token}/{method}",json=payload,timeout=timeout)

async def reply(client, token, owner, text, keyboard=False):
    # UTF-16-safe upper bound even for emoji; sequential replies.
    for i in range(0,len(text),1500):
        chunk=text[i:i+1500]
        for _ in range(3):
            payload={"chat_id":owner,"text":chunk}
            if keyboard and i+1500>=len(text): payload["reply_markup"]=MODE_KEYBOARD
            r=await api(client,token,"sendMessage",payload)
            if r.is_success and r.json().get("ok"): break
            if r.status_code==429:
                await asyncio.sleep(max(1,int(r.json().get("parameters",{}).get("retry_after",1))))
                continue
            log.warning("Command reply failed HTTP %s",r.status_code)
            break
        await asyncio.sleep(1.1)

async def command_loop(manager,client,token,owner_id):
    if owner_id<=0:
        log.warning("Bot commands disabled: CHAT_ID must be a positive private user ID")
        return
    key="bot:offset:"+token.split(":",1)[0]
    offset=int(manager.store.get(key,"0"))
    try:
        r=await api(client,token,"setMyCommands",{
            "scope":{"type":"chat","chat_id":owner_id},
            "commands":[{"command":c,"description":d} for c,d in MENU]})
        if not r.is_success: log.warning("Command menu registration HTTP %s",r.status_code)
    except Exception as e:
        log.warning("Menu registration failed: %s",type(e).__name__)
    delay=2
    while True:
        try:
            r=await api(client,token,"getUpdates",{"offset":offset,"timeout":25,"allowed_updates":["message"]})
            if r.status_code==409:
                log.warning("Bot commands conflict: remove webhook or other polling instance")
                await asyncio.sleep(60)
                continue
            if r.status_code==429:
                await asyncio.sleep(max(1,int(r.json().get("parameters",{}).get("retry_after",5))))
                continue
            r.raise_for_status()
            payload=r.json()
            if not payload.get("ok"):
                raise RuntimeError("getUpdates rejected")
            for upd in payload.get("result",[]):
                next_offset=int(upd["update_id"])+1
                text=owner_message(upd,owner_id)
                if text is not None:
                    response=manager.handle(text)
                    if response:
                        cmd=MODE_BUTTONS.get(text.strip(),text).split(maxsplit=1)[0].split("@",1)[0].lower()
                        await reply(client,token,owner_id,response,keyboard=bool(manager.modes and cmd in ("/start","/help","/mode","/status")))
                # Changes are persisted before acknowledgment. Add/remove/set commands are
                # idempotent, so a replay after a network error won't duplicate a rule.
                offset=max(offset,next_offset)
                manager.store.set(key,offset)
            delay=2
        except Exception as e:
            log.warning("Bot command poll failed: %s",type(e).__name__)
            await asyncio.sleep(delay)
            delay=min(60,delay*2)
