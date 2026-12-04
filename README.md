# Fitness Dash

A self-hosted dashboard for Garmin Connect data. It shows running, strength training, sleep, HRV, resting heart rate, weight, body fat, lactate threshold and VO2 max as GitHub-style heatmaps or line charts, with daily, weekly, monthly or yearly points.

![Heatmaps over six months: run types, lactate threshold efficiency, VO2 max, HRV, resting heart rate, sleep score and weight](docs/screenshots/heatmaps.png)

<p>
  <img src="docs/screenshots/line-charts.png" width="49%" alt="Line charts over one year, one point per week">
  <img src="docs/screenshots/dark-daily.png" width="49%" alt="The dark theme: three months of daily points, runs as stacked columns by type">
</p>
It is built from three independent parts, all using only the Python standard library and plain browser JavaScript. There is no database, framework or build step.

| Part | Directory | Job |
|---|---|---|
| **Sync command** | `sync/` | Fetches data from the Garmin Connect Personal API into the cache file, then exits; run on a schedule |
| **Read API** | `api/` | Serves the cache as per-day metrics over HTTP (JSON), and the frontend's files |
| **Frontend** | `web/` | Static HTML, CSS and JS that calls the API and draws the charts in the browser |

The parts don't import each other; the cache file is the only thing sync and the API share, and the frontend only talks to the API over HTTP. They are deployed as two processes (sync, and the API serving the frontend) in one container.

## What it shows

| Panel | Heatmap (one cell per day) | Line chart (one point per day, week, month or year) |
|---|---|---|
| **Running** | Each day coloured by run type (base, tempo, intervals, long; the longest run's if several), split diagonally with strength on days with both; races are stars | Run distance and strength hours on a second axis, with stars on buckets holding a race. At daily granularity these are stacked columns instead of lines: each run coloured by type (base teal, tempo amber, intervals crimson, long blue; races orchid with a matching star), strength in light pink on top at 1 hour = 10 km, with gridlines every 5 km |
| **Lactate threshold** | Efficiency at threshold in effect each day: metres per heartbeat, threshold speed ÷ threshold heart rate (higher = more distance per beat). The tooltip also gives the pace, heart rate and the date they were set ("as of Feb 20"); the headline is the current pace | Pace (flipped, so faster is higher) and heart rate, one point per entry joined point to point; hovering any point shows the value in effect then |
| **VO2 max** | Garmin's running VO2 max estimate in effect each day (the precise value, one decimal), carried forward from the last update; the tooltip says when that was ("as of Dec 2"). The headline is the current value, with the change over the range | The estimate, one point per update joined point to point, like lactate threshold; hovering any point shows the value in effect then |
| **HRV** | Overnight HRV average | Nightly value / weekly, monthly or yearly average |
| **Resting HR** | Resting heart rate (darker = lower) | Daily value / weekly, monthly or yearly average |
| **Sleep** | Sleep score (<60, 60s, 70s, 80s, 90+); the tooltips give hours asleep too | Average hours asleep and average sleep score |
| **Weight** | Each day's weigh-in (its first with body fat, else its latest), carried forward over days with no reading; the tooltips give body fat % too, and say when a carried value was measured ("as of Nov 8") | Weight and body fat % (daily value / weekly average) |

- **Horizons:** 3M, 6M (the default), YTD, 1Y and 5Y. Every range ends today, in the viewer's time zone. 5Y is line charts only; switching to heatmaps on 5Y moves to 1Y.
- **Granularity** (line charts): D, W, M or Y, shown in place of the date range. Points are calendar days, Monday-start weeks, calendar months or calendar years. The last one runs to today, so it is usually partial; a partial first one is dropped, except on YTD, which starts on 1 January and never before. A horizon offers only the granularities that give 5 to 100 points (the most the 3M daily chart has), so each shows at most two: 3M D/W, 6M W/M, 1Y W/M, 5Y M/Y, and YTD whichever fit the time of year. Changing horizon resets to its default: D for 3M, M for 5Y, W otherwise. The limits are in `web/js/config.js`.
- **Layout:** on screens 1024px and wider, panels sit in two columns when the charts are short enough, otherwise they stack full-width. Heatmaps go by weeks (up to 28 in two columns); line charts go by points (up to 28), so 3M daily is full-width while 1Y monthly and 5Y yearly are two columns.
- **Lactate threshold:** Garmin's Personal API doesn't provide it (no history, and no pace at all), so it comes from a CSV you keep by hand, `lactate_threshold.csv` (gitignored; `/data/lactate_threshold.csv` in the pod), one row per change:

  ```csv
  date,heart_rate,pace
  2026-01-05,168,4:45
  2026-02-20,166,4:40
  ```

  Pace is min:sec per km (shown per mile in imperial units). Each row holds from its date until the next. Lines starting with `#` are ignored, and a row that doesn't parse is skipped and logged by the API. The API re-reads the file when it changes, so no restart is needed. With no file, or no rows up to the end of the range shown, the panel is left out.
- **VO2 max:** from Garmin's `maxmet/daily` endpoint, with `sport=RUNNING`, so only updates from runs count (walks and cycling have their own). Garmin updates it only after some runs, so most days carry the last update forward. The panel is left out when there is no estimate up to the end of the range shown.
- **Run headline:** the average run distance per week over the whole range, or per month or year at those granularities in line view.
- **Units:** metric or imperial, following the measurement system in your Garmin profile.
- **Colour scales:** the run heatmap is coloured by run type; the other heatmaps' bands are quantiles of the selected range, so colours are relative to your own data, except sleep score, which uses fixed bands.
- **Interaction:** hovering a point (or tapping it on a touch screen) highlights the same day, week, month or year in every chart, shows each panel's summary in the line above its chart (details such as race names stay in the tooltip), and shows the tooltip beside the point. Clicking pins it, so hovering no longer moves it, and a pinned tooltip follows its point as you scroll; taps always pin. Click or tap the point again, or anywhere else, to release it. Clicking a legend entry in line view hides or shows that series, and the choice is saved in the browser. On phones, long ranges scroll sideways and start at the most recent week.
- **Run types** (run heatmap, and the daily run columns): each run is classified from its Garmin summary, in this order:
  1. **Long:** 12 km or more, and at least 65% of the longest non-race run in the 28 days before, whatever the pace or structure (a half marathon race is long, and still gets its race star). The second part raises the bar late in a training block, so a 12 km base run a few days after a 20 km long run isn't long, while early in a block 12 km still is. Only earlier days count, so a run's type doesn't change as later runs come in, or with the range shown; races are left out so one doesn't raise the bar for the month after it.
  2. **Intervals:** a workout with rest or recovery splits that reached HR zone 4 at all (or has no heart rate data; an easy structured run that never left zones 1–3 falls through to tempo or base); or a structured workout (warm-up/cool-down splits) with at least 20% of the time in HR zones 4–5.
  3. **Tempo:** at least 45% of the time in zones 3–5 (threshold sessions included). It's under half so that easy warm-up, cool-down and recovery time doesn't push a tempo or hill session down to base.
  4. **Base:** everything else.

  The thresholds are constants at the top of `api/metrics.py`.
- **Light and dark themes:** the button at the right of the title switches between them, and the choice is saved in the browser. Until it is first used, the page follows the device's light/dark setting; after that the device setting is ignored. All colours, with the reasoning behind the chart colours, are in `web/css/theme.css`.
- **Stale data:** a note under the toolbar when the Garmin sync is failing (with its latest error; the whole message in its tooltip), has gone silent for over an hour, or hasn't succeeded for over a day.
- **Bookmarkable views:** the current horizon, chart type and granularity are kept in the URL, e.g. `?h=3m&v=line&g=d`.

## How it works

```
Garmin Connect ──► sync command ──► garmin_cache.json ──► read API ──► browser (web/)
 Personal API       (sync/)          raw responses        (api/)       GET /api/days
                    when due         per day              JSON
                      ▲
 webhooks ────────────┘ (the sync's own listener, POST /webhooks/activities or /webhooks/weight)
```

1. **Sync** (`sync/`): exchanges the Personal API key for a bearer token, then backfills five years of history for each data source (activities, sleep, HRV, daily summaries, weight and VO2 max). Only days missing from the cache are fetched, plus today and yesterday for the sources being refreshed, because those may not have finished syncing. "Today", the schedule and log times all use the machine's local time zone (`TZ`, else `/etc/localtime`; UTC in a container unless set, see [Sync schedule](#sync-schedule)). `python3 -m sync` refreshes everything once and exits, non-zero on failure; in the pod it runs as a long-lived loop instead (`--loop`, see below).
   - **The loop** (`sync/schedule.py`): one process that syncs each source on its own schedule: every `SYNC_INTERVAL` minutes (default 60) from `SYNC_START` (default 00:00) until midnight, each overridable per source ([Sync schedule](#sync-schedule)). It checks twice a minute in memory and calls Garmin only when something is due, and at once when a webhook is called. The first check after starting syncs every source that isn't turned off. Besides the schedule:
     - **Sleep, HRV, daily summaries (resting HR) and weight** stop for the day once today has a value (for weight, a weigh-in with both weight and body fat): they sync on schedule until it shows up, then not again until their first time tomorrow, which also refetches yesterday's final values. Until then, a value that changes after it first appears (resting HR, mostly) shows as first fetched.
     - **A day's weigh-in**, however it's fetched (on schedule, by the webhook, or as yesterday's refetch): a day with none takes the incoming one (the first of the day's readings with both weight and body fat, else the latest). A day with weight only takes the next incoming one in the same way. A day with both weight and body fat keeps it, and any reading after that is ignored, with a log line (`weight 2026-03-10: keeping 71.80 kg, 18.1% fat, ignoring 72.50 kg, no body fat ...`). Only `--refetch-weight` replaces it.
     - **Activities and weight** are fetched at once when their webhook is posted to ([Webhooks](#webhooks)). This happens even with their scheduled sync turned off, and for weight even once its day is done (a weigh-in with body fat is still kept, see above).
     - **VO2 max** is refreshed whenever an activities fetch brings new data (Garmin updates it after a run), even with its scheduled sync turned off.

     A source that is fetched refetches today and yesterday, so each day's first fetch also picks up yesterday's final values (a resting HR that changed later in the day, or a weigh-in with body fat after one without). Days before today that are missing from the cache are fetched with any sync, for every source that isn't turned off, so deleting the cache or adding a source backfills at the next one. A source with a missed time (the loop was failing, or the pod restarted) syncs once at the next check, not once per missed time. A failed sync is logged, and nothing is tried for 5 minutes; then whatever is still due is retried.

     Requests a day: one per scheduled sync of each source (a 60-minute interval from 00:00 is 24), except that sleep, HRV, daily summaries and weight stop once today's value is in (typically one each), plus about 2 per new activity on a webhook (activities and VO2 max), plus one per weigh-in on a webhook, plus one per source that isn't turned off for each restart.
   - **Token:** fetched on the first request, kept in memory and reused until 5 minutes before it expires (Garmin's tokens last 24 hours; the expiry is read from the token), then replaced. A token Garmin rejects (401) is replaced at once and the request retried; a second 401 fails. The token is never written to disk, so a restarted process gets a new one. If the key exchange itself is refused (400, 401 or 403), the error says the key may have expired or been revoked: Personal API keys expire after the 30 days to a year chosen when creating them, and Garmin emails about a week before. Create a new key and update the `garmin-key` secret ([Cluster prerequisites](#cluster-prerequisites); `kubectl delete secret garmin-key` first), then restart the pod.
   - **Logs and status:** every log line starts with its local time. Each sync logs what it fetched, each source with why (`startup`, `scheduled`, `webhook`, `after new activities` for VO2 max, `backfill` for past days missing from the cache) and whether it came back with new data (`sync ok: fetched activities (webhook, new data), vo2max (after new activities)`), or `sync failed:` with the traceback, which includes Garmin's status code and reply; from the second failure in a row it also logs how many and since when. A daily value logs once when today's is in (`sleep: today's value is in; no more scheduled syncs until 08:00 tomorrow`; for weight, `weight: today's weigh-in has weight and body fat; later readings are ignored`), so a day's log shows each source's scheduled and webhook syncs and when it finished. New tokens are logged with their expiry, and so is a token Garmin rejected early. The pod's logs go with it on every deploy, so each sync is also noted in `sync_status.json`, beside the cache on the data volume (format in `sync/status.py`): the last sync attempted and the last that succeeded, failures in a row and since when, the latest error (kept after it recovers), when each source was last fetched and last had new data, the token's issue, expiry and last rejection times, the last webhook acted on for each source, and the loop's last sign of life (it notes a heartbeat every 10 minutes while idle). `/api/health` serves it.
   - **Chunks:** requests are split into chunks that fit each endpoint's maximum range (for example, 30 days for sleep; activities use 90 days). Chunks are fetched newest first across all sources, so recent days are always refreshed before any backfill.
   - **Saved as it goes:** the cache is saved after every chunk, and a chunk's days are only marked fetched once its request succeeds. A sync that fails partway keeps everything before the failure, and the next run carries on from there.
   - **Pacing and retries** (`sync/client.py`): requests start at least 2 seconds apart. A rate limit (429), server error (5xx) or network failure is retried up to 5 times, waiting 10, 20, 40, 80 then 160 seconds (or the server's `Retry-After`, capped at 5 minutes). Other errors, such as 403, fail at once (a 401 gets a new token first, see above).
2. **Cache**: Garmin's responses stored per day in one JSON file, written atomically (temp file + rename) under a lock, so two overlapping syncs wait for each other. A day present with `null` or `[]` was fetched and had no data. The format is documented in `sync/cache.py`, and it is the only thing sync and the API share.
   - **Only the fields the dashboard reads are kept.** `KEEP` in `sync/cache.py` lists them, as Garmin's own field names and nesting, and everything else is dropped before saving. That cuts the cache by about 95%, to under 0.2 MB per year of history. A test checks that the API's output is the same from a trimmed cache as from full responses, so `KEEP` can't silently fall behind `api/metrics.py`.
   - **Days older than the history window are deleted** at the start of each sync, so the cache stays the same size instead of growing every year.
   - **Using a new field:** add it to `KEEP`, then delete the cache (or that source's days) so the next sync downloads them again with the field.
3. **API** (`api/`): reads the cache (re-reading it when the file changes), picks out the metrics, converts units and carries weight forward over days without a weigh-in. It also reads the hand-kept lactate threshold CSV, if there is one.
4. **Frontend** (`web/`): fetches the per-day metrics for the selected horizon only, then computes buckets, averages, colour bands and axes and renders them as HTML and inline SVG. A horizon inside a range it already fetched (3M after 6M, say) is cut from that response instead of fetched again.

### Where to change things

| To change… | Edit |
|---|---|
| What's fetched from Garmin, request pacing and retries | `sync/client.py` |
| Chunk sizes, history length | `sync/backfill.py` |
| When it syncs | `SYNC_INTERVAL`, `SYNC_START` and their per-source overrides ([Sync schedule](#sync-schedule)); the failure pause: `sync/schedule.py` |
| Which metrics the API returns, unit conversion, run-type rules | `api/metrics.py` (a newly read field also goes in `KEEP`, `sync/cache.py`) |
| API routes and validation, when data counts as stale | `api/server.py` |
| The webhook listener | `sync/webhook.py` |
| Horizons, granularities and their point limits, colours, chart sizes | `web/js/config.js` |
| Calendar buckets, which granularities a horizon offers, axis labels | `web/js/stats.js` |
| Panel contents, headlines, tooltips | `web/js/panels.js` |
| Heatmap / line chart drawing | `web/js/heatmap.js`, `web/js/linechart.js` |
| Page structure, toolbar | `web/index.html`, `web/js/main.js` |
| The stale-data note | `web/js/health.js` |
| Tooltip, tap-to-select on touch screens | `web/js/tooltip.js`, `web/css/tooltip.css` |
| Look and layout | `web/css/` — `base.css` (tokens, page), `toolbar.css`, `panels.css`, `heatmap.css`, `linechart.css`, `tooltip.css` |

Run distance always shows one decimal with thousands separators, dropping the decimal when it rounds to .0 ("1,234.6 km", "1,200 km") and strength time one decimal in hours, likewise dropping a .0 ("1.1h", "1h"), in headlines, tooltips and race details alike, via `distance()` and `hours()` in `web/js/format.js`; their axes step by at most one decimal. Numbers are formatted with round-half-to-even (`web/js/format.js`) and averages use compensated summation, matching the output of the earlier Python renderer exactly.

## APIs

### Read API (`python3 -m api`; port 8081 locally, 8080 in the pod)

| Route | Response |
|---|---|
| `GET /api/health` | `200 {"ok": true, "cache_updated": "<UTC time>", "sync": {...}, "stale": false, "stale_reason": null}`, or `503` until the first cache exists (with the same sync fields). `sync` is the sync's status file (`null` before the first sync). `stale_reason` is `never` (no successful sync), `failing` (the last sync failed), `stopped` (no sign of life from the sync loop for an hour) or `old` (no successful sync for 26 hours) |
| `GET /api/days?start=YYYY-MM-DD&end=YYYY-MM-DD` | Per-day metrics for the range (at most 1836 days: five years, plus the reach back to a Monday); `400` for a missing or bad range |

With `--static DIR` it also serves the frontend from `DIR` at `/` (files only, no directory listings). Every response carries `Cache-Control: no-cache`, so browsers pick up new JS and CSS right after a deploy.

`/api/days` returns:

```json
{
  "start": "2026-03-02", "end": "2026-05-31",
  "units": {"distance": "km", "weight": "kg"},
  "metrics": {
    "run_dist": {"2026-05-30": 18.0},
    "strength_mins": {"2026-05-26": 45.0}, "strength_count": {"2026-05-26": 1},
    "sleep_secs": {...}, "sleep_score": {...}, "hrv": {...}, "rhr": {...},
    "weight": {...}, "weighed_on": {"2026-05-31": "2026-05-29"}, "body_fat": {...},
    "lt_pace": {"2026-05-31": 285}, "lt_hr": {"2026-05-31": 168}, "lt_since": {"2026-05-31": "2026-05-01"},
    "vo2max": {"2026-05-31": 53.6}, "vo2max_since": {"2026-05-31": "2026-05-28"}
  },
  "races": {"2026-04-12": [{"name": "City 10K", "distance": 10.0, "duration": 2700.0}]},
  "runs": {"2026-05-30": [{"type": "long", "distance": 18.0, "race": false}]}
}
```

Each metric maps a day to a value in display units; days without data are left out, except `weight` and `body_fat`, which carry the latest reading forward; `weighed_on` gives the day each `weight` value was measured, so a carried-forward one differs from its own day. `lt_pace` (seconds per km or mile) and `lt_hr` are the lactate threshold in effect each day, and `lt_since` the date of its row in the CSV; they're empty without the CSV. `vo2max` is the running VO2 max estimate in effect each day, carried forward like `weight`, and `vo2max_since` the day Garmin last updated it. `runs` lists each day's runs in start order with their type (`base`, `tempo`, `intervals` or `long`).

## Running locally

Requirements: Python 3.9 or later. There are no third-party packages. Run the commands from the repo root.

The sync command reads the API key from `GARMIN_PERSONAL_API_KEY`. If that variable is not set, it reads the `garmin-key` Kubernetes secret through `kubectl` in your current context.

```sh
export GARMIN_PERSONAL_API_KEY=...
python3 -m sync                        # fill garmin_cache.json, then exit
python3 -m api --static web            # API + frontend on http://127.0.0.1:8081
```

`--static web` makes the API also serve the frontend, the same way it runs in production. The frontend uses ES modules, so open it over HTTP rather than as a file.

Run `python3 -m sync` again whenever you want fresh data, or `python3 -m sync --loop` to keep it fresh the way the pod does (on the schedule in [Sync schedule](#sync-schedule), in your local time); the API picks up the new cache without a restart.

To try it without a Garmin account, generate two years of made-up data (what the screenshots show) and serve that:

```sh
python3 docs/demo_data.py demo
python3 -m api --cache demo/garmin_cache.json --lactate-threshold demo/lactate_threshold.csv --static web
```

| Command | Flags (defaults) |
|---|---|
| `python3 -m sync` | `--cache garmin_cache.json`, `--refetch-activities START [END]`, `--refetch-weight START [END]`, `--loop` (keep running, syncing each source on its schedule), `--webhook-port PORT` (with `--loop` and `SYNC_WEBHOOK_SECRET`: listen for the activities and weight webhooks) |
| `python3 -m api` | `--cache garmin_cache.json`, `--lactate-threshold lactate_threshold.csv`, `--host 127.0.0.1`, `--port 8081`, `--static DIR` |

To fetch some days' activities again, replacing what's cached (after editing an activity in Garmin Connect, say, or adding a field to `KEEP`), add `--refetch-activities 2025-06-01`, or a `START END` pair for a range of days, inclusive. `--refetch-weight` does the same for weigh-ins (after deleting or correcting one), and is the only way to replace a day's weigh-in that has body fat; the two can be combined. Other sources and other days are left as they are.

The first sync downloads five years, about a hundred requests at 2 seconds apart, so allow several minutes; later ones are quick. If it is interrupted, the next run resumes where it stopped. To force a full refetch, delete the cache file. `garmin_cache.json` is gitignored.

### Tests

```sh
python3 -m unittest discover -s tests -t .
```

They cover the sync logic (with a fake Garmin client), the loop's schedule (reading the settings, intervals and start times, sources turned off, stopping for the day once today has a value, catching up a missed time, webhooks, the pause after a failure, the heartbeat), local time, reusing and replacing the token (and the message for a refused key), reporting which sources changed, the sync status file, staleness, the webhook listener, saving progress and resuming after a failure, trimming responses to `KEEP` (including a check that the API's output doesn't change) and dropping days outside the window, retries and backoff (including the real client against a local server), the cache lock, the metric extraction, the run-type rules, parsing and carrying forward the lactate threshold CSV, carrying VO2 max forward, and the read API's routes and static file serving.

## Deployment

The dashboard runs on a Kubernetes cluster. The manifests in this repo run it and give it a Service, but don't expose it outside the cluster; how you do that is up to you (see [Exposing it](#exposing-it)). The dashboard has no login of its own, so keep it on a private network or behind an IP allowlist or authentication.

### Manifests

Plain Kubernetes manifests in `k8s/garmin-dash.yaml` (all in the `default` namespace), deployed by `deploy.sh` with plain `kubectl`:

1. **Code ConfigMaps:** one per source directory, under fixed names: `garmin-dash-sync` (`sync/`), `garmin-dash-api` (`api/`), `garmin-dash-web` (`web/`), `garmin-dash-web-css` (`web/css/`) and `garmin-dash-web-js` (`web/js/`). Each is built from every file in its directory with `kubectl create configmap --from-file=<dir> --dry-run=client -o yaml | kubectl apply -f -`, so a new source file is picked up automatically, and a deploy overwrites the same five ConfigMaps instead of adding new ones. ConfigMaps can't hold subdirectories, which is why there is one per directory.
2. **Manifests:** `kubectl apply -f k8s/garmin-dash.yaml`, then any `k8s/*.local.yaml` files (gitignored, for your own ingress and other site-specific manifests).
3. **Restart:** `kubectl rollout restart deploy/garmin-dash`, then waits up to 5 minutes for the rollout. Mounted code only reloads in a new pod, so every deploy restarts it.

`k8s/garmin-dash.yaml` contains:

- **PersistentVolumeClaim `garmin-dash-data`** (256Mi): stores the cache (under 1 MB for the five years), so a restarted pod does not download the history again, the sync's `sync_status.json`, and the hand-kept `lactate_threshold.csv`.
- **Deployment `garmin-dash`**: one replica of `python:3.12-slim`, replaced on deploy with the `Recreate` strategy, because a ReadWriteOnce volume attaches to one node at a time: a deploy is down for a few seconds. With a volume that mounts on several nodes at once (ReadWriteMany), a rolling update with no downtime works instead (see the comment in the manifest): two pods at once are safe, as their syncs take turns on the cache lock, saves are atomic renames, and the API only reads. A `preStop` pause of 3 seconds keeps the old pod serving while the ingress stops routing to it, and the API exits on SIGTERM straight away. The code is mounted from the ConfigMaps (`/app/sync`, `/app/api`, and `web/` at `/srv/www`). The container runs two processes:
  - **sync** in the background: `python -m sync --loop --webhook-port 8090`, the loop described in [How it works](#how-it-works), with the webhook listener on port 8090 ([Webhooks](#webhooks)). A failed sync logs `sync failed` and keeps every chunk it completed; the retry fetches the rest. A shell loop restarts the process a minute after it exits (if the token exchange fails, say). The API key comes from the `garmin-key` secret as `GARMIN_PERSONAL_API_KEY`, and the schedule and time zone from the optional ConfigMap `garmin-dash-config` ([Sync schedule](#sync-schedule)).
  - **api** in the foreground: `python -m api --static /srv/www --lactate-threshold /data/lactate_threshold.csv` on port 8080, serving `/api/*` and the frontend. The container lives and dies with this process.

  The readiness probe waits until `/api/health` returns 200, i.e. until a cache exists.
- **Service `garmin-dash`**: port 80 → 8080.

### Exposing it

Put your ingress in a gitignored `k8s/<name>.local.yaml` and `deploy.sh` applies it with the rest. CI checks out a clean copy, so it won't see that file, but `kubectl apply` never deletes what it isn't given, so the ingress stays in place between deploys. For example, with Traefik, an IP allowlist and a hostname that only resolves on your network (replace the placeholders):

```yaml
apiVersion: traefik.io/v1alpha1
kind: Middleware
metadata:
  name: garmin-dash-allowlist
  namespace: default
spec:
  ipAllowList:
    sourceRange:
      - 192.168.1.0/24   # your LAN
      - <pod-cidr>       # if clients arrive via an in-cluster VPN router, they're SNATed to a pod IP
---
apiVersion: traefik.io/v1alpha1
kind: IngressRoute
metadata:
  name: garmin-dash
  namespace: default
spec:
  entryPoints: [websecure]
  routes:
    - kind: Rule
      match: Host(`dash.example.com`)
      middlewares:
        - name: garmin-dash-allowlist
      services:
        - kind: Service
          name: garmin-dash
          port: 80
  tls:
    certResolver: <your-resolver>
```

Any other ingress controller works the same way: route to Service `garmin-dash` on port 80.

### Cluster prerequisites

These are not defined in this repo and must already exist in the cluster:

- A default StorageClass that can provision the PVC.
- The API key secret:

  ```sh
  kubectl -n default create secret generic garmin-key --from-literal=GARMIN_KEY=<personal-api-key>
  ```
- Optionally, the webhook secret `garmin-dash-webhook`, to fetch new activities or weigh-ins when something posts to their webhook ([Webhooks](#webhooks)).
- Optionally, the ConfigMap `garmin-dash-config`, for the sync's schedule and time zone ([Sync schedule](#sync-schedule)).

### CI/CD

`.github/workflows/deploy.yml` runs when a push to `main` changes `sync/**`, `api/**`, `web/**`, `deploy.sh`, `k8s/**` or the workflow files. It can also be started by hand with `workflow_dispatch`. It runs on a self-hosted runner labelled `on-prem` that already has `kubectl` access to the cluster. The job:

1. Checks out the repo.
2. Runs `./deploy.sh`.

A concurrency group stops two deploys from running at the same time.

To deploy by hand without CI:

```sh
./deploy.sh --context my-cluster   # extra arguments go to every kubectl call; omit to use the current context
```

### Operating it

```sh
kubectl logs deploy/garmin-dash -f                              # sync progress and failures (this pod only)
kubectl exec deploy/garmin-dash -- python -c "import urllib.request as u; print(u.urlopen('http://127.0.0.1:8080/api/health').read().decode())"   # sync status, kept across deploys
kubectl exec deploy/garmin-dash -- python -m sync --cache /data/garmin_cache.json   # refresh everything now (waits if a sync is running)
kubectl exec deploy/garmin-dash -- rm /data/garmin_cache.json   # force a full refetch on the next sync
kubectl cp lactate_threshold.csv "$(kubectl get pod -l app=garmin-dash -o name | head -1 | cut -d/ -f2)":/data/lactate_threshold.csv   # upload the threshold CSV (picked up without a restart)
kubectl exec deploy/garmin-dash -- python -m sync --cache /data/garmin_cache.json --refetch-activities 2025-06-01   # refetch one day's activities (or START END)
kubectl exec deploy/garmin-dash -- python -m sync --cache /data/garmin_cache.json --refetch-weight 2025-06-01 2025-06-30   # refetch weigh-ins for a range
```

### Sync schedule

Each source syncs every `SYNC_INTERVAL` minutes, starting each day at `SYNC_START` and running until midnight: with `60` and `08:00`, at 08:00, 09:00 and so on to 23:00. `SYNC_INTERVAL_<SOURCE>` and `SYNC_START_<SOURCE>` override them for one source. An interval of `0` turns a source's scheduled sync off (`SYNC_INTERVAL=0` turns them all off), and `1440` syncs it once a day at its start time. Sleep, HRV, daily summaries and weight stop for the day once today has a value, so for them the interval is how often to try until it shows up.

| Variable | Default | Values |
|---|---|---|
| `SYNC_INTERVAL` | `60` | minutes, 0 (off) to 1440 |
| `SYNC_START` | `00:00` | `HH:MM`, local time |
| `SYNC_INTERVAL_<SOURCE>`, `SYNC_START_<SOURCE>` | the two above | the same, for one of `ACTIVITIES`, `SLEEP`, `HRV`, `SUMMARIES` (daily summaries: resting HR), `WEIGHT`, `VO2MAX`, `PROFILE` (units) |
| `TZ` | the container's (UTC) | a zone name such as `Europe/London`, for the start times and "today"; leave it out if something else already sets `TZ` in the pod |

The pod reads them from the optional ConfigMap `garmin-dash-config`. Without the ConfigMap, every source syncs hourly in UTC. A bad value stops the sync with an error naming the variable (in the pod's log; the shell loop tries again every minute). For example, to try sleep, HRV and resting HR hourly from 07:00, weight from noon, the profile once a day, and activities only on webhooks:

```yaml
# k8s/sync.local.yaml (gitignored; deploy.sh applies it)
apiVersion: v1
kind: ConfigMap
metadata:
  name: garmin-dash-config
  namespace: default
data:
  TZ: Europe/London
  SYNC_START: "07:00"
  SYNC_START_WEIGHT: "12:00"
  SYNC_INTERVAL_ACTIVITIES: "0"   # the activities webhook fetches new activities
  SYNC_INTERVAL_VO2MAX: "0"       # refreshed after each new activity anyway
  SYNC_INTERVAL_PROFILE: "1440"
```

Deploy (or `kubectl apply -f k8s/sync.local.yaml` and `kubectl rollout restart deploy/garmin-dash`). The loop logs the schedule it's using when it starts (`sync loop started: activities off, sleep every 60 min from 08:00, ...`).

With activities turned off, they're fetched only on webhooks (the startup sync skips them too) or with `--refetch-activities`. An activity whose webhook is lost, or a change made to an older activity in Garmin Connect (marking a run as a race, deleting one), then waits for the next activity's webhook if it's from today or yesterday, and otherwise for `--refetch-activities`. To catch those up daily instead, give activities `SYNC_INTERVAL_ACTIVITIES: "1440"` with a `SYNC_START_ACTIVITIES`. Weight works the same way with `SYNC_INTERVAL_WEIGHT: "0"` and its webhook (a weigh-in deleted or corrected later needs `--refetch-weight`).

### Webhooks

Instead of polling, the sync can fetch activities or weight when told to: post to a source's webhook whenever new data for it is likely to be in Garmin Connect (a new activity, a new weigh-in), from another service's webhook, say. The request carries no data the sync uses, so the body can be anything, or empty:

```http
POST /webhooks/activities      (or /webhooks/weight)
Authorization: Bearer <SYNC_WEBHOOK_SECRET>
```

It answers `202` (`{"queued": true, "requested": "<time>"}`) and wakes the sync loop, which fetches that source once, straight away (activities that bring new data also refresh VO2 max). A missing or wrong token gets `401`, another path `404`, and a body over 64 KB `413`. Every request is a new trigger, so duplicates cost at most an extra fetch, and a caller can retry on errors (during a deploy, the pod is down for a few seconds). The fetch covers today and yesterday; an older activity or weigh-in uploaded late needs `--refetch-activities` or `--refetch-weight`. Weight's webhook fetches even once today's weigh-in has body fat, but a reading after that is ignored and logged ([How it works](#how-it-works)).

The sync process listens itself, on port 8090, apart from the dashboard: the Service exposes it in the cluster, and an ingress that routes to port 80 ([Exposing it](#exposing-it)) doesn't expose it outside. A caller in the same cluster posts to `http://garmin-dash.default.svc.cluster.local:8090/webhooks/activities` (or `/webhooks/weight`). Both webhooks share one secret. To turn them on, create the secret (any long random string) and restart:

```sh
kubectl -n default create secret generic garmin-dash-webhook --from-literal=SECRET="$(openssl rand -hex 32)"
kubectl get secret garmin-dash-webhook -o jsonpath='{.data.SECRET}' | base64 -d   # the token, for the caller
kubectl rollout restart deploy/garmin-dash
```

Without the secret, nothing listens on 8090 and activities and weight are fetched only on their schedule (and when the pod starts), so keep `SYNC_INTERVAL_ACTIVITIES` and `SYNC_INTERVAL_WEIGHT` above 0. The sync logs each webhook it receives and the sync it starts (`sync ok: fetched weight (webhook)`), and `/api/health` shows the last one it acted on for each source (`sync.webhooks.activities`, `sync.webhooks.weight`), so a caller that isn't getting through shows up there. A webhook that lands on the pod being stopped during a deploy fails; unless the caller retries, the source's next scheduled sync picks the data up, if it's on.
