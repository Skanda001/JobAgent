"""Headless-browser scraper for career sites that have no public JSON feed.

How it works (works for most modern career sites without per-site code):
  1. Open the search URL(s) from config.yaml in Chromium (Playwright).
  2. Record every JSON XHR/fetch response and look for lists of objects that look like
     job postings (title + url/id). Most career sites load their jobs this way.
  3. If no job-like JSON is found, fall back to reading the page's links and keep the ones
     that look like job-posting URLs.
Ids are derived from the (cleaned) job URL, so the same job keeps the same id whichever
method found it and you are never alerted twice for it.

Per-company options (all optional) in config.yaml, ats: browser:
  urls / url       search page(s) to open (put your filters, e.g. location, in the URL)
  link_re          regex a job link must match (DOM fallback)
  url_template     e.g. "https://x.com/job/{id}" when the JSON has ids but no links
  wait_selector    CSS selector to wait for before reading the page
  scrolls          how many times to scroll down (default 4)
  next_selector    CSS selector of a "next page"/"load more" button; pages: N clicks
  timeout_ms       per-operation timeout (default 30000)

Debug a company:  python jobwatch.py --debug-scrape "Google"
"""
import re
import time
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36")

NORM = lambda k: re.sub(r"[^a-z0-9]", "", str(k).lower())  # noqa: E731
TITLE_K = ["title", "jobtitle", "postingtitle", "positiontitle", "displayjobtitle", "jobname", "name", "text"]
WEAK_TITLE = {"name", "text"}
URL_K = ["joburl", "jobposturl", "applyurl", "absoluteurl", "canonicalpositionurl", "positionurl",
         "positionuri", "detailurl", "jobdetailurl", "url", "link", "href", "externalpath", "jobpath"]
ID_K = ["jobid", "reqid", "requisitionid", "requisitionnumber", "positionid", "displayjobid",
        "jobnumber", "idicims", "id"]
LOC_K = ["locationstext", "displaylocation", "joblocation", "normalizedlocation", "primarylocation",
         "positionlocation", "locations", "location", "city"]
TRACK = re.compile(r"^(utm_.*|src|source|gh_src|lever-source|fbclid|gclid|ref|referrer|trk|tracking.*)$", re.I)
DEFAULT_LINK_RE = re.compile(
    r"(/(jobs?|job_?details|positions?|openings?|roles?|requisitions?|vacanc\w*|postings?)/[^/?#]+)"
    r"|([?&](job_?id|req_?id|pid)=)", re.I)
BLOCKED = ("access denied", "just a moment", "attention required", "forbidden", "captcha", "are you a robot")
VIDEO_RE = re.compile(r"(youtube\.com|youtube-nocookie\.com|youtu\.be|vimeo\.com)/", re.I)
DOM_JS = """() => Array.from(document.querySelectorAll('a[href]')).map(a => {
  const t = (a.innerText || a.getAttribute('aria-label') || a.title || '').trim().split('\\n')[0].trim();
  return {href: a.href, text: t};
})"""


def canon_url(u):
    p = urlparse(u)
    q = sorted((k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not TRACK.match(k))
    return urlunparse((p.scheme, p.netloc.lower(), p.path.rstrip("/") or "/", "", urlencode(q), ""))


def _text(v):
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        return ", ".join(x for x in (_text(i) for i in v) if x)
    if isinstance(v, dict):
        for k in ("name", "text", "display", "label", "city", "value"):
            if k in v:
                return _text(v[k])
        return ", ".join(x for x in (_text(i) for i in v.values() if isinstance(i, (str, list))) if x)[:200]
    return ""


def _flatten_job_dict(d):
    norm = {NORM(k): v for k, v in d.items()}
    if any(isinstance(norm.get(k), str) and 5 <= len(norm[k].strip()) <= 160 for k in TITLE_K):
        return norm
    # Unwrap wrapper dicts such as Beesite's MatchedObjectDescriptor
    for v in d.values():
        if isinstance(v, dict):
            merged = {**v, **d}
            mn = {NORM(k): val for k, val in merged.items()}
            if any(isinstance(mn.get(k), str) and 5 <= len(mn[k].strip()) <= 160 for k in TITLE_K):
                return mn
    return norm


def _job_from_dict(d, base, tpl=None):
    norm = _flatten_job_dict(d)
    if "rel" in norm:  # HATEOAS link entry (e.g. Oracle REST links array), not a job
        return None
    title, strong = None, False
    for k in TITLE_K:
        v = norm.get(k)
        if isinstance(v, str) and 5 <= len(v.strip()) <= 160 and re.search(r"[A-Za-z]", v):
            title, strong = v.strip(), k not in WEAK_TITLE
            break
    if not title:
        return None
    url = None
    for k in URL_K:
        v = norm.get(k)
        if isinstance(v, str) and v.strip():
            url = v.strip()
            break
    if url and VIDEO_RE.search(url):
        return None
    ext = None
    for k in ID_K:
        v = norm.get(k)
        if v not in (None, "") and not isinstance(v, (dict, list)):
            ext = str(v)
            break
    if not strong and not url:   # {"name": ..., "id": ...} is usually a filter facet, not a job
        return None
    if not (url or ext):
        return None
    loc = ""
    for k in LOC_K:
        if norm.get(k):
            loc = _text(norm[k])[:200]
            break
    if url:
        full = urljoin(base, url)
        key = canon_url(full)
    elif tpl and ext:
        full = tpl.format(id=ext)
        key = canon_url(full)
        if "#" in tpl:
            frag = urlparse(full).fragment
            if frag:
                key += "#" + frag
    else:
        full, key = base, "id:" + ext
    return dict(ext=key, title=title, location=loc, url=full, posted="")


def _extract_jobs(obj, base, tpl=None):
    """Find the biggest list of job-like dicts anywhere inside a JSON document."""
    best = []
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, list):
            if len(cur) >= 2 and all(isinstance(x, dict) for x in cur[:5]):
                items = [j for j in (_job_from_dict(d, base, tpl) for d in cur if isinstance(d, dict)) if j]
                if len(items) >= 2 and len(items) >= 0.6 * len(cur) and len(items) > len(best):
                    best = items
            stack.extend(x for x in cur if isinstance(x, (list, dict)))
        elif isinstance(cur, dict):
            stack.extend(v for k, v in cur.items()
                         if str(k).lower() not in ("links", "_links") and isinstance(v, (list, dict)))
    return best


def _dom_jobs(page, link_re):
    out = []
    for it in page.evaluate(DOM_JS):
        href, text = it.get("href", ""), (it.get("text") or "").strip()
        if not href.startswith("http") or not (6 <= len(text) <= 160) or not link_re.search(href):
            continue
        out.append(dict(ext=canon_url(href), title=text, location="", url=href, posted=""))
    return out


def _settle(page, c):
    try:
        page.wait_for_load_state("networkidle", timeout=c.get("idle_ms", 15000))
    except Exception:  # noqa: BLE001
        pass
    if c.get("wait_selector"):
        try:
            page.wait_for_selector(c["wait_selector"], timeout=15000)
        except Exception:  # noqa: BLE001
            pass
    for _ in range(int(c.get("scrolls", 4))):
        try:
            page.mouse.wheel(0, 5000)
            page.wait_for_timeout(1000)
        except Exception:  # noqa: BLE001
            break


def _log(dbg, msg):
    if dbg is not None:
        dbg.append(msg)


def _scrape(ctx, c, dbg=None, shot=None):
    urls = c.get("urls") or ([c["url"]] if c.get("url") else [])
    if not urls:
        raise RuntimeError("no url/urls configured")
    link_re = re.compile(c["link_re"], re.I) if c.get("link_re") else DEFAULT_LINK_RE
    tpl = c.get("url_template")
    found = {}
    for url in urls:
        page = ctx.new_page()
        page.set_default_timeout(int(c.get("timeout_ms", 30000)))
        captured = []

        def on_resp(resp, captured=captured):
            try:
                ct = resp.headers.get("content-type") or ""
                if resp.request.resource_type in ("xhr", "fetch") and "json" in ct:
                    captured.append((resp.url, resp.json()))
            except Exception:  # noqa: BLE001
                pass

        page.on("response", on_resp)
        try:
            for attempt in range(2):
                try:
                    page.goto(url, wait_until="domcontentloaded")
                    break
                except Exception as e:  # noqa: BLE001
                    msg = str(e)
                    if attempt == 0 and any(k in msg for k in ("ERR_NETWORK_CHANGED", "ERR_NAME_NOT_RESOLVED", "Timeout")):
                        captured.clear()
                        time.sleep(2)
                        continue
                    raise
            title = (page.title() or "").lower()
            if any(b in title for b in BLOCKED):
                raise RuntimeError("blocked by bot protection (page title: %s)" % title[:60])
            _settle(page, c)
            dom = _dom_jobs(page, link_re)
            sel = c.get("next_selector") or c.get("more_selector")
            for _ in range(int(c.get("pages", 1)) - 1):
                if not sel:
                    break
                try:
                    page.click(sel, timeout=5000)
                except Exception:  # noqa: BLE001
                    break
                _settle(page, c)
                dom += _dom_jobs(page, link_re)
            if shot:
                page.screenshot(path=shot)
            js_jobs = {}
            for rurl, data in captured:
                items = _extract_jobs(data, url, tpl)
                if items:
                    _log(dbg, "JSON  %3d job-like items  %s" % (len(items), rurl[:120]))
                for j in items:
                    js_jobs[j["ext"]] = j
            _log(dbg, "page: %s" % url[:120])
            _log(dbg, "JSON responses seen: %d, job-like items: %d; DOM job links: %d"
                 % (len(captured), len(js_jobs), len({j["ext"] for j in dom})))
            chosen = list(js_jobs.values()) if len(js_jobs) >= 2 else dom
            _log(dbg, "using: %s" % ("JSON" if len(js_jobs) >= 2 else "DOM links"))
            for j in chosen:
                found[j["ext"]] = j
        finally:
            page.close()
    return list(found.values())


def _new_ctx(browser):
    return browser.new_context(user_agent=UA, locale="en-IN", timezone_id="Asia/Kolkata",
                               viewport={"width": 1366, "height": 900},
                               extra_http_headers={"Accept-Language": "en-IN,en;q=0.9"})


def fetch_many(companies):
    """Returns [(company, jobs|None, error|None, seconds)] like the API fetchers."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return [(c, None, "playwright not installed (pip install playwright && playwright install chromium)", 0.0)
                for c in companies]
    out = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox",
                                                             "--disable-blink-features=AutomationControlled"])
            for c in companies:
                t0 = time.time()
                ctx = _new_ctx(browser)
                try:
                    raw = _scrape(ctx, c)
                    if not raw:
                        raise RuntimeError("no job links or job JSON found (changed page, blocked, or needs "
                                           "link_re/url_template; try --debug-scrape)")
                    out.append((c, raw, None, time.time() - t0))
                except Exception as e:  # noqa: BLE001
                    out.append((c, None, "%s: %s" % (type(e).__name__, str(e).splitlines()[0][:180]), time.time() - t0))
                finally:
                    try:
                        ctx.close()
                    except Exception:  # noqa: BLE001
                        pass
            browser.close()
    except Exception as e:  # noqa: BLE001
        done = {x[0]["name"] for x in out}
        out += [(c, None, "browser error: %s" % str(e).splitlines()[0][:150], 0.0)
                for c in companies if c["name"] not in done]
    return out


def debug(c):
    from playwright.sync_api import sync_playwright
    dbg = []
    shot = "debug_" + re.sub(r"[^A-Za-z0-9]+", "_", c["name"]) + ".png"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        ctx = _new_ctx(browser)
        try:
            raw = _scrape(ctx, c, dbg, shot)
        finally:
            ctx.close()
            browser.close()
    print("\n".join(dbg))
    print("\n%d jobs found. First few:" % len(raw))
    for j in raw[:15]:
        print("  - %s | %s | %s" % (j["title"], j["location"] or "?", j["url"]))
    print("\nscreenshot saved:", shot)
    print("If 0 jobs: open the screenshot (blocked? cookie banner? empty search?), then adjust "
          "urls / wait_selector / link_re / url_template for this company in config.yaml.")
