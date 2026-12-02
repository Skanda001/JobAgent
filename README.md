# JobWatch

Checks company career pages every 3 hours, 24/7, on GitHub's servers (your computer can be off).
Alerts you by email (and optionally Telegram) when a new SDE / SWE / AI / ML / software opening
appears, shows everything on a dashboard with pop-ups, and tracks the applications you've made.

- **Priority companies** (Google, Microsoft, Amazon, Adobe, Atlassian, Uber, Goldman Sachs, Intuit,
  Salesforce, and the rest of your list) are marked `priority: true` in `config.yaml`. Their openings
  are listed first in alerts, tagged PRIORITY, and starred on the dashboard.
- **Other popular companies** (Stripe, Databricks, Cloudflare, Airbnb, Apple, Meta, Netflix, ...) are
  checked every run too, and alert you just the same.
- **Sites without a feed** are read with a headless browser (`scraper.py`).

## One-time setup (about 10 minutes)

1. **Create a GitHub repo** from this folder (public is recommended: free unlimited Actions minutes and
   free GitHub Pages; nothing private is stored in it, see "Privacy" below):
   ```bash
   git init -b main && git add -A && git commit -m "JobWatch"
   gh repo create jobwatch --public --source . --push
   ```
2. **Add secrets** (repo -> Settings -> Secrets and variables -> Actions), or with the CLI:
   ```bash
   gh secret set JOBWATCH_EMAIL_USER   # your Gmail address (the sender)
   gh secret set JOBWATCH_EMAIL_PASS   # a Gmail App Password (Google Account -> Security -> 2-Step Verification -> App passwords)
   gh secret set JOBWATCH_EMAIL_TO     # where alerts should go (can be the same address)
   # optional Telegram: create a bot with @BotFather, message it once, then
   # gh secret set JOBWATCH_TELEGRAM_TOKEN ; gh secret set JOBWATCH_TELEGRAM_CHAT ; and set telegram.enabled: true in config.yaml
   ```
3. **Test which sources work** (Actions tab -> JobWatch -> Run workflow -> mode: `check`). The run's
   summary shows a table. I could not test the company URLs against the live sites, so expect to fix a
   few: use mode `debug` with the company name to get a screenshot and a list of what the scraper saw,
   then adjust that company's `urls`, `wait_selector`, `link_re` or `url_template` in `config.yaml`,
   or set `enabled: false`.
4. **Start it**: run the workflow once in mode `run`. After that it runs by itself every 3 hours.
   The first run stores everything it finds and alerts you only for fresher/intern-tagged roles, so
   you aren't flooded.
5. **Turn on the dashboard**: after the first run creates the `data` branch, go to Settings -> Pages ->
   Deploy from a branch -> `data` / `(root)`. Your dashboard is then at
   `https://<your-username>.github.io/jobwatch/`.

## Changing things
- **Run frequency:** edit the `cron` line in `.github/workflows/watch.yml` (`"7 */3 * * *"` = every 3 h;
  `"7 */4 * * *"` = every 4 h). GitHub can start scheduled runs a few minutes late.
- **Roles/locations/seniority:** `keywords_include`, `keywords_exclude`, `fresher_signals`, `locations`.
- **Add a company:** add an entry to `companies:` (see the examples in the file). Make it a priority
  company with `priority: true`.

## How it avoids missing things
- Each posting is alerted once; closed postings are marked inactive. IDs come from the job URL, so a
  posting isn't re-alerted if the scraper switches between its two reading methods.
- If an email fails to send, those roles stay queued and go out on the next run.
- If a source breaks (URL changed, blocked, empty) for 3 runs in a row, you get **one** email listing
  all such sources, and the dashboard's "Source health" tab shows them. An empty response is treated
  as a failure, never as "all jobs closed".
- If the whole workflow fails, you get an email (and GitHub also emails you about failed runs).
- The dashboard warns you if its data is more than ~7 hours old (scheduler paused/failing).
- A keepalive commit is made if the repo is quiet for 45 days, because GitHub pauses scheduled
  workflows after 60 days without repository activity. If you ever see the workflow disabled in the
  Actions tab, just click "Enable workflow".

## The dashboard
- Openings with ⭐ priority companies first, search, fresher/intern and priority filters.
- Pop-up toasts (and optional desktop notifications) for new openings while the tab is open. When the
  tab is closed, email/Telegram are your push alerts.
- Set a role to saved / applied / interview / offer / rejected / ignored, add notes, or log an
  application you made elsewhere. **The tracker is stored in your browser only** (nothing is sent
  anywhere). Use Export / Import to back it up or move it to another device.

## Privacy
The `data` branch (public if the repo is public) contains the job database and `data.json`: job
listings, first-seen times and source health. It contains no secrets, no email address, and none of
your applications (those stay in your browser). If you prefer a private repo, you'll need GitHub Pro
for Pages, and Actions minutes are limited (2,000/month on the free plan); with 3 browser workers a
run takes roughly 5-10 minutes, which can use most of that.

## Limits
- Matching is by job **title** (listing feeds don't include experience requirements), so some
  "Software Engineer" roles will want experience. The fresher tag marks titles that clearly say
  intern/graduate/SDE 1 and similar.
- Some career sites block automated browsers (you'll see "blocked by bot protection" in Source health).
  For those, rely on the company's own email job alerts and LinkedIn alerts as a backup.
- Poll politely: it makes a few requests per company every few hours. Respect each site's terms.

## Running locally (optional)
```bash
pip install -r requirements.txt && playwright install chromium
cp .env.example .env            # fill in secrets
python jobwatch.py --check      # test sources
python jobwatch.py --once       # one run
python dashboard.py             # local dashboard + scheduler at http://127.0.0.1:5055
python test_offline.py          # tests (no network)
```

## Files
`.github/workflows/watch.yml` scheduler · `jobwatch.py` core · `scraper.py` browser scraper ·
`static/index.html` dashboard (GitHub Pages) · `dashboard.py` optional local dashboard ·
`config.yaml` settings · `test_offline.py` tests
