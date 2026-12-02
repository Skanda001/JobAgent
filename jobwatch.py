#!/usr/bin/env python3
"""JobWatch: polls company career pages, filters for SDE/SWE/AI/ML/software roles,
stores them in SQLite, and alerts you (email / Telegram / dashboard) on new openings.

Usage:
    python jobwatch.py --check      # test every source, print counts, change nothing
    python jobwatch.py --once       # one full run (use this from cron / Task Scheduler)
    python jobwatch.py --daemon     # run every `interval_hours` forever (no dashboard)
    python jobwatch.py --test-email # send a test notification
    python jobwatch.py --export DIR # write data.json + index.html (static dashboard)
    python jobwatch.py --debug-scrape "Company"  # inspect a browser-scraped source
    python jobwatch.py --alert "text"  # push a one-off alert (used by CI on failure)
For the dashboard + scheduler together run:  python dashboard.py
"""
import argparse
import datetime as dt
import hashlib
import html
import logging
import os
import re
import smtplib
import sqlite3
import ssl
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from email.message import EmailMessage
from pathlib import Path

import requests
import yaml

BASE = Path(__file__).parent
DB_PATH = Path(os.environ.get("JOBWATCH_DB", BASE / "jobwatch.db"))
CFG_PATH = BASE / "config.yaml"
LOCK_PATH = BASE / ".jobwatch.lock"
UA = "Mozilla/5.0 (compatible; JobWatch/1.0; personal job search)"
log = logging.getLogger("jobwatch")

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs(
  id TEXT PRIMARY KEY, company TEXT, title TEXT, location TEXT, url TEXT,
  source TEXT DEFAULT 'auto', posted TEXT, first_seen TEXT, last_seen TEXT,
  fresher INTEGER DEFAULT 0, score INTEGER DEFAULT 0, priority INTEGER DEFAULT 0,
  active INTEGER DEFAULT 1,
  alerted INTEGER DEFAULT 0,          -- 0 pending, 1 sent, 2 silent baseline
  status TEXT DEFAULT 'new',          -- new saved applied interview offer rejected ignored
  applied_on TEXT, notes TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, started TEXT, finished TEXT,
  new_count INTEGER DEFAULT 0, error_count INTEGER DEFAULT 0, summary TEXT
);
CREATE TABLE IF NOT EXISTS source_health(
  source TEXT PRIMARY KEY, last_ok TEXT, last_try TEXT, fail_streak INTEGER DEFAULT 0,
  last_error TEXT, last_count INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS notifications(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, kind TEXT, title TEXT, body TEXT,
  url TEXT, read INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, active);
"""


# ----------------------------------------------------------------- config / db
def load_env():
    p = BASE / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def load_config():
    load_env()
    with open(CFG_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


def db():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    cols = {r[1] for r in con.execute("PRAGMA table_info(jobs)")}
    if "priority" not in cols:
        con.execute("ALTER TABLE jobs ADD COLUMN priority INTEGER DEFAULT 0")
        con.commit()
    return con


def iso():
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


@contextmanager
def run_lock():
    """Prevents two runs overlapping (cron + daemon, or a slow run)."""
    if LOCK_PATH.exists() and time.time() - LOCK_PATH.stat().st_mtime < 1800:
        raise RuntimeError("another run is already in progress")
    LOCK_PATH.write_text(str(os.getpid()))
    try:
        yield
    finally:
        LOCK_PATH.unlink(missing_ok=True)


# ----------------------------------------------------------------- http
def http(method, url, **kw):
    headers = {"User-Agent": UA, "Accept": "application/json", "Accept-Encoding": "gzip, deflate"}
    headers.update(kw.pop("headers", {}))
    last = None
    attempts = 4
    for attempt in range(attempts):
        wait = 2 * (attempt + 1)
        try:
            r = requests.request(method, url, headers=headers, timeout=25, **kw)
            if r.status_code == 429:
                ra = r.headers.get("Retry-After", "")
                wait = min(20, int(ra)) if ra.isdigit() else min(20, 4 * (attempt + 1))
                raise requests.HTTPError(f"HTTP {r.status_code}")
            if r.status_code in (500, 502, 503, 504):
                raise requests.HTTPError(f"HTTP {r.status_code}")
            r.raise_for_status()
            return r
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt < attempts - 1:
                time.sleep(wait)
    raise last


# ----------------------------------------------------------------- fetchers
# Each returns a list of dicts: ext (stable id), title, location, url, posted
def f_greenhouse(c):
    d = http("GET", f"https://boards-api.greenhouse.io/v1/boards/{c['token']}/jobs").json()
    return [dict(ext=str(j["id"]), title=j["title"],
                 location=(j.get("location") or {}).get("name", ""),
                 url=j["absolute_url"], posted=j.get("updated_at", ""))
            for j in d.get("jobs", [])]


def f_lever(c):
    d = http("GET", f"https://api.lever.co/v0/postings/{c['token']}", params={"mode": "json"}).json()
    return [dict(ext=j["id"], title=j["text"],
                 location=(j.get("categories") or {}).get("location", "") or "",
                 url=j["hostedUrl"], posted=str(j.get("createdAt", "")))
            for j in d]


def f_ashby(c):
    d = http("GET", f"https://api.ashbyhq.com/posting-api/job-board/{c['token']}").json()
    return [dict(ext=j["id"], title=j["title"], location=j.get("location", "") or "",
                 url=j.get("jobUrl", ""), posted=j.get("publishedAt", ""))
            for j in d.get("jobs", [])]


def f_smartrecruiters(c):
    out, off = [], 0
    while off < 500:
        d = http("GET", f"https://api.smartrecruiters.com/v1/companies/{c['token']}/postings",
                 params={"limit": 100, "offset": off}).json()
        items = d.get("content", [])
        for j in items:
            loc = j.get("location") or {}
            out.append(dict(ext=j["id"], title=j["name"],
                            location=", ".join(x for x in [loc.get("city"), loc.get("country")] if x),
                            url=f"https://jobs.smartrecruiters.com/{c['token']}/{j['id']}",
                            posted=j.get("releasedDate", "")))
        if len(items) < 100:
            break
        off += 100
    return out


def f_workday(c):
    host = f"https://{c['tenant']}.{c['wd']}.myworkdayjobs.com"
    site_url = f"{host}/en-US/{c['site']}"
    api = f"{host}/wday/cxs/{c['tenant']}/{c['site']}/jobs"
    s = requests.Session()
    s.headers.update({
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
        "Accept-Encoding": "gzip, deflate",
    })
    try:
        s.get(site_url, timeout=15)
    except Exception:  # noqa: BLE001
        pass
    req_headers = {"Accept": "application/json", "Content-Type": "application/json",
                   "Origin": host, "Referer": site_url}
    out = {}
    for q in c.get("search", ["software engineer", "intern", "graduate"]):
        for page in range(c.get("pages", 3)):
            body = {"appliedFacets": {}, "limit": 20, "offset": page * 20, "searchText": q}
            r = s.post(api, json=body, headers=req_headers, timeout=20)
            if r.status_code == 429:
                raise requests.HTTPError("HTTP 429")
            r.raise_for_status()
            posts = r.json().get("jobPostings", [])
            for p in posts:
                path = p.get("externalPath", "")
                out[path] = dict(ext=path, title=p.get("title", ""),
                                 location=p.get("locationsText", ""),
                                 url=f"{host}/{c['site']}{path}", posted=p.get("postedOn", ""))
            time.sleep(0.25)
            if len(posts) < 20:
                break
    return list(out.values())


def f_amazon(c):
    out = {}
    for q in c.get("queries", ["software development engineer", "machine learning", "intern"]):
        off = 0
        while off < c.get("max", 300):
            d = http("GET", "https://www.amazon.jobs/en/search.json",
                     params={"base_query": q, "loc_query": c.get("loc", "India"),
                             "country": c.get("country", "IND"), "result_limit": 100,
                             "offset": off, "sort": "recent"}).json()
            jobs = d.get("jobs", [])
            for j in jobs:
                ext = str(j.get("id_icims") or j["job_path"])
                out[ext] = dict(ext=ext, title=j["title"],
                                location=j.get("normalized_location") or j.get("location", ""),
                                url="https://www.amazon.jobs" + j["job_path"],
                                posted=j.get("posted_date", ""))
            if len(jobs) < 100:
                break
            off += 100
    return list(out.values())


FETCHERS = {"greenhouse": f_greenhouse, "lever": f_lever, "ashby": f_ashby,
            "smartrecruiters": f_smartrecruiters, "workday": f_workday, "amazon": f_amazon}


# ----------------------------------------------------------------- filtering
def rx(terms):
    if not terms:
        return None
    parts = [r"(?<![a-z0-9])" + re.escape(t.lower()) + r"(?![a-z0-9])" for t in terms]
    return re.compile("|".join(parts))


class Matcher:
    def __init__(self, cfg):
        self.inc = rx(cfg.get("keywords_include"))
        self.exc = rx(cfg.get("keywords_exclude"))
        self.fresher = rx(cfg.get("fresher_signals"))
        self.intern = rx(["intern", "internship", "trainee"])
        self.locs = [l.lower() for l in cfg.get("locations", [])]

    def classify(self, j):
        """returns (matches, is_fresher, score)"""
        t = j["title"].lower()
        if not self.inc or not self.inc.search(t):
            return False, False, 0
        if self.exc and self.exc.search(t):
            return False, False, 0
        loc = (j.get("location") or "").lower()
        if self.locs and loc and not any(l in loc for l in self.locs):
            return False, False, 0
        fresher = bool(self.fresher and self.fresher.search(t))
        score = (10 if fresher else 0) + (5 if self.intern.search(t) else 0)
        return True, fresher, score


def job_id(company, ext):
    return hashlib.sha1(f"{company}|{ext}".encode()).hexdigest()[:16]


# ----------------------------------------------------------------- notifications
def send_email(cfg, subject, text, html_body):
    e = cfg.get("email", {})
    if not e.get("enabled"):
        return None
    user, pw = os.environ.get("JOBWATCH_EMAIL_USER"), os.environ.get("JOBWATCH_EMAIL_PASS")
    to = os.environ.get("JOBWATCH_EMAIL_TO") or e.get("to")
    if not (user and pw and to):
        log.warning("email enabled but credentials/recipient missing")
        return False
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, user, to
    msg.set_content(text)
    msg.add_alternative(html_body, subtype="html")
    try:
        with smtplib.SMTP_SSL(e.get("smtp_host", "smtp.gmail.com"), e.get("smtp_port", 465),
                              context=ssl.create_default_context(), timeout=30) as s:
            s.login(user, pw)
            s.send_message(msg)
        return True
    except Exception as ex:  # noqa: BLE001
        log.error("email failed: %s", ex)
        return False


def send_telegram(cfg, text):
    if not cfg.get("telegram", {}).get("enabled"):
        return None
    tok, chat = os.environ.get("JOBWATCH_TELEGRAM_TOKEN"), os.environ.get("JOBWATCH_TELEGRAM_CHAT")
    if not (tok and chat):
        log.warning("telegram enabled but token/chat missing")
        return False
    try:
        for i in range(0, len(text), 3800):
            requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                          json={"chat_id": chat, "text": text[i:i + 3800], "parse_mode": "HTML",
                                "disable_web_page_preview": True}, timeout=20).raise_for_status()
        return True
    except Exception as ex:  # noqa: BLE001
        log.error("telegram failed: %s", ex)
        return False


def _tags(r):
    t = []
    if r["priority"]:
        t.append("PRIORITY")
    if r["fresher"]:
        t.append("FRESHER/INTERN")
    return t


def push(cfg, subject, jobs_rows=None, plain=None):
    """Send via every enabled channel. Returns True if at least one external channel
    succeeded, or if none is enabled (dashboard-only mode)."""
    if jobs_rows:
        lines, rows, tg = [], [], []
        for r in jobs_rows:
            tags = _tags(r)
            tag_txt = "[" + " | ".join(tags) + "] " if tags else ""
            where = r["location"] or "n/a"
            lines.append(tag_txt + r["company"] + " - " + r["title"] + " (" + where + ")\n" + r["url"])
            badge = ""
            if tags:
                badge = " <span style='color:#0a7'>" + html.escape(" | ".join(tags)) + "</span>"
            rows.append("<tr><td><b>" + html.escape(r["company"]) + "</b></td><td><a href='"
                        + html.escape(r["url"]) + "'>" + html.escape(r["title"]) + "</a>" + badge
                        + "</td><td>" + html.escape(where) + "</td></tr>")
            mark = ("\u2b50 " if r["priority"] else "") + ("\U0001f393 " if r["fresher"] else "")
            tg.append(mark + "<b>" + html.escape(r["company"]) + "</b>: <a href='" + html.escape(r["url"])
                      + "'>" + html.escape(r["title"]) + "</a> (" + html.escape(where) + ")")
        text = subject + "\n\n" + "\n\n".join(lines)
        body = "<h3>" + html.escape(subject) + "</h3><table cellpadding='6'>" + "".join(rows) + "</table>"
        tgtext = "<b>" + html.escape(subject) + "</b>\n\n" + "\n\n".join(tg)
    else:
        text, body, tgtext = plain, "<p>" + html.escape(plain).replace("\n", "<br>") + "</p>", html.escape(plain)
    results = [send_email(cfg, subject, text, body), send_telegram(cfg, tgtext)]
    used = [r for r in results if r is not None]
    return True if not used else any(used)


def add_note(con, kind, title, body="", url=""):
    con.execute("INSERT INTO notifications(ts,kind,title,body,url) VALUES(?,?,?,?,?)",
                (iso(), kind, title, body, url))


# ----------------------------------------------------------------- the run
def fetch_source(c):
    t0 = time.time()
    try:
        raw = FETCHERS[c["ats"]](c)
        if not raw:
            raise RuntimeError("source returned 0 jobs (endpoint changed or blocked?)")
        return c, raw, None, time.time() - t0
    except Exception as e:  # noqa: BLE001
        return c, None, f"{type(e).__name__}: {e}", time.time() - t0


def _fetch_browser(chunk):
    try:
        import scraper
        return scraper.fetch_many(chunk)
    except Exception as e:  # noqa: BLE001
        return [(c, None, "scraper unavailable: " + type(e).__name__ + ": " + str(e)[:150], 0.0) for c in chunk]


def _fetch_workday_seq(items):
    out = []
    for i, c in enumerate(items):
        if i:
            time.sleep(0.5)
        out.append(fetch_source(c))
    return out


def _workday_browser_cfg(c):
    host = f"https://{c['tenant']}.{c['wd']}.myworkdayjobs.com"
    return {
        **c,
        "ats": "browser",
        "urls": [f"{host}/{c['site']}?q=software", f"{host}/{c['site']}?q=India"],
        "wait_selector": "[data-automation-id='jobTitle']",
    }


def fetch_all(sources, threads=6, fetchers=None, browser_workers=3):
    """Fetch every source. API sources run in a thread pool; Workday tenants try the fast
    session API first and fall back to Playwright browser workers if Cloudflare returns 429."""
    if fetchers is not None:  # used by tests
        with ThreadPoolExecutor(max_workers=threads) as ex:
            return list(ex.map(fetchers, sources))
    fast_api = [c for c in sources if c["ats"] not in ("browser", "workday")]
    wd = [c for c in sources if c["ats"] == "workday"]
    br = [c for c in sources if c["ats"] == "browser"]
    results = []
    with ThreadPoolExecutor(max_workers=threads + 1) as ex:
        wd_fut = ex.submit(_fetch_workday_seq, wd) if wd else None
        results += list(ex.map(fetch_source, fast_api))
        if wd_fut:
            for c, raw, err, secs in wd_fut.result():
                if err and "429" in err:
                    br.append(_workday_browser_cfg(c))
                else:
                    results.append((c, raw, err, secs))
    chunks = [br[i::browser_workers] for i in range(browser_workers)] if br else []
    chunks = [ch for ch in chunks if ch]
    if chunks:
        with ThreadPoolExecutor(max_workers=len(chunks)) as ex:
            for res in ex.map(_fetch_browser, chunks):
                results += res
    return results


def run_once(cfg=None, fetchers=None):
    cfg = cfg or load_config()
    with run_lock():
        con = db()
        started = iso()
        seen_token = dt.datetime.now().isoformat(timespec="microseconds")  # for last_seen comparisons
        run_id = con.execute("INSERT INTO runs(started) VALUES(?)", (started,)).lastrowid
        con.commit()
        m = Matcher(cfg)
        sources = [c for c in cfg["companies"] if c.get("enabled", True)]
        errors, inserted, newly_failing = {}, 0, []

        results = fetch_all(sources, cfg.get("threads", 6), fetchers, cfg.get("browser_workers", 3))

        for c, raw, err, secs in results:
            name = c["name"]
            h = con.execute("SELECT * FROM source_health WHERE source=?", (name,)).fetchone()
            streak = (h["fail_streak"] if h else 0)
            if err:
                streak += 1
                errors[name] = err
                con.execute("""INSERT INTO source_health(source,last_try,fail_streak,last_error)
                               VALUES(?,?,?,?) ON CONFLICT(source) DO UPDATE SET
                               last_try=excluded.last_try, fail_streak=excluded.fail_streak,
                               last_error=excluded.last_error""", (name, iso(), streak, err))
                if streak == 3:  # alert once when a source has failed 3 runs in a row
                    add_note(con, "alert", f"Source failing: {name}", err)
                    newly_failing.append((name, err))
                con.commit()
                continue

            first_time = con.execute("SELECT COUNT(*) FROM jobs WHERE company=? AND source='auto'",
                                     (name,)).fetchone()[0] == 0
            matched = 0
            for j in raw:
                ok, fresher, score = m.classify(j)
                if not ok:
                    continue
                matched += 1
                prio = int(bool(c.get("priority")))
                jid = job_id(name, j["ext"])
                cur = con.execute("UPDATE jobs SET last_seen=?, active=1, priority=? WHERE id=?",
                                  (seen_token, prio, jid))
                if cur.rowcount:
                    continue
                # baseline: on a source's very first run, only alert for fresher-tagged roles
                alerted = 2 if (first_time and not fresher) else 0
                con.execute("""INSERT INTO jobs(id,company,title,location,url,posted,first_seen,
                               last_seen,fresher,score,alerted,priority) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (jid, name, j["title"], j.get("location", ""), j["url"],
                             j.get("posted", ""), started, seen_token, int(fresher), score, alerted, prio))
                inserted += 1
            # roles that disappeared from a *successful* fetch are closed
            con.execute("""UPDATE jobs SET active=0 WHERE company=? AND source='auto'
                           AND active=1 AND last_seen < ?""", (name, seen_token))
            con.execute("""INSERT INTO source_health(source,last_ok,last_try,fail_streak,last_error,last_count)
                           VALUES(?,?,?,0,NULL,?) ON CONFLICT(source) DO UPDATE SET
                           last_ok=excluded.last_ok,last_try=excluded.last_try,fail_streak=0,
                           last_error=NULL,last_count=excluded.last_count""",
                        (name, iso(), iso(), matched))
            con.commit()

        if newly_failing:
            listing = "\n".join("- " + n + ": " + e[:140] for n, e in newly_failing)
            push(cfg, "JobWatch: " + str(len(newly_failing)) + " source(s) failing",
                 plain="These sources failed 3 runs in a row:\n" + listing
                 + "\nFix or disable them in config.yaml (try --check or --debug-scrape).")
        # ---- alert for everything pending (also retries earlier failed sends)
        pending = con.execute("""SELECT * FROM jobs WHERE alerted=0 AND active=1
                                 ORDER BY priority DESC, fresher DESC, score DESC, first_seen DESC""").fetchall()
        if pending:
            cap = cfg.get("max_per_alert", 60)
            batch = pending[:cap]
            nf = sum(1 for r in batch if r["fresher"])
            npri = sum(1 for r in batch if r["priority"])
            subject = f"JobWatch: {len(batch)} new opening(s)"
            if npri:
                subject += f", {npri} priority"
            if nf:
                subject += f", {nf} fresher/intern"
            if len(pending) > cap:
                subject += f" (+{len(pending) - cap} more queued)"
            if push(cfg, subject, jobs_rows=batch):
                con.executemany("UPDATE jobs SET alerted=1 WHERE id=?", [(r["id"],) for r in batch])
                for r in batch[:20]:
                    add_note(con, "job", f"{'⭐ ' if r['priority'] else ''}{'🎓 ' if r['fresher'] else ''}{r['company']}: {r['title']}",
                             r["location"] or "", r["url"])
                if len(batch) > 20:
                    add_note(con, "job", f"+{len(batch) - 20} more new openings", "See the dashboard")
        summary = f"{inserted} new, {len(errors)} source error(s), {len(sources)} sources"
        con.execute("UPDATE runs SET finished=?, new_count=?, error_count=?, summary=? WHERE id=?",
                    (iso(), inserted, len(errors), summary, run_id))
        con.commit()
        con.close()
        log.info("run finished: %s", summary)
        return dict(new=inserted, errors=errors)


# ----------------------------------------------------------------- scheduler
def start_scheduler(cfg=None, background=True):
    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.schedulers.blocking import BlockingScheduler
    cfg = cfg or load_config()
    sched = (BackgroundScheduler if background else BlockingScheduler)()

    def job():
        try:
            run_once()
        except Exception as e:  # noqa: BLE001
            log.error("scheduled run failed: %s", e)

    sched.add_job(job, "interval", hours=cfg.get("interval_hours", 3), next_run_time=dt.datetime.now(),
                  max_instances=1, coalesce=True, misfire_grace_time=3600, id="jobwatch")
    sched.start()
    return sched


# ----------------------------------------------------------------- CLI
def export_static(out_dir, cfg=None):
    """Write data.json + index.html for the static (GitHub Pages) dashboard."""
    import json
    import shutil
    cfg = cfg or load_config()
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    con = db()
    jobs = [dict(r) for r in con.execute(
        """SELECT id,company,title,location,url,first_seen,fresher,priority,score FROM jobs
           WHERE source='auto' AND active=1 ORDER BY priority DESC, first_seen DESC LIMIT 4000""")]
    health = [dict(r) for r in con.execute("SELECT * FROM source_health ORDER BY fail_streak DESC, source")]
    last = con.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    con.close()
    data = dict(generated=iso(), interval_hours=cfg.get("interval_hours", 3),
                last_run=dict(last) if last else None, health=health, jobs=jobs)
    (out / "data.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tpl = BASE / "static" / "index.html"
    if tpl.exists():
        shutil.copyfile(tpl, out / "index.html")
    (out / ".nojekyll").write_text("")
    log.info("exported %d jobs to %s", len(jobs), out)


def check_sources():
    cfg = load_config()
    m = Matcher(cfg)
    sources = [c for c in cfg["companies"] if c.get("enabled", True)]
    results = fetch_all(sources, cfg.get("threads", 6), None, cfg.get("browser_workers", 3))
    lines = ["| Source | Priority | Result |", "|---|---|---|"]
    for c, raw, err, secs in sorted(results, key=lambda r: r[0]["name"]):
        pri = "yes" if c.get("priority") else ""
        if err:
            print("FAIL  %-24s %s" % (c["name"], err[:100]))
            lines.append("| %s | %s | FAIL: %s |" % (c["name"], pri, err[:100].replace("|", "/")))
        else:
            hits = sum(1 for j in raw if m.classify(j)[0])
            print("ok    %-24s %5d fetched, %4d match your filters (%.1fs)" % (c["name"], len(raw), hits, secs))
            lines.append("| %s | %s | ok: %d fetched, %d match |" % (c["name"], pri, len(raw), hits))
    summ = os.environ.get("GITHUB_STEP_SUMMARY")
    if summ:
        with open(summ, "a", encoding="utf-8") as f:
            f.write("## JobWatch source check\n\n" + "\n".join(lines) + "\n")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--daemon", action="store_true")
    ap.add_argument("--test-email", action="store_true")
    ap.add_argument("--alert", metavar="TEXT")
    ap.add_argument("--debug-scrape", metavar="COMPANY")
    ap.add_argument("--export", metavar="DIR")
    a = ap.parse_args()
    if not any([a.check, a.once, a.daemon, a.test_email, a.alert, a.debug_scrape, a.export]):
        ap.error("choose an action, e.g. --check or --once")
    if a.check:
        check_sources()
    if a.test_email:
        ok = push(load_config(), "JobWatch test", plain="If you can read this, notifications work.")
        print("sent" if ok else "FAILED - check .env / secrets and config.yaml")
    if a.alert:
        push(load_config(), "JobWatch alert", plain=a.alert)
    if a.debug_scrape:
        cfg = load_config()
        c = next((x for x in cfg["companies"] if x["name"].lower() == a.debug_scrape.lower()), None)
        if not c:
            sys.exit("unknown company: " + a.debug_scrape)
        import scraper
        scraper.debug(c)
    if a.once:
        run_once()
    if a.export:
        export_static(a.export)
    if a.daemon:
        return start_scheduler(load_config(), background=False)


if __name__ == "__main__":
    sys.exit(main() or 0)
