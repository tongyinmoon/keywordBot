import { XMLParser } from "fast-xml-parser";

export const FEEDS = {
  ns: "https://rss.nodeseek.com/",
  l: "https://linux.do/latest.rss",
};
const NS_CATEGORIES = {daily:"日常",tech:"技术",info:"情报",review:"测评",trade:"交易",carpool:"拼车",promotion:"推广",life:"生活",dev:"Dev","photo-share":"贴图",exposure:"曝光",sandbox:"沙盒"};
const MAX_XML_BYTES = 512 * 1024;
const MAX_RETRIES = 12;
const MAX_SEND_PER_TICK = 8;
const RETENTION_DAYS = 30;
const DEFAULTS = {
 ns: {keywords:["家宽","AT&T","Verizon","Spectrum","补货"],regex:["\\b(?:ATT|ISP|DMIT)\\b","搬瓦工"],categories:[],authors:[],exclude:[],and:[],giveaway:true,paused:false},
 l: {keywords:["家宽","AT&T","Verizon","VPS","补货"],regex:["\\b(?:ATT|ISP)\\b"],categories:[],authors:[],exclude:[],and:[],giveaway:true,paused:false},
};
const parser = new XMLParser({ignoreAttributes:false,removeNSPrefix:true,parseTagValue:false,trimValues:true,processEntities:false});
const array = x => x == null ? [] : Array.isArray(x) ? x : [x];
const str = x => typeof x === "string" ? x : typeof x === "number" ? String(x) : x?.["#text"] || "";
const lower = x => String(x ?? "").toLowerCase();
function decode(s) {
 return String(s).replace(/&(#x[0-9a-f]+|#\d+|amp|lt|gt|quot|apos|nbsp);/gi,(m,k)=>{
  const v={amp:"&",lt:"<",gt:">",quot:'"',apos:"'",nbsp:" "}[lower(k)];
  if(v!==undefined)return v;
  try{return String.fromCodePoint(k[1]?.toLowerCase()==="x"?parseInt(k.slice(2),16):parseInt(k.slice(1),10));}catch{return m;}
 });
}
export function plain(value){return decode(decode(str(value)).replace(/<[^>]+>/g," ")).replace(/\s+/g," ").trim();}
export function topic(url) {
 try {
  const u=new URL(decode(str(url)));
  if(!["https:","http:"].includes(u.protocol))return null;
  if(["nodeseek.com","www.nodeseek.com"].includes(u.hostname)){
   const m=u.pathname.match(/^\/post-(\d+)(?:-\d+)?\/?$/);
   if(m)return {site:"ns",id:m[1],url:`https://www.nodeseek.com/post-${m[1]}-1`};
  }
  if(["linux.do","www.linux.do"].includes(u.hostname)){
   const m=u.pathname.match(/^\/t\/(?:[^/]+\/)?(\d+)(?:\/\d+)?\/?$/);
   if(m)return {site:"l",id:m[1],url:`https://linux.do/t/topic/${m[1]}`};
  }
 }catch{}
 return null;
}
export function parseFeed(xml,site){
 if(xml.length>MAX_XML_BYTES || /<!DOCTYPE|<!ENTITY/i.test(xml))throw Error("unsupported XML");
 const parsed=parser.parse(xml);
 const channel=parsed?.rss?.channel;
 if(!channel || !channel.item)throw Error("invalid or empty RSS");
 const rows=[];
 for(const item of array(channel.item).slice(0,50)){
  const key=topic(item.link);
  if(!key || key.site!==site)continue;
  let category=plain(array(item.category)[0]);
  if(site==="ns")category=NS_CATEGORIES[category]||category;
  rows.push({...key,title:plain(item.title).slice(0,500),body:plain(item.description||item.encoded).slice(0,3000),category,author:plain(item.creator||item.author)});
 }
 if(!rows.length)throw Error("no recognized RSS topics");
 return Array.from(new Map(rows.map(r=>[r.id,r])).values());
}
export function defaultRules(site){return JSON.parse(JSON.stringify(DEFAULTS[site]));}
const RULE_FIELDS={kw:"keywords",regex:"regex",category:"categories",author:"authors",exclude:"exclude",and:"and"};
const ruleKey=(field,value)=>field==="regex"?value:lower(value);
const enabled=(r,field)=>(r[field]||[]).filter(v=>!(r.disabled?.[field]||[]).includes(ruleKey(field,v)));
function comboTerms(value){
 const terms=value.trim().split(/\s+&\s+/);
 if(terms.length<2||terms.some(t=>!t.trim()||(t.includes(":")&&!/^(category|author|kw):\s*\S/i.test(t))))return [];
 return terms;
}
function termMatch(term,post,text){
 const m=term.match(/^(category|author|kw):(.+)$/i);
 if(!m)return text.includes(lower(term));
 const [,field,value]=m;
 if(lower(field)==="kw")return text.includes(lower(value).trim());
 return lower(post[lower(field)])===lower(value).trim();
}
export function match(post,r){
 if(r.paused)return {reason:"",decision:"paused"};
 const text=lower(post.title+"\n"+post.body);
 if(enabled(r,"exclude").some(k=>k && text.includes(lower(k))))return {reason:"",decision:"excluded"};
 const reasons=enabled(r,"keywords").filter(k=>k && text.includes(lower(k)));
 for(const rule of enabled(r,"regex")){try{if(new RegExp(rule,"i").test(text))reasons.push(rule)}catch{}}
 if(post.category && enabled(r,"categories").some(c=>lower(c)===lower(post.category)))reasons.push("分区:"+post.category);
 if(post.author && enabled(r,"authors").some(a=>lower(a)===lower(post.author)))reasons.push("作者:"+post.author);
 if(r.giveaway && (/抽奖|开奖/.test(text)||/\bgiveaway\b/i.test(text)))reasons.push("抽奖");
 for(const rule of enabled(r,"and")){
  const terms=comboTerms(rule);
  if(terms.length>=2 && terms.every(t=>termMatch(t,post,text)))reasons.push("组合:"+rule);
 }
 return {reason:[...new Set(reasons)].join(", "),decision:reasons.length?"matched":"no_match"};
}
const clip=(text,n)=>String(text).slice(0,Math.max(0,n)).replace(/[\uD800-\uDBFF]$/,"");
function notification(p,reason){
 const text=`🔔 [${p.site.toUpperCase()}] ${p.title}\n命中：${reason}\n分区：${p.category||"未知"}\n作者：${p.author||"未知"}\n\n${p.body}`;
 return clip(text,3800-p.url.length-1)+"\n"+p.url;
}
async function get(db,key,def=null){
 const row=await db.prepare("SELECT value FROM kv WHERE key=?").bind(key).first();
 return row?JSON.parse(row.value):def;
}
async function set(db,key,value){
 await db.prepare("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value").bind(key,JSON.stringify(value)).run();
}
export async function getRules(db,site){return {...defaultRules(site),...await get(db,"rules:"+site,{})};}
function now(){return Date.now();}
async function feedState(db,site,state,next,ok){
 const alerted=!!state.alerted;
 let message="";
 if(ok&&alerted){message=`✅ RSS ${site.toUpperCase()} 数据源已恢复；故障期间可能漏帖。`;next.alerted=false;}
 else if(!ok&&next.failures>=3&&!alerted){message=`⚠️ RSS ${site.toUpperCase()} 连续 ${next.failures} 次检查失败（${next.status}）。该源可能漏帖，其他源继续运行。`;next.alerted=true;}
 else next.alerted=alerted;
 const stmts=[db.prepare("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value").bind("feed:"+site,JSON.stringify(next))];
 if(message)stmts.push(db.prepare("INSERT INTO posts(site,id,url,title,category,author,reason,decision,message,state,due,created) VALUES('health',?,'',?,'','','','health',?,'pending',?,?)").bind(crypto.randomUUID(),"RSS "+site,message,now(),now()));
 await db.batch(stmts);
}
async function bodyLimited(resp){
 const size=Number(resp.headers.get("content-length")||0);
 if(size>MAX_XML_BYTES)throw Error("RSS too large");
 const reader=resp.body?.getReader();
 if(!reader)throw Error("empty body");
 const decoder=new TextDecoder();let text="",bytes=0;
 try{
  while(true){const {done,value}=await reader.read();if(done)break;
   bytes+=value.byteLength;if(bytes>MAX_XML_BYTES)throw Error("RSS too large");
   text+=decoder.decode(value,{stream:true});
  }return text+decoder.decode();
 }finally{await reader.cancel().catch(()=>{});}
}
export async function pollFeed(env,site,fetcher=fetch){
 const db=env.DB,key="feed:"+site,state=await get(db,key,{ready:false,failures:0,next:0});
 if(state.next>now())return;
 let status="network error";
 try{
  const headers={"User-Agent":"KeywordBot/1.0 (personal RSS reader)"};
  if(state.etag)headers["If-None-Match"]=state.etag;
  if(state.modified)headers["If-Modified-Since"]=state.modified;
  const resp=await fetcher(FEEDS[site],{headers,signal:AbortSignal.timeout(10000)});
  status="HTTP "+resp.status;
  if(resp.status===304){
   await feedState(db,site,state,{...state,failures:0,next:0,last_ok:now(),status},true);
   return;
  }
  if(!resp.ok){
   let retry=Number(resp.headers.get("Retry-After"));
   if([403,429,503].includes(resp.status)){
    // No bypass: pause this source for at least five minutes.
    const delay=Math.max(300,Math.min(3600,60*2**Math.min(state.failures+1,6)),Number.isFinite(retry)?retry:0);
    await feedState(db,site,state,{...state,failures:state.failures+1,next:now()+delay*1000,status},false);
    return;
   }throw Error("HTTP failure");
  }
  const entries=parseFeed(await bodyLimited(resp),site);
  const existing=await db.prepare(`SELECT id FROM posts WHERE site=? AND id IN (${entries.map(()=>"?").join(",")})`).bind(site,...entries.map(e=>e.id)).all();
  const ids=new Set(existing.results.map(x=>x.id));
  const fresh=entries.filter(e=>!ids.has(e.id)).reverse();
  if(fresh.length){
   const rules=await getRules(db,site);
   const statements=[];
   // <100 bound parameters per statement; batch all inserts in one D1 transaction.
   for(let i=0;i<fresh.length;i+=7){
    const group=fresh.slice(i,i+7);
    const values=group.flatMap(p=>{
      const {reason,decision}=state.ready?match(p,rules):{reason:"",decision:"baseline"};
      return [site,p.id,p.url,p.title,p.category,p.author,reason,decision,reason?notification(p,reason):"",reason?"pending":"none",now(),now()];
    });
    statements.push(db.prepare(`INSERT OR IGNORE INTO posts(site,id,url,title,category,author,reason,decision,message,state,due,created) VALUES ${group.map(()=>"(?,?,?,?,?,?,?,?,?,?,?,?)").join(",")}`).bind(...values));
   }
   await db.batch(statements);
  }
  await feedState(db,site,state,{ready:true,failures:0,next:0,last_ok:now(),status,window:entries.length,
   etag:resp.headers.get("etag")||"",modified:resp.headers.get("last-modified")||""},true);
 }catch(e){
  const delay=Math.min(3600,60*2**Math.min(state.failures+1,6));
  await feedState(db,site,state,{...state,failures:state.failures+1,next:now()+delay*1000,status:status==="HTTP 200"?"parse failure":status},false);
  console.warn("RSS",site,status,e?.name||"error");
 }
}
async function send(env,p,fetcher){
 const resp=await fetcher(`https://api.telegram.org/bot${env.BOT_TOKEN}/sendMessage`,{
  method:"POST",headers:{"Content-Type":"application/json"},signal:AbortSignal.timeout(8000),
  body:JSON.stringify({chat_id:env.CHAT_ID,text:p.message,link_preview_options:{is_disabled:true},
    ...(p.url?{reply_markup:{inline_keyboard:[[{text:"查看原帖",url:p.url}]]}}:{})})
 });
 let json={};try{json=await resp.json();}catch{}
 return {ok:resp.ok&&json.ok===true,status:resp.status,retry:json.parameters?.retry_after};
}
export async function drain(env,fetcher=fetch){
 const db=env.DB;
 const rows=(await db.prepare("SELECT * FROM posts WHERE state='pending' AND due<=? ORDER BY due,created LIMIT ?").bind(now(),MAX_SEND_PER_TICK).all()).results;
 for(const p of rows){
  let result,pause=false;
  try{result=await send(env,p,fetcher);}catch{result={ok:false,status:0};}
  if(result.ok){
    await db.prepare("UPDATE posts SET state='sent',error='' WHERE site=? AND id=?").bind(p.site,p.id).run();
  }else{
    const tries=p.attempts+1;
    const dead=tries>=MAX_RETRIES||(result.status>=400&&result.status<500&&![408,429].includes(result.status));
    const delay=Math.max(60,Math.min(3600,60*2**Math.min(tries,6)),Number(result.retry)||0);
    await db.prepare("UPDATE posts SET state=?,attempts=?,due=?,error=? WHERE site=? AND id=?").bind(dead?"dead":"pending",tries,now()+delay*1000,result.status?`HTTP ${result.status}`:"network",p.site,p.id).run();
    pause=result.status===429;
  }
  if(pause)break;
 }
}
export async function tick(env,fetcher=fetch){
 const db=env.DB,owner=crypto.randomUUID();
 // Lease prevents overlapping retries if adjacent Cron invocations overlap.
 const lock=await db.prepare("INSERT INTO leases(name,owner,expires) VALUES('cron',?,?) ON CONFLICT(name) DO UPDATE SET owner=excluded.owner,expires=excluded.expires WHERE leases.expires<=?").bind(owner,now()+240000,now()).run();
 if(!lock.meta.changes)return;
 try{
  for(const site of Object.keys(FEEDS)){
   try{await pollFeed(env,site,fetcher)}catch(e){console.warn("source state error",site,e?.name);}
  }
  await drain(env,fetcher);
  // Cleanup once per UTC day, do not remove retryable or dead messages.
  const day=new Date().toISOString().slice(0,10);
  if(await get(db,"cleanup")!==day){
   await db.prepare("DELETE FROM posts WHERE created<? AND state IN ('none','sent')").bind(now()-RETENTION_DAYS*86400000).run();
   await set(db,"cleanup",day);
  }
 }finally{
  await db.prepare("DELETE FROM leases WHERE name='cron' AND owner=?").bind(owner).run();
 }
}
const SITE_NAMES={ns:"ns",nodeseek:"ns",l:"l",linux:"l","linux.do":"l"};
const FIELDS={add:["keywords",true],remove:["keywords",false],addregex:["regex",true],removeregex:["regex",false],
 category:["categories",true],uncategory:["categories",false],author:["authors",true],unauthor:["authors",false],
 exclude:["exclude",true],unexclude:["exclude",false],and:["and",true],unand:["and",false]};
const MENU=[
 ["start","命令帮助"],["add","添加关键词"],["remove","删除关键词"],["list","订阅列表"],["category","订阅板块"],
 ["uncategory","取消板块"],["categories","查看板块"],["giveaway","抽奖开关"],["addregex","添加正则"],["removeregex","删除正则"],
 ["and","添加组合规则"],["unand","删除组合规则"],["on","开启单条规则"],["off","关闭单条规则"],["author","关注作者"],["unauthor","取消作者"],["exclude","屏蔽词"],
 ["unexclude","删除屏蔽词"],["pause","暂停"],["resume","恢复"],["status","监控状态"],["history","近期帖子"],
 ["reset","恢复默认规则"],["retryfailed","重试失败通知"],
];
export {MENU};
const HELP=`🤖 KeywordBot · Workers / RSS
论坛：ns 或 l
/add ns 家宽  /remove ns 家宽
/category ns 交易  /uncategory ns 交易
/categories ns  /list  /list ns
/giveaway l on|off
/addregex ns ATT|Verizon  /removeregex ns ATT|Verizon
/and ns category:交易 & kw:AT&T  /unand ns category:交易 & kw:AT&T
/author ns 用户名  /unauthor ns 用户名
/exclude ns 求购  /unexclude ns 求购
/off ns kw:家宽  /on ns kw:家宽
/pause ns  /resume ns
/status  /history ns  /history ns matched
/reset ns confirm  /retryfailed ns confirm
规则即时生效，只匹配之后的新帖子；RSS 不保证全部帖子。
`;
function show(site,r){
 const fields={keywords:"关键词",regex:"正则",categories:"分区",authors:"作者",and:"组合",exclude:"屏蔽"};
 const lines=Object.entries(fields).map(([f,label])=>label+"："+(r[f].map(v=>((r.disabled?.[f]||[]).includes(ruleKey(f,v))?"⏸ ":"")+v).join(f==="and"?" / ":"、")||"无"));
 return [`[${site}] ${r.paused?"暂停":"运行"}`,...lines,"抽奖："+(r.giveaway?"开":"关")].join("\n");
}
export async function command(db,text){
 const parts=text.trim().match(/^\/([a-z]+)(?:@\w+)?(?:\s+(\S+))?(?:\s+([\s\S]+))?$/i);
 if(!parts)return null;
 const [,raw,siteArg,valueArg]=parts,cmd=lower(raw),site=SITE_NAMES[lower(siteArg)],value=(valueArg||"").trim();
 if(["start","help"].includes(cmd))return HELP;
 if(cmd==="status"){
  const states=await Promise.all(Object.keys(FEEDS).map(async s=>[s,await get(db,"feed:"+s,{status:"未检查"})]));
  const rows=(await db.prepare("SELECT site,state,COUNT(*) n FROM posts GROUP BY site,state").all()).results;
  return ["📊 RSS 状态",...states.map(([s,f])=>`${s}：${f.status} | ${f.last_ok?new Date(f.last_ok).toISOString():"未成功"} | 连续失败 ${f.failures||0} | 窗口 ${f.window||0}`),...rows.map(r=>`${r.site} ${r.state}=${r.n}`)].join("\n");
 }
 if(cmd==="list"&&!siteArg)return show("ns",await getRules(db,"ns"))+"\n\n"+show("l",await getRules(db,"l"));
 if(!site&&cmd==="retryfailed"&&lower(siteArg)==="health"){
  if(value!=="confirm")return "确认重试故障告警：/retryfailed health confirm";
  const result=await db.prepare("UPDATE posts SET state='pending',attempts=0,due=?,error='' WHERE site='health' AND state='dead'").bind(now()).run();
  return `已重试 ${result.meta.changes} 条故障告警`;
 }
 if(!site)return "指定论坛 ns 或 l，发送 /start 查看命令。";
 if(cmd==="categories"){
  const rows=(await db.prepare("SELECT DISTINCT category FROM posts WHERE site=? AND category<>''").bind(site).all()).results;
  return [...new Set([...(site==="ns"?Object.values(NS_CATEGORIES):[]),...rows.map(x=>x.category)])].join("、")||"暂无已识别分区";
 }
 if(cmd==="history"){
  if(value&&!["matched"].includes(value))return "用法：/history ns [matched]";
  const extra=value==="matched"?" AND decision='matched'":"";
  const rows=(await db.prepare("SELECT title,url,decision,state,reason FROM posts WHERE site=?"+extra+" ORDER BY created DESC LIMIT 10").bind(site).all()).results;
  return rows.map(p=>`${p.title.slice(0,100)}\n${p.decision}/${p.state} ${p.reason.slice(0,100)}\n${p.url}`).join("\n\n")||"暂无记录";
 }
 let r=await getRules(db,site);
 if(cmd==="list")return show(site,r);
 if(cmd==="reset"){
  if(value!=="confirm")return `确认恢复默认：/reset ${site} confirm`;
  await db.prepare("DELETE FROM kv WHERE key=?").bind("rules:"+site).run();return "已恢复默认规则";
 }
 if(cmd==="retryfailed"){
  if(value!=="confirm")return `修复问题后发送 /retryfailed ${site} confirm`;
  const result=await db.prepare("UPDATE posts SET state='pending',attempts=0,due=?,error='' WHERE site=? AND state='dead'").bind(now(),site).run();
  return `已重试 ${result.meta.changes} 条失败通知`;
 }
 if(["on","off"].includes(cmd)){
  const split=value.indexOf(":"),field=split<0?null:RULE_FIELDS[lower(value.slice(0,split))],v=value.slice(split+1).trim();
  if(!field||!v)return "用法：/off ns kw:家宽（支持 kw/regex/category/author/exclude/and）";
  const key=ruleKey(field,v);
  if(!r[field].some(x=>ruleKey(field,x)===key))return "没有找到该规则；先用 /list 查看";
  r.disabled??={};const list=r.disabled[field]??=[];
  if(cmd==="off"&&!list.includes(key))list.push(key);
  if(cmd==="on"&&list.includes(key))list.splice(list.indexOf(key),1);
 }else if(["pause","resume"].includes(cmd))r.paused=cmd==="pause";
 else if(cmd==="giveaway"){
  if(!["on","off"].includes(value))return "/giveaway ns on 或 off";
  r.giveaway=value==="on";
 }else if(FIELDS[cmd]){
  if(!value||value.length>200)return "规则长度 1–200 字符";
  const [field,add]=FIELDS[cmd];let list=r[field];
  if(field==="regex"&&add){try{new RegExp(value,"i")}catch{return "无效正则，未修改"}}
  if(field==="and"&&add&&!comboTerms(value).length)return "组合规则至少两个条件，& 两侧留空格；支持 kw:、category:、author:";
  // Exact duplicate detection for regex; other rules use case-insensitive comparison.
  const idx=list.findIndex(x=>field==="regex"?x===value:lower(x)===lower(value));
  if(add&&idx===-1){if(list.length>=50)return "该类规则最多 50 条";list.push(value);}
  if(!add&&idx!==-1){
   const key=ruleKey(field,list[idx]);
   list.splice(idx,1);
   if(r.disabled?.[field])r.disabled[field]=r.disabled[field].filter(x=>x!==key);
  }
 }else return HELP;
 await set(db,"rules:"+site,r);
 return "✅ 已更新\n"+show(site,r);
}
function sameSecret(a,b){
 if(!a||!b||a.length!==b.length)return false;
 let diff=0;for(let i=0;i<a.length;i++)diff|=a.charCodeAt(i)^b.charCodeAt(i);return diff===0;
}
export async function webhook(request,env){
 if(request.method!=="POST")return new Response("Method not allowed",{status:405});
 if(!sameSecret(request.headers.get("X-Telegram-Bot-Api-Secret-Token"),env.WEBHOOK_SECRET))return new Response("Forbidden",{status:403});
 const owner=Number(env.CHAT_ID);
 if(!Number.isSafeInteger(owner)||owner<=0)return new Response("Invalid owner",{status:500});
 let update;try{const text=await request.text();if(text.length>32768)return new Response("Too large",{status:413});update=JSON.parse(text);}catch{return new Response("Bad request",{status:400});}
 const m=update.message;
 if(m?.chat?.type!=="private"||m.chat.id!==owner||m.from?.id!==owner||m.from?.is_bot||typeof m.text!=="string")return new Response("ok");
 try{
  const reply=await command(env.DB,m.text);
  if(!reply)return new Response("ok");
  // Telegram accepts a method in the webhook response. Commands are idempotent.
  return Response.json({method:"sendMessage",chat_id:owner,text:clip(reply,3800),
    link_preview_options:{is_disabled:true},reply_markup:{keyboard:[["/list","/status"],["/history ns","/history l"],["/categories ns","/categories l"]],resize_keyboard:true}});
 }catch(e){console.warn("command failed",e?.name);return new Response("Retry later",{status:500});}
}
export default {
 async fetch(request,env){return new URL(request.url).pathname==="/telegram"?webhook(request,env):new Response("KeywordBot online");},
 async scheduled(controller,env){if(!env.BOT_TOKEN||!env.CHAT_ID)throw Error("missing Bot configuration");await tick(env);},
};
