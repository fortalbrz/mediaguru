# ruff: noqa: E501
"""The single HTML page of the web chat (``{{INFO}}`` is replaced by the server with escaped text)."""

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>mediaguru chat</title>
<style>
:root{--bg:#0f1220;--panel:#171b2e;--panel2:#1e2340;--text:#e8eaf6;--dim:#8d93b5;--line:#2a3050;
--accent:#7c9cff;--accent2:#b388ff;--ok:#4cd9a0;--bad:#ff6b81;--warn:#ffc857;--li:#4aa3ff;--x:#e8eaf6;
--shadow:0 8px 30px rgba(0,0,0,.35);color-scheme:dark}
@media(prefers-color-scheme:light){:root{--bg:#f3f5fb;--panel:#fff;--panel2:#eef1fb;--text:#1b1f36;--dim:#677094;
--line:#dde2f3;--accent:#4a66e0;--accent2:#7c4dff;--ok:#0c9f6c;--bad:#d6334f;--warn:#b7791f;--li:#0a66c2;--x:#111;
--shadow:0 8px 30px rgba(40,50,100,.12);color-scheme:light}}
*{box-sizing:border-box}
body{margin:0;height:100vh;display:flex;flex-direction:column;background:radial-gradient(1200px 600px at 10% -10%,
rgba(124,156,255,.15),transparent),radial-gradient(900px 500px at 100% 0,rgba(179,136,255,.12),transparent),var(--bg);
color:var(--text);font:15px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
header{display:flex;align-items:center;gap:14px;padding:14px 22px;border-bottom:1px solid var(--line);
backdrop-filter:blur(8px)}
.logo{width:34px;height:34px;border-radius:10px;background:linear-gradient(135deg,var(--accent),var(--accent2));
display:grid;place-items:center;font-weight:700;color:#fff;box-shadow:var(--shadow)}
header h1{font-size:17px;margin:0}header small{color:var(--dim);display:block;font-size:12px}
header .sp{flex:1}
.chip{border:1px solid var(--line);background:var(--panel);color:var(--text);border-radius:999px;padding:5px 12px;
font-size:12.5px;cursor:pointer;transition:.15s}
.chip:hover{border-color:var(--accent);transform:translateY(-1px)}
#log{flex:1;overflow-y:auto;padding:22px;scroll-behavior:smooth}
.wrap{max-width:900px;margin:0 auto;display:flex;flex-direction:column;gap:14px}
.msg{display:flex;gap:10px;animation:in .25s ease}
@keyframes in{from{opacity:0;transform:translateY(6px)}to{opacity:1}}
.msg.user{justify-content:flex-end}
.bubble{max-width:100%;padding:11px 15px;border-radius:16px;background:var(--panel);border:1px solid var(--line);
box-shadow:var(--shadow);overflow-wrap:anywhere}
.user .bubble{background:linear-gradient(135deg,var(--accent),var(--accent2));color:#fff;border:0;max-width:80%}
.error .bubble{border-color:var(--bad);color:var(--bad)}
.system .bubble{background:transparent;box-shadow:none;border-style:dashed;color:var(--dim);font-size:13.5px}
.bubble>:first-child{margin-top:0}.bubble>:last-child{margin-bottom:0}
.bubble table{border-collapse:collapse;margin:.6em 0;display:block;overflow-x:auto}
.bubble th,.bubble td{border:1px solid var(--line);padding:6px 11px;text-align:left}
.bubble th{background:var(--panel2)}
.bubble code{background:var(--panel2);padding:1px 6px;border-radius:6px;font:13px ui-monospace,Consolas,monospace}
.bubble pre{background:var(--panel2);padding:12px;border-radius:10px;overflow-x:auto}
.bubble pre code{background:none;padding:0}
.bubble blockquote{margin:.6em 0;padding:2px 12px;border-left:3px solid var(--accent);color:var(--dim)}
.bubble a{color:var(--accent)}.user .bubble a{color:#fff}
.bubble img,.shot{max-width:100%;border-radius:12px;display:block;margin-top:10px;box-shadow:var(--shadow)}
.drafts{display:grid;gap:12px;margin-top:12px}
.card{border:1px solid var(--line);border-left:4px solid var(--x);border-radius:12px;background:var(--panel2);overflow:hidden}
.card.linkedin{border-left-color:var(--li)}.card.bad{border-left-color:var(--bad)}
.card .top{display:flex;align-items:center;gap:8px;padding:8px 12px;font-size:12px;color:var(--dim)}
.badge{font-weight:700;letter-spacing:.04em;color:var(--x)}.linkedin .badge{color:var(--li)}
.count{margin-left:auto;font-variant-numeric:tabular-nums}.count.bad{color:var(--bad);font-weight:700}
.count.ok{color:var(--ok)}
.card .body{padding:2px 14px 12px}.card .part{padding:6px 0;border-top:1px dashed var(--line)}
.card .part:first-child{border:0}.n{color:var(--dim);font-size:12px}
.prob{color:var(--bad);font-size:13px;padding:0 14px 10px}
.copy{background:none;border:1px solid var(--line);color:var(--dim);border-radius:8px;cursor:pointer;font-size:11.5px;padding:2px 8px}
.copy:hover{color:var(--text);border-color:var(--accent)}
.actions{margin-top:12px;display:flex;gap:8px;flex-wrap:wrap}
button.go{background:linear-gradient(135deg,var(--accent),var(--accent2));color:#fff;border:0;border-radius:10px;
padding:8px 16px;font-weight:600;cursor:pointer;box-shadow:var(--shadow)}
button.go:hover{filter:brightness(1.08)}
button.ghost{background:transparent;border:1px solid var(--line);color:var(--text);border-radius:10px;padding:8px 14px;cursor:pointer}
footer{padding:14px 22px 20px}
form{max-width:900px;margin:0 auto;display:flex;gap:10px;align-items:flex-end;background:var(--panel);
border:1px solid var(--line);border-radius:18px;padding:8px;box-shadow:var(--shadow)}
form:focus-within{border-color:var(--accent)}
textarea{flex:1;resize:none;max-height:200px;min-height:24px;border:0;background:transparent;color:var(--text);
font:inherit;padding:8px 10px;outline:none}
#send{border-radius:12px;padding:10px 18px}
.typing{display:inline-flex;gap:4px}.typing i{width:7px;height:7px;border-radius:50%;background:var(--dim);animation:b 1s infinite}
.typing i:nth-child(2){animation-delay:.15s}.typing i:nth-child(3){animation-delay:.3s}
@keyframes b{50%{transform:translateY(-4px);opacity:.4}}
.hint{max-width:900px;margin:8px auto 0;color:var(--dim);font-size:12px;text-align:center}
</style>
</head>
<body>
<header>
<div class="logo">M</div>
<div><h1>mediaguru chat</h1><small id="info">{{INFO}}</small></div>
<div class="sp"></div>
<button class="chip" data-cmd="/help">/help</button>
<button class="chip" data-cmd="/thread">/thread</button>
<button class="chip" data-cmd="/common_topic dry">/common_topic</button>
</header>
<main id="log"><div class="wrap" id="wrap"></div></main>
<footer>
<form id="f">
<textarea id="t" rows="1" autofocus placeholder='Describe a post ("create a post about market risk management") or type /help'></textarea>
<button class="go" id="send" type="submit">Send</button>
</form>
<div class="hint">Enter sends · Shift+Enter new line · real publishing always needs /post (or the Publish button)</div>
</footer>
<script>
"use strict";
const $=s=>document.querySelector(s), wrap=$("#wrap"), log=$("#log"), t=$("#t");
let sid=localStorage.getItem("mg_sid");
if(!sid){sid=(crypto.randomUUID?crypto.randomUUID():String(Math.random()).slice(2)+Date.now()).replace(/[^A-Za-z0-9_-]/g,"").slice(0,40).padEnd(12,"0");localStorage.setItem("mg_sid",sid)}
let busy=false;
function el(tag,cls,text){const e=document.createElement(tag);if(cls)e.className=cls;if(text!==undefined)e.textContent=text;return e}
function copy(text,btn){navigator.clipboard.writeText(text).then(()=>{btn.textContent="copied";setTimeout(()=>btn.textContent="copy",1200)})}
function card(d){
  const c=el("div","card "+d.platform+(d.ok?"":" bad")), top=el("div","top");
  top.append(el("span","badge",d.platform.toUpperCase()+(d.parts&&d.parts.length?" THREAD":"")));
  if(d.language) top.append(el("span","",d.language));
  const cnt=el("span","count "+(d.ok?"ok":"bad"),d.length+"/"+d.limit), cb=el("button","copy","copy");
  cb.type="button"; cb.onclick=()=>copy(d.text,cb); top.append(cnt,cb); c.append(top);
  const body=el("div","body");
  if(d.parts_html&&d.parts_html.length){d.parts_html.forEach((h,i)=>{const p=el("div","part");p.append(el("div","n",(i+1)+"/"+d.parts_html.length));const b=el("div");b.innerHTML=h;p.append(b);body.append(p)})}
  else body.innerHTML=d.html;
  c.append(body);
  (d.problems||[]).forEach(p=>c.append(el("div","prob","! "+p)));
  return c;
}
function add(m){
  if(m.raw){const w=el("div","msg user"),b=el("div","bubble",m.text);w.append(b);wrap.append(w);return}
  const w=el("div","msg "+m.role), b=el("div","bubble"), body=el("div"); body.innerHTML=m.html; b.append(body);
  if(m.image){const i=el("img","shot");i.src=m.image;i.alt="generated image";b.append(i)}
  if(m.drafts&&m.drafts.length){const g=el("div","drafts");m.drafts.forEach(d=>g.append(card(d)));b.append(g)}
  if(m.pending){const a=el("div","actions"),go=el("button","go",m.pending),dry=el("button","ghost","Validate only (dry)");
    go.onclick=()=>run("/post");dry.onclick=()=>run("/dry");a.append(go,dry);b.append(a)}
  else if(m.drafts&&m.drafts.length&&m.role==="assistant"){const a=el("div","actions"),go=el("button","go","Publish"),dry=el("button","ghost","Validate only (dry)");
    go.onclick=()=>run("/post");dry.onclick=()=>run("/dry");a.append(go,dry);b.append(a)}
  w.append(b);wrap.append(w);
}
async function poll(){
  if(busy)return;
  try{const r=await fetch("/api/messages?session="+sid+"&since="+total);const j=await r.json();
    if(j.messages&&j.messages.length){const fresh=j.messages.filter(m=>!m.raw);total+=j.messages.length;fresh.forEach(add);log.scrollTop=log.scrollHeight}}catch(e){}
}
let total=0;
async function run(text){
  if(busy||!text.trim())return; busy=true;
  add({raw:true,text});
  const typing=el("div","msg assistant");const tb=el("div","bubble");const ty=el("span","typing");ty.append(el("i"),el("i"),el("i"));tb.append(ty);typing.append(tb);wrap.append(typing);log.scrollTop=log.scrollHeight;
  try{
    const r=await fetch("/api/send",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({session:sid,text})});
    const j=await r.json(); typing.remove();
    if(!r.ok){add({role:"error",html:"<p></p>",text:j.detail||"error"});wrap.lastChild.querySelector("p").textContent=j.detail||"request failed"}
    else{const fresh=(j.messages||[]).filter(m=>!m.raw);total+=(j.messages||[]).length;fresh.forEach(add)}
  }catch(e){typing.remove();const m=el("div","msg error");m.append(el("div","bubble","connection error: "+e));wrap.append(m)}
  busy=false; log.scrollTop=log.scrollHeight;
}
$("#f").addEventListener("submit",e=>{e.preventDefault();const v=t.value;t.value="";t.style.height="auto";run(v)});
t.addEventListener("keydown",e=>{if(e.key==="Enter"&&!e.shiftKey){e.preventDefault();$("#f").requestSubmit()}});
t.addEventListener("input",()=>{t.style.height="auto";t.style.height=Math.min(t.scrollHeight,200)+"px"});
document.querySelectorAll("[data-cmd]").forEach(b=>b.onclick=()=>run(b.dataset.cmd));
(async()=>{ // restore the conversation of this browser session
  try{const r=await fetch("/api/messages?session="+sid+"&since=0");const j=await r.json();
    total=(j.messages||[]).length;(j.messages||[]).forEach(add);
    if(!total)run("/help");}catch(e){}
  log.scrollTop=log.scrollHeight; setInterval(poll,3000);
})();
</script>
</body>
</html>
"""
