"""Offline tests with fake sources (no network). Run: python test_offline.py"""
import os
import tempfile

tmp = tempfile.mkdtemp()
os.environ["JOBWATCH_DB"] = os.path.join(tmp, "test.db")

import jobwatch as jw  # noqa: E402

CFG = {
    "interval_hours": 3, "threads": 2, "max_per_alert": 60,
    "email": {"enabled": False}, "telegram": {"enabled": False},
    "keywords_include": ["software engineer", "sde", "intern", "ml engineer"],
    "keywords_exclude": ["senior", "sde ii", "manager"],
    "fresher_signals": ["intern", "graduate", "sde 1"],
    "locations": ["india", "bengaluru", "remote"],
    "companies": [{"name": "Acme", "ats": "x"}, {"name": "Broken", "ats": "x"}],
}


def J(ext, title, loc="Bengaluru, India"):
    return dict(ext=ext, title=title, location=loc, url=f"https://x/{ext}", posted="")


STATE = {"acme": [], "broken_err": "HTTPError: HTTP 404"}


def fake(c):
    if c["name"] == "Broken":
        return c, None, STATE["broken_err"], 0.0
    return c, STATE["acme"], None, 0.0


def q(sql, a=()):
    con = jw.db()
    r = con.execute(sql, a).fetchall()
    con.close()
    return r


# --- run 1: baseline. Only the fresher role alerts; other matches are stored silently.
STATE["acme"] = [
    J(1, "Software Engineer Intern"), J(2, "Software Engineer"),
    J(3, "Senior Software Engineer"), J(4, "Marketing Manager"),
    J(5, "SDE II"), J(6, "Software Engineer", "London, UK"),
]
r = jw.run_once(CFG, fetchers=fake)
rows = {x["title"]: x for x in q("SELECT * FROM jobs")}
assert r["new"] == 2, r
assert rows["Software Engineer Intern"]["alerted"] == 1 and rows["Software Engineer Intern"]["fresher"] == 1
assert rows["Software Engineer"]["alerted"] == 2          # baseline, silent
assert len(q("SELECT * FROM jobs")) == 2                  # senior/manager/SDE II/London filtered
print("run1 ok: baseline + filters")

# --- run 2: a new role appears; old ones are not re-alerted
STATE["acme"].append(J(7, "ML Engineer"))
r = jw.run_once(CFG, fetchers=fake)
assert r["new"] == 1
assert len(q("SELECT * FROM jobs")) == 3
assert len(q("SELECT * FROM notifications WHERE kind='job'")) == 2   # intern (run1) + ML (run2)
print("run2 ok: dedupe + new alert")

# --- failed send is retried next run
orig = jw.push
jw.push = lambda *a, **k: False
STATE["acme"].append(J(8, "SDE 1"))
jw.run_once(CFG, fetchers=fake)
assert q("SELECT alerted FROM jobs WHERE title='SDE 1'")[0][0] == 0
jw.push = orig
jw.run_once(CFG, fetchers=fake)
assert q("SELECT alerted FROM jobs WHERE title='SDE 1'")[0][0] == 1
print("run3/4 ok: failed send retried")

# --- role disappears -> closed; applied status survives
con = jw.db()
con.execute("UPDATE jobs SET status='applied', applied_on='2026-12-02' WHERE title='Software Engineer Intern'")
con.commit(); con.close()
STATE["acme"] = [x for x in STATE["acme"] if x["ext"] != 1]
jw.run_once(CFG, fetchers=fake)
row = q("SELECT active,status FROM jobs WHERE title='Software Engineer Intern'")[0]
assert row["active"] == 0 and row["status"] == "applied"
print("run5 ok: closed role keeps application status")

# --- failing source: alert exactly once at 3 consecutive failures; recovers cleanly
h = q("SELECT fail_streak FROM source_health WHERE source='Broken'")[0][0]
assert h == 5, h   # failed in all 5 runs
assert len(q("SELECT * FROM notifications WHERE kind='alert'")) == 1
STATE["broken_err"] = None
print("health ok: one alert at streak 3")

# --- empty source response is treated as a failure, not "all jobs closed"
jw.FETCHERS["greenhouse"] = lambda c: []
_, raw, err, _ = jw.fetch_source({"name": "E", "ats": "greenhouse", "token": "e"})
assert raw is None and "0 jobs" in err
print("empty-response guard ok")

# --- matcher word boundaries: 'internal' must not count as 'intern'
m = jw.Matcher(CFG)
assert not m.classify(J(9, "Internal Tools Software Manager"))[0]
assert m.classify(J(10, "SDE Intern"))[1] is True
print("matcher ok")

# --- priority companies sort first, are tagged, and the real push() formats rows without error
CFG2 = dict(CFG, companies=[{"name": "Other", "ats": "x"}, {"name": "Big", "ats": "x", "priority": True}])
STATE["acme"] = [J(20, "Software Engineer Intern")]
calls = []
orig_push = jw.push


def spy(cfg_, subject, jobs_rows=None, plain=None):
    if jobs_rows:
        calls.append((subject, [dict(r) for r in jobs_rows]))
    return True


jw.push = spy
jw.run_once(CFG2, fetchers=fake)
jw.push = orig_push
subj, rows_ = calls[-1]
assert [r["company"] for r in rows_] == ["Big", "Other"], rows_
assert rows_[0]["priority"] == 1 and rows_[1]["priority"] == 0 and "priority" in subj, subj
assert jw.push(CFG, "fmt test", jobs_rows=rows_) is True      # real formatter, no channels enabled
print("priority ok: ordered first, tagged in subject")

# --- aggregated failing-source alert: one message for several broken sources
pushes = []
jw.push = lambda cfg_, subject, jobs_rows=None, plain=None: pushes.append((subject, plain)) or True
CFG3 = dict(CFG, companies=[{"name": "B1", "ats": "x"}, {"name": "B2", "ats": "x"}])
STATE["broken_err"] = "HTTPError: 500"
fail_all = lambda c: (c, None, "HTTPError: 500", 0.0)  # noqa: E731
for _ in range(3):
    jw.run_once(CFG3, fetchers=fail_all)
jw.push = orig_push
failing = [x for x in pushes if "failing" in x[0]]
assert len(failing) == 1 and "B1" in failing[0][1] and "B2" in failing[0][1], pushes
print("aggregated failure alert ok")

# --- scraper parsing
import scraper  # noqa: E402

sample = {"data": {"jobs": [
    {"id": 101, "title": "Software Engineer Intern", "location": "Bengaluru", "applyUrl": "/job/101?utm_source=x"},
    {"id": 102, "title": "ML Engineer", "locations": [{"name": "Hyderabad, India"}], "url": "https://x.com/job/102"},
], "facets": [{"name": "Engineering", "id": 5}, {"name": "Sales", "id": 6}]}}
jobs = scraper._extract_jobs(sample, "https://x.com/search")
assert [j["ext"] for j in jobs] == ["https://x.com/job/101", "https://x.com/job/102"], jobs
assert jobs[1]["location"] == "Hyderabad, India" and jobs[0]["title"] == "Software Engineer Intern"
assert scraper._extract_jobs({"facets": sample["data"]["facets"]}, "https://x.com") == []   # facets are not jobs
R = scraper.DEFAULT_LINK_RE
assert R.search("https://c.com/jobs/results/123-software-engineer") and R.search("https://c.com/x?jobid=5")
assert not R.search("https://c.com/about-us")
assert scraper.canon_url("https://X.com/job/1/?utm_source=a&id=2#frag") == "https://x.com/job/1?id=2"


class FResp:
    def __init__(s, url, data):
        s.url, s._d, s.headers = url, data, {"content-type": "application/json"}
        s.request = type("R", (), {"resource_type": "xhr"})()

    def json(s):
        return s._d


class FPage:
    def __init__(s, resps, dom, title="Careers"):
        s.resps, s.dom, s._title, s.h = resps, dom, title, None
        s.mouse = type("M", (), {"wheel": lambda self, x, y: None})()

    def set_default_timeout(s, t): pass
    def on(s, ev, fn): s.h = fn
    def goto(s, u, wait_until=None): [s.h(r) for r in s.resps]
    def title(s): return s._title
    def wait_for_load_state(s, *a, **k): pass
    def wait_for_selector(s, *a, **k): pass
    def wait_for_timeout(s, ms): pass
    def evaluate(s, js): return s.dom
    def click(s, *a, **k): raise RuntimeError("no button")
    def screenshot(s, **k): pass
    def close(s): pass


class FCtx:
    def __init__(s, page): s.p = page
    def new_page(s): return s.p


C = {"name": "T", "ats": "browser", "urls": ["https://x.com/search"]}
dom = [{"href": "https://x.com/jobs/55-sde-intern", "text": "SDE Intern"},
       {"href": "https://x.com/jobs", "text": "Jobs"}, {"href": "https://x.com/about", "text": "About us page"}]
got = scraper._scrape(FCtx(FPage([FResp("https://x.com/api", sample)], dom)), C)
assert len(got) == 2 and got[0]["ext"].startswith("https://x.com/job/")          # JSON preferred
got = scraper._scrape(FCtx(FPage([], dom)), C)
assert [g["title"] for g in got] == ["SDE Intern"], got                           # DOM fallback
try:
    scraper._scrape(FCtx(FPage([], dom, title="Access Denied")), C)
    raise SystemExit("should have raised")
except RuntimeError as e:
    assert "blocked" in str(e)
print("scraper logic ok (JSON, DOM fallback, block detection)")

# --- static export
import json  # noqa: E402

out = os.path.join(tmp, "site")
jw.export_static(out, CFG)
d = json.load(open(os.path.join(out, "data.json"), encoding="utf-8"))
assert d["jobs"] and "health" in d and d["last_run"] and d["jobs"][0]["priority"] == 1
assert os.path.exists(os.path.join(out, "index.html"))
print("static export ok:", len(d["jobs"]), "jobs")

# --- HATEOAS link filtering, video URL filtering, and nested descriptor unwrapping (Beesite)
oracle_hateoas = {
    "links": [
        {"rel": "self", "href": "https://x.com/hcmRestApi/recruitingCEUserSettings/1", "name": "recruitingCEUserSettings"},
        {"rel": "child", "href": "https://x.com/hcmRestApi/recruitingCEUserTrackings/1", "name": "recruitingCEUserTrackings"},
    ],
    "videos": [
        {"title": "Culture video one", "url": "https://www.youtube-nocookie.com/embed/abc"},
        {"title": "Culture video two", "url": "https://www.youtube.com/watch?v=def"},
    ],
}
assert scraper._extract_jobs(oracle_hateoas, "https://x.com") == []

beesite = {"SearchResult": {"SearchResultItems": [
    {"MatchedObjectId": "10", "MatchedObjectDescriptor": {"PositionID": "10", "PositionTitle": "Software Engineer", "PositionURI": "/job/10", "PositionLocation": [{"CityName": "Pune"}]}},
    {"MatchedObjectId": "11", "MatchedObjectDescriptor": {"PositionID": "11", "PositionTitle": "Graduate Analyst", "PositionURI": "/job/11", "PositionLocation": [{"CityName": "Bengaluru"}]}},
]}}
bj = scraper._extract_jobs(beesite, "https://careers.db.com")
assert len(bj) == 2 and bj[0]["title"] == "Software Engineer" and bj[0]["url"] == "https://careers.db.com/job/10", bj
assert scraper.DEFAULT_LINK_RE.search("https://www.metacareers.com/profile/job_details/12345")

# --- http() uses gzip/deflate Accept-Encoding (avoids zstd ContentDecodingError)
seen_headers = {}
orig_req = jw.requests.request


def fake_req(method, url, headers=None, **kw):
    seen_headers.update(headers or {})
    return type("R", (), {"status_code": 200, "raise_for_status": lambda s: None})()


jw.requests.request = fake_req
try:
    jw.http("GET", "https://example.com")
finally:
    jw.requests.request = orig_req
assert seen_headers.get("Accept-Encoding") == "gzip, deflate", seen_headers

# --- dashboard API priority stats/sorting/filtering
import dashboard  # noqa: E402

client = dashboard.app.test_client()
st_data = client.get("/api/stats").get_json()
assert "priority_open" in st_data and st_data["priority_open"] >= 1, st_data
pri_jobs = client.get("/api/jobs?priority=1").get_json()
assert pri_jobs and all(j["priority"] == 1 for j in pri_jobs), pri_jobs

# --- hash-SPA url_template preserves fragment key
spa_items = [
    {"jobId": "101", "jobTitle": "Software Engineer 1"},
    {"jobId": "102", "jobTitle": "Software Engineer 2"},
]
spa_got = scraper._extract_jobs(spa_items, "https://example.com/list#geo=India",
                                tpl="https://example.com/list#detail/job/{id}")
assert len({j["ext"] for j in spa_got}) == 2 and all("#detail/job/" in j["ext"] for j in spa_got), spa_got

# --- Workday 429 routes to browser fallback
orig_wd_seq = jw._fetch_workday_seq
orig_fb = jw._fetch_browser
jw._fetch_workday_seq = lambda items: [(items[0], None, "HTTPError: HTTP 429", 0.1)]
seen_br = []
jw._fetch_browser = lambda ch: seen_br.extend(ch) or [(ch[0], [J(99, "Software Engineer")], None, 0.2)]
try:
    fb_res = jw.fetch_all([{"name": "WDCo", "ats": "workday", "tenant": "t", "wd": "wd5", "site": "Ext"}])
finally:
    jw._fetch_workday_seq = orig_wd_seq
    jw._fetch_browser = orig_fb
assert len(seen_br) == 1 and seen_br[0]["ats"] == "browser" and "t.wd5.myworkdayjobs.com/Ext" in seen_br[0]["urls"][0]
assert len(fb_res) == 1 and fb_res[0][1][0]["title"] == "Software Engineer"
print("extra scraper/http/dashboard/workday tests ok")

print("ALL TESTS PASSED")


