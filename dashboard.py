#!/usr/bin/env python3
"""JobWatch dashboard + scheduler in one process.   Run:  python dashboard.py
Open http://127.0.0.1:5055
"""
import threading

from flask import Flask, jsonify, request, Response

import jobwatch as jw

app = Flask(__name__)
STATUSES = ["new", "saved", "applied", "interview", "offer", "rejected", "ignored"]


def rows(q, args=()):
    con = jw.db()
    try:
        return [dict(r) for r in con.execute(q, args).fetchall()]
    finally:
        con.close()


def execute(q, args=()):
    con = jw.db()
    try:
        con.execute(q, args)
        con.commit()
    finally:
        con.close()


@app.get("/")
def index():
    return Response(PAGE, mimetype="text/html")


@app.get("/api/stats")
def stats():
    cfg = jw.load_config()
    con = jw.db()
    one = lambda q, a=(): con.execute(q, a).fetchone()[0]  # noqa: E731
    today = jw.dt.date.today().isoformat()
    out = dict(
        new_today=one("SELECT COUNT(*) FROM jobs WHERE first_seen>=? AND source='auto'", (today,)),
        open_roles=one("SELECT COUNT(*) FROM jobs WHERE active=1 AND status IN ('new','saved')"),
        fresher_open=one("SELECT COUNT(*) FROM jobs WHERE active=1 AND fresher=1 AND status IN ('new','saved')"),
        priority_open=one("SELECT COUNT(*) FROM jobs WHERE active=1 AND priority=1 AND status IN ('new','saved')"),
        applied=one("SELECT COUNT(*) FROM jobs WHERE status IN ('applied','interview','offer','rejected')"),
        interviews=one("SELECT COUNT(*) FROM jobs WHERE status='interview'"),
        offers=one("SELECT COUNT(*) FROM jobs WHERE status='offer'"),
        interval_hours=cfg.get("interval_hours", 3),
    )
    last = con.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    out["last_run"] = dict(last) if last else None
    out["health"] = [dict(r) for r in con.execute(
        "SELECT * FROM source_health ORDER BY fail_streak DESC, source")]
    con.close()
    return jsonify(out)


@app.get("/api/jobs")
def jobs():
    tab = request.args.get("tab", "openings")
    q = (request.args.get("q") or "").lower()
    where, args = [], []
    if tab == "applications":
        where.append("status IN ('applied','interview','offer','rejected')")
    else:
        where.append("active=1 AND status IN ('new','saved')")
    if request.args.get("fresher") == "1":
        where.append("fresher=1")
    if request.args.get("priority") == "1":
        where.append("priority=1")
    if q:
        where.append("(lower(title) LIKE ? OR lower(company) LIKE ? OR lower(location) LIKE ?)")
        args += [f"%{q}%"] * 3
    order = "COALESCE(applied_on, first_seen) DESC" if tab == "applications" \
        else "priority DESC, first_seen DESC, fresher DESC, score DESC"
    return jsonify(rows(f"SELECT * FROM jobs WHERE {' AND '.join(where)} ORDER BY {order} LIMIT 600", args))


@app.post("/api/job/<jid>")
def update_job(jid):
    d = request.get_json(force=True)
    if "status" in d:
        if d["status"] not in STATUSES:
            return jsonify(error="bad status"), 400
        applied_on = jw.dt.date.today().isoformat() if d["status"] == "applied" else None
        execute("""UPDATE jobs SET status=?, applied_on=COALESCE(?, applied_on),
                   alerted=CASE WHEN alerted=0 THEN 2 ELSE alerted END WHERE id=?""",
                (d["status"], applied_on, jid))
    if "notes" in d:
        execute("UPDATE jobs SET notes=? WHERE id=?", (d["notes"], jid))
    return jsonify(ok=True)


@app.post("/api/manual")
def manual():
    d = request.get_json(force=True)
    company, title = (d.get("company") or "").strip(), (d.get("title") or "").strip()
    if not company or not title:
        return jsonify(error="company and title required"), 400
    jid = jw.job_id("manual:" + company, title + jw.iso())
    today = jw.dt.date.today().isoformat()
    execute("""INSERT INTO jobs(id,company,title,location,url,source,first_seen,last_seen,status,
               applied_on,alerted,notes) VALUES(?,?,?,?,?,'manual',?,?,?,?,2,?)""",
            (jid, company, title, d.get("location", ""), d.get("url", ""), jw.iso(), jw.iso(),
             d.get("status", "applied"), today, d.get("notes", "")))
    return jsonify(ok=True)


@app.get("/api/notifications")
def notifications():
    return jsonify(rows("SELECT * FROM notifications WHERE read=0 ORDER BY id LIMIT 30"))


@app.post("/api/notifications/read")
def notifications_read():
    ids = request.get_json(force=True).get("ids", [])
    for i in ids:
        execute("UPDATE notifications SET read=1 WHERE id=?", (int(i),))
    return jsonify(ok=True)


@app.post("/api/run-now")
def run_now():
    def go():
        try:
            jw.run_once()
        except Exception as e:  # noqa: BLE001
            con = jw.db()
            jw.add_note(con, "alert", "Run failed", str(e))
            con.commit()
            con.close()
    threading.Thread(target=go, daemon=True).start()
    return jsonify(started=True)


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>JobWatch</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--ink:#1a1d23;--mute:#6b7280;--line:#e5e7eb;--acc:#2563eb;--ok:#0a7d4f;--warn:#b45309;--bad:#b91c1c;--star:#c47f00}
@media (prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#171a21;--ink:#e8eaed;--mute:#9aa0aa;--line:#262b35;--acc:#6ea0ff;--ok:#4cc38a;--warn:#e0a458;--bad:#f07178;--star:#f0b84a}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.45 system-ui,Segoe UI,Roboto,sans-serif}
header{display:flex;gap:12px;align-items:center;justify-content:space-between;padding:14px 20px;border-bottom:1px solid var(--line);background:var(--card);position:sticky;top:0;z-index:5;flex-wrap:wrap}
h1{font-size:18px;margin:0}.sub{color:var(--mute);font-size:12px}
button,select,input{font:inherit;color:var(--ink);background:var(--card);border:1px solid var(--line);border-radius:8px;padding:6px 10px}
button{cursor:pointer}button.primary{background:var(--acc);color:#fff;border-color:var(--acc)}
main{padding:16px 20px;max-width:1300px;margin:0 auto}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px;margin-bottom:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px}
.card b{display:block;font-size:22px}.card span{color:var(--mute);font-size:12px}
.tabs{display:flex;gap:6px;margin:14px 0 10px;flex-wrap:wrap;align-items:center}
.tab{padding:6px 12px;border-radius:999px;border:1px solid var(--line);background:var(--card);cursor:pointer}
.tab.on{background:var(--acc);color:#fff;border-color:var(--acc)}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden}
th,td{padding:8px 10px;text-align:left;border-bottom:1px solid var(--line);vertical-align:top}
th{font-size:12px;color:var(--mute);font-weight:600}tr:last-child td{border-bottom:0}
a{color:var(--acc);text-decoration:none}a:hover{text-decoration:underline}
.tag{font-size:11px;padding:1px 7px;border-radius:999px;background:rgba(10,125,79,.14);color:var(--ok);margin-left:6px;white-space:nowrap}
.star{color:var(--star)}
.warn{color:var(--warn)}.bad{color:var(--bad)}.ok{color:var(--ok)}
#toasts{position:fixed;right:16px;bottom:16px;display:flex;flex-direction:column;gap:8px;z-index:20;max-width:360px}
.toast{background:var(--card);border:1px solid var(--line);border-left:4px solid var(--acc);border-radius:8px;padding:10px 12px;box-shadow:0 6px 24px rgba(0,0,0,.18)}
.toast.alert{border-left-color:var(--bad)}.toast small{color:var(--mute);display:block}
dialog{border:1px solid var(--line);border-radius:12px;background:var(--card);color:var(--ink)}
dialog label{display:block;margin:8px 0 2px;font-size:12px;color:var(--mute)}dialog input,dialog select{width:100%}
.row{display:flex;gap:8px;margin-top:12px;justify-content:flex-end}
.empty{padding:30px;text-align:center;color:var(--mute)}
@media(max-width:700px){th:nth-child(3),td:nth-child(3){display:none}}
</style></head><body>
<header>
  <div><h1>JobWatch</h1><div class="sub" id="runinfo">loading…</div></div>
  <div style="display:flex;gap:8px;flex-wrap:wrap">
    <button id="btnNotif">Enable desktop alerts</button>
    <button id="btnAdd">+ Log an application</button>
    <button class="primary" id="btnRun">Check now</button>
  </div>
</header>
<main>
  <div class="cards" id="cards"></div>
  <div class="tabs">
    <span class="tab on" data-t="openings">Openings</span>
    <span class="tab" data-t="applications">My applications</span>
    <span class="tab" data-t="health">Source health</span>
    <input id="q" placeholder="Search company / role / location" style="margin-left:auto;min-width:220px">
    <label><input type="checkbox" id="fresher"> fresher/intern only</label>
    <label><input type="checkbox" id="priority"> priority companies</label>
  </div>
  <div id="view"></div>
</main>
<div id="toasts"></div>
<dialog id="dlg"><form method="dialog" id="addForm">
  <h3 style="margin:0 0 6px">Log an application</h3>
  <label>Company</label><input name="company" required>
  <label>Role</label><input name="title" required>
  <label>Link</label><input name="url">
  <label>Location</label><input name="location">
  <label>Status</label><select name="status"><option>applied</option><option>interview</option><option>offer</option><option>rejected</option></select>
  <label>Notes</label><input name="notes">
  <div class="row"><button value="cancel" formnovalidate>Cancel</button><button class="primary" value="ok">Save</button></div>
</form></dialog>
<script>
const $=s=>document.querySelector(s);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const ST=['new','saved','applied','interview','offer','rejected','ignored'];
let tab='openings';
const api=async(p,o)=>{const r=await fetch(p,o);return r.json()};
const post=(p,b)=>api(p,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)});
const ago=t=>{if(!t)return'never';const m=Math.round((Date.now()-new Date(t))/60000);return m<1?'just now':m<60?m+' min ago':m<1440?Math.round(m/60)+' h ago':Math.round(m/1440)+' d ago'};

function toast(n){
  const d=document.createElement('div');d.className='toast '+(n.kind==='alert'?'alert':'');
  d.innerHTML='<b>'+esc(n.title)+'</b>'+(n.body?'<small>'+esc(n.body)+'</small>':'')+(n.url?'<a target="_blank" rel="noopener" href="'+esc(n.url)+'">Open posting</a>':'');
  d.onclick=e=>{if(e.target.tagName!=='A')d.remove()};
  $('#toasts').appendChild(d);setTimeout(()=>d.remove(),20000);
  if('Notification' in window&&Notification.permission==='granted')new Notification(n.title,{body:n.body||''});
}
async function poll(){
  const n=await api('/api/notifications');
  n.slice(0,8).forEach(toast);
  if(n.length>8)toast({kind:'job',title:'+'+(n.length-8)+' more notifications',body:'See the Openings tab'});
  if(n.length){await post('/api/notifications/read',{ids:n.map(x=>x.id)});loadStats();if(tab!=='health')loadView();}
}
async function loadStats(){
  const s=await api('/api/stats');
  const c=[['New today',s.new_today],['Open roles',s.open_roles],['Fresher / intern',s.fresher_open],['Priority companies',s.priority_open],['Applied',s.applied],['Interviews',s.interviews],['Offers',s.offers]];
  $('#cards').innerHTML=c.map(([l,v])=>'<div class="card"><b>'+v+'</b><span>'+l+'</span></div>').join('');
  const r=s.last_run;let stale=false;
  if(r){stale=(Date.now()-new Date(r.started))>s.interval_hours*2*3600e3}
  $('#runinfo').innerHTML=r?('Last check '+ago(r.finished||r.started)+' · '+esc(r.summary||'running…')+' · every '+s.interval_hours+' h'+(stale?' · <span class="bad">scheduler looks stale</span>':'')):'No run yet';
  window._health=s.health;
}
function statusSel(j){return '<select data-id="'+j.id+'">'+ST.map(x=>'<option '+(x===j.status?'selected':'')+'>'+x+'</option>').join('')+'</select>'}
async function loadView(){
  if(tab==='health'){
    const h=window._health||[];
    $('#view').innerHTML=h.length?'<table><tr><th>Source</th><th>Last OK</th><th>Matches</th><th>Fail streak</th><th>Last error</th></tr>'+h.map(x=>'<tr><td>'+esc(x.source)+'</td><td>'+ago(x.last_ok)+'</td><td>'+x.last_count+'</td><td class="'+(x.fail_streak?'bad':'ok')+'">'+x.fail_streak+'</td><td>'+esc(x.last_error||'')+'</td></tr>').join('')+'</table>':'<div class="empty">No runs yet.</div>';
    return;
  }
  const p=new URLSearchParams({tab,q:$('#q').value,fresher:$('#fresher').checked?'1':'0',priority:$('#priority').checked?'1':'0'});
  const js=await api('/api/jobs?'+p);
  if(!js.length){$('#view').innerHTML='<div class="empty">Nothing here yet.</div>';return}
  const app=tab==='applications';
  $('#view').innerHTML='<table><tr><th>Company</th><th>Role</th><th>Location</th><th>'+(app?'Applied':'Found')+'</th><th>Status</th><th>Notes</th></tr>'+js.map(j=>
    '<tr><td>'+(j.priority?'<span class="star">★</span> ':'')+'<b>'+esc(j.company)+'</b></td><td>'+(j.url?'<a target="_blank" rel="noopener" href="'+esc(j.url)+'">'+esc(j.title)+'</a>':esc(j.title))+(j.fresher?'<span class="tag">fresher/intern</span>':'')+'</td><td>'+esc(j.location)+'</td><td>'+esc(((app?j.applied_on:j.first_seen)||'').slice(0,10))+'</td><td>'+statusSel(j)+'</td><td><input data-note="'+j.id+'" value="'+esc(j.notes)+'" placeholder="notes" style="width:100%"></td></tr>').join('')+'</table>';
}
document.addEventListener('change',async e=>{
  if(e.target.dataset.id){await post('/api/job/'+e.target.dataset.id,{status:e.target.value});loadStats();loadView()}
  else if(e.target.dataset.note){await post('/api/job/'+e.target.dataset.note,{notes:e.target.value})}
});
document.querySelectorAll('.tab').forEach(t=>t.onclick=()=>{document.querySelectorAll('.tab').forEach(x=>x.classList.remove('on'));t.classList.add('on');tab=t.dataset.t;loadView()});
$('#q').oninput=()=>{clearTimeout(window._qt);window._qt=setTimeout(loadView,250)};
$('#fresher').onchange=loadView;$('#priority').onchange=loadView;
$('#btnRun').onclick=async()=>{$('#btnRun').disabled=true;await api('/api/run-now',{method:'POST'});toast({kind:'job',title:'Check started',body:'New openings will pop up here'});setTimeout(()=>{$('#btnRun').disabled=false},15000)};
$('#btnNotif').onclick=()=>Notification.requestPermission().then(()=>toast({kind:'job',title:'Desktop alerts '+Notification.permission}));
$('#btnAdd').onclick=()=>$('#dlg').showModal();
$('#addForm').onsubmit=async e=>{if(e.submitter.value!=='ok')return;const d=Object.fromEntries(new FormData(e.target));await post('/api/manual',d);e.target.reset();loadStats();tab='applications';document.querySelectorAll('.tab').forEach(x=>x.classList.toggle('on',x.dataset.t==='applications'));loadView()};
(async()=>{await loadStats();await loadView();poll();setInterval(poll,15000);setInterval(async()=>{await loadStats();if(tab==='health')loadView()},60000)})();
</script></body></html>"""


if __name__ == "__main__":
    import logging
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    jw.db().close()
    jw.start_scheduler(jw.load_config(), background=True)
    print("JobWatch dashboard: http://127.0.0.1:5055  (scheduler running in background)")
    app.run(host="127.0.0.1", port=5055, debug=False, threaded=True)
