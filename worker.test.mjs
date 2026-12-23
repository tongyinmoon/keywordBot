import test from "node:test";
import assert from "node:assert/strict";
import { DatabaseSync } from "node:sqlite";
import { readFileSync } from "node:fs";
import { topic, parseFeed, defaultRules, match, command, webhook, pollFeed, tick, drain, getRules } from "./worker.mjs";

function database(){
 const sql=new DatabaseSync(":memory:");
 sql.exec(readFileSync(new URL("./schema.sql",import.meta.url),"utf8"));
 class Statement {
  constructor(q,args=[]){this.q=q;this.args=args;}
  bind(...a){return new Statement(this.q,a);}
  first(){return Promise.resolve(sql.prepare(this.q).get(...this.args)||null);}
  all(){return Promise.resolve({results:sql.prepare(this.q).all(...this.args)});}
  run(){const r=sql.prepare(this.q).run(...this.args);return Promise.resolve({meta:{changes:Number(r.changes)}});}
 }
 return {sql,prepare:q=>new Statement(q),async batch(stmts){sql.exec("BEGIN");try{const out=[];for(const s of stmts)out.push(await s.run());sql.exec("COMMIT");return out;}catch(e){sql.exec("ROLLBACK");throw e;}}};
}
const feed=(site,ids)=>`<?xml version="1.0"?><rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/"><channel>${ids.map(id=>`<item><title>AT&amp;T ISP 家宽 ${id}</title><link>${site==="ns"?`https://www.nodeseek.com/post-${id}-1`:`https://linux.do/t/topic/${id}`}</link><description><![CDATA[<p>补货</p>]]></description><category>${site==="ns"?"trade":"福利羊毛"}</category><dc:creator>Alice</dc:creator></item>`).join("")}</channel></rss>`;
const env=DB=>({DB,BOT_TOKEN:"fake",CHAT_ID:"42",WEBHOOK_SECRET:"abc-xyz"});
test("canonical topic and RSS parse",()=>{
 assert.equal(topic("https://nodeseek.com/post-123-4").id,"123");
 assert.equal(topic("https://linux.do/t/foo/234/2").id,"234");
 assert.equal(topic("https://nodeseek.com.example/post-123-1"),null);
 const [p]=parseFeed(feed("ns",[1]),"ns");
 assert.equal(p.title,"AT&T ISP 家宽 1");
 assert.equal(p.body,"补货");assert.equal(p.category,"交易");assert.equal(p.author,"Alice");
 assert.throws(()=>parseFeed("<html>challenge</html>","ns"));
 assert.throws(()=>parseFeed("<!DOCTYPE foo><rss/>","ns"));
});
test("word boundaries and AND rules",()=>{
 const p={title:"attack display whisper 赠送流量",body:"",category:"交易",author:"Alice"};
 assert.equal(match(p,defaultRules("ns")).reason,"");
 assert.notEqual(match({...p,title:"ISP节点"},defaultRules("ns")).reason,"");
 const r={...defaultRules("ns"),keywords:[],regex:[],giveaway:false,and:["category:交易 & kw:AT&T"]};
 assert.equal(match({...p,title:"AT&T"},r).decision,"matched");
 assert.equal(match({...p,title:"AT&T",category:"日常"},r).decision,"no_match");
});
test("persistent commands and category matching",async()=>{
 const db=database();
 await command(db,"/add ns MegaBox");
 await command(db,"/category ns 情报");
 await command(db,"/and ns category:交易 & kw:ATT");
 assert.ok((await getRules(db,"ns")).keywords.includes("MegaBox"));
 assert.ok((await getRules(db,"ns")).categories.includes("情报"));
 assert.equal((await getRules(db,"ns")).and.length,1);
 assert.match(await command(db,"/reset ns"),/确认/);
 await command(db,"/reset ns confirm");
 assert.ok(!(await getRules(db,"ns")).keywords.includes("MegaBox"));
});
test("webhook verifies secret and owner",async()=>{
 const db=database(),e=env(db);
 const req=(secret,id)=>new Request("https://bot.example/telegram",{method:"POST",headers:{"X-Telegram-Bot-Api-Secret-Token":secret},body:JSON.stringify({message:{chat:{id,type:"private"},from:{id},text:"/add ns secretword"}})});
 assert.equal((await webhook(req("wrong",42),e)).status,403);
 assert.equal((await webhook(req(e.WEBHOOK_SECRET,43),e)).status,200);
 assert.ok(!(await getRules(db,"ns")).keywords.includes("secretword"));
 const r=await webhook(req(e.WEBHOOK_SECRET,42),e);
 assert.equal((await r.json()).method,"sendMessage");
 assert.ok((await getRules(db,"ns")).keywords.includes("secretword"));
});
test("baseline, dedupe, conditional requests and delivery",async()=>{
 const db=database(),e=env(db);let ids=[1,2],sends=0,conditions=[];
 const mock=async(url,opts)=>{
  if(url.includes("api.telegram.org")){sends++;return Response.json({ok:true});}
  conditions.push(opts.headers["If-None-Match"]||"");
  const site=url.includes("nodeseek")?"ns":"l";
  return new Response(feed(site,ids),{headers:{"etag":"test-etag"}});
 };
 await tick(e,mock);assert.equal(sends,0);
 ids=[3,2];await tick(e,mock);assert.equal(sends,2);
 await tick(e,mock);assert.equal(sends,2);
 assert.ok(conditions.includes("test-etag"));
 assert.equal(db.sql.prepare("SELECT count(*) n FROM posts WHERE state='sent'").get().n,2);
});
test("403 backoff, other RSS unaffected",async()=>{
 const db=database(),e=env(db);let calls=0;
 await pollFeed(e,"ns",async()=>{calls++;return new Response("Forbidden",{status:403})});
 await pollFeed(e,"ns",async()=>{calls++;return new Response("Forbidden",{status:403})});
 assert.equal(calls,1);
 await pollFeed(e,"l",async()=>new Response(feed("l",[2])));
 assert.equal(db.sql.prepare("SELECT count(*) n FROM posts WHERE site='l'").get().n,1);
});
test("dead letter, explicit requeue, 429 backoff",async()=>{
 const db=database(),e=env(db);
 await pollFeed(e,"ns",()=>new Response(feed("ns",[1])));
 await pollFeed(e,"ns",()=>new Response(feed("ns",[2])));
 await drain(e,()=>Response.json({ok:false},{status:400}));
 assert.equal(db.sql.prepare("SELECT state FROM posts WHERE id='2'").get().state,"dead");
 await command(db,"/retryfailed ns confirm");
 await drain(e,()=>Response.json({ok:false,parameters:{retry_after:60}},{status:429}));
 const p=db.sql.prepare("SELECT state,attempts,due FROM posts WHERE id='2'").get();
 assert.equal(p.state,"pending");assert.equal(p.attempts,1);assert.ok(p.due>Date.now());
});
test("cron lock prevents overlapping tick",async()=>{
 const db=database(),e=env(db);
 db.sql.prepare("INSERT INTO leases VALUES('cron','other',?)").run(Date.now()+1000);
 let calls=0;await tick(e,()=>{calls++;return new Response(feed("ns",[1]));});assert.equal(calls,0);
});
test("AND preserves literal ampersands and rejects partial match",async()=>{
 const db=database();
 const r={...defaultRules("ns"),keywords:[],regex:[],giveaway:false,and:["category:交易 & kw:AT&T"]};
 assert.equal(match({title:"AT and test",body:"",category:"交易"},r).decision,"no_match");
 assert.equal(match({title:"AT&T",body:"",category:"交易"},r).decision,"matched");
 assert.match(await command(db,"/and ns kw:AT&T"),/至少/);
});
test("independent rule switch persists and deletion clears disabled state",async()=>{
 const db=database();
 await command(db,"/add ns MegaBox");
 await command(db,"/off ns kw:MegaBox");
 const p={title:"MegaBox",body:"",category:"交易"};
 assert.equal(match(p,await getRules(db,"ns")).decision,"no_match");
 assert.match(await command(db,"/list ns"),/⏸ MegaBox/);
 await command(db,"/on ns kw:MegaBox");
 assert.equal(match(p,await getRules(db,"ns")).decision,"matched");
 await command(db,"/off ns kw:MegaBox");
 await command(db,"/remove ns MegaBox");
 await command(db,"/add ns MegaBox");
 assert.equal(match(p,await getRules(db,"ns")).decision,"matched");
});
test("history distinguishes matched and baseline",async()=>{
 const db=database(),e=env(db);
 await pollFeed(e,"ns",()=>new Response(feed("ns",[1])));
 await pollFeed(e,"ns",()=>new Response(feed("ns",[2])));
 assert.match(await command(db,"/history ns matched"),/post-2-1/);
 assert.doesNotMatch(await command(db,"/history ns matched"),/post-1-1/);
 assert.match(await command(db,"/history ns"),/post-1-1/);
});
test("source alerts and recovery are queued once across failures",async()=>{
 const db=database(),e=env(db),sent=[];
 const fail=()=>new Response("error",{status:503});
 const ready=()=>db.sql.exec("UPDATE kv SET value=json_set(value,'$.next',0) WHERE key='feed:ns'");
 for(let i=0;i<4;i++){ready();await pollFeed(e,"ns",fail);}
 const mock=async(url,opts)=>{sent.push(JSON.parse(opts.body));return Response.json({ok:true});};
 await drain(e,mock);
 assert.equal(sent.length,1);
 assert.match(sent[0].text,/连续 3 次/);
 assert.equal(sent[0].reply_markup,undefined);
 ready();await pollFeed(e,"ns",()=>new Response(feed("ns",[1])));
 await drain(e,mock);
 assert.equal(sent.length,2);assert.match(sent[1].text,/已恢复/);
 await pollFeed(e,"ns",()=>new Response(feed("ns",[1])));
 await drain(e,mock);assert.equal(sent.length,2);
});
