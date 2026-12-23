// Use Node >=20. Read secrets only from your own local environment; never print them.
import { MENU } from "./worker.mjs";
const token=process.env.BOT_TOKEN,secret=process.env.WEBHOOK_SECRET,owner=Number(process.env.CHAT_ID);
const target=process.argv[2];
if(!token||!secret||!Number.isSafeInteger(owner)||owner<=0||!target){
 console.error("Usage: BOT_TOKEN / WEBHOOK_SECRET / CHAT_ID via environment, node setup-webhook.mjs https://your-worker.workers.dev");
 process.exit(1);
}
try{
 const url=new URL(target);
 if(url.protocol!=="https:"||url.username||url.password||url.search||url.hash)throw Error("Invalid Worker URL");
 url.pathname="/telegram";
 if(!/^[A-Za-z0-9_-]{1,256}$/.test(secret))throw Error("Invalid webhook secret");
 async function call(method,payload){
  const r=await fetch(`https://api.telegram.org/bot${token}/${method}`,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload),signal:AbortSignal.timeout(15000)});
  if(!r.ok||!(await r.json()).ok)throw Error(`Telegram ${method} failed HTTP ${r.status}`);
 }
 await call("setWebhook",{url:url.toString(),secret_token:secret,max_connections:1,allowed_updates:["message"]});
 await call("setMyCommands",{scope:{type:"chat",chat_id:owner},commands:MENU.map(([command,description])=>({command,description}))});
 console.log("Webhook and private command menu configured.");
}catch(e){console.error("Setup failed; verify URL, bot token, owner chat ID and webhook secret.");process.exit(1);}
