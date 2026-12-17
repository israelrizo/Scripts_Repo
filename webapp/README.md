# JMeter Control Center (Scripts_Repo web UI)

Web front end for the `*-jmeter-framework` projects of this repository. It runs **on each performance engineer's
computer** (`http://localhost:8090`) and drives the JMeter **Master + Slaves on EC2 through the AWS CLI / SSM**:
it starts the servers only when needed (they shut down automatically at 18:00), keeps them in sync with the
repository, launches the tests on the Master, streams the console and downloads the reports.

| Feature | Where |
|---------|-------|
| Browse every client project, its tags (`run_by_tag.sh`), scripts, data files | Projects → project |
| Run a tag (optional `-J/-G` overrides, Master only or distributed on the slaves), live console, graceful stop / kill · up to 3 projects at the same time, one execution per project | Tags → ▶ Run |
| Upload `.jmx` (validated, scanned for bad CSV paths) into any `tests/` sub-folder, register its tag | Scripts |
| Upload CSV/TXT/… to `data/`, rsync `data/` + `tests/` to the slaves | Data files · Sync to slaves |
| Create a new project with the standard structure (template from `blacklist-jmeter-framework`) | Projects → ＋ New project |
| Live charts from InfluxDB: virtual users, hits/s, errors/s, avg & p95, requests, errored requests, error %, response-code pie, p95 per transaction | Run page · Live monitor |
| HTML reports of every execution, `.tar.gz` download, comparison of runs vs. a baseline | Reports · Compare |
| **Confluence results report** ("Plantilla Reporte de Resultados") pre-filled from the HTML report + InfluxDB, charts as images, zipped report/.jmx/log attached, per-user API token | Reports → Confluence |
| **Schedules**: once / daily / weekly per tag, timezone-aware, waits if the generator is busy | Schedules |
| **Server check**: resolves the hosts a script calls (variables + `__P()` defaults) and tests DNS → TCP → TLS → HTTP | Tags → Servers |
| **E-mail quick report** at run start / end to qaperformance@bancobase.com + project staff (+ mock preview) | Settings → SMTP · project → Settings |
| **Jira**: ticket per run (typed in the run dialog), results comment posted when the run ends | Run dialog · Atlassian |
| **Bitbucket**: commit & push / pull of this repo from the UI; **1-click shift-left** PR in the app repo | Git · project → Settings |
| **CI API** (`/api/v1/runs`, Bearer tokens) used by the shift-left performance gate | Account → API tokens |
| Grafana deep links (project dashboard + application + run window) | Run · Reports · Monitor |
| Comparison vs a pinned **baseline**, regression threshold, Δ% charts, trend, CSV | Reports → Compare |
| Optional **2FA** (TOTP) per user, admin reset | Account |
| Desktop **launcher** with icon that opens the SSM tunnels (8090 + Grafana) | `tools/launcher/` |
| **Servers**: start / stop Master + Slaves (EC2), state, SSM, auto-off countdown, health check, who holds the Master | Servers |
| **Remote runs** on the Master via SSM: repo sync on every server, live console, report download, optional auto start / stop | Tags → ▶ Run |
| **Tunnels** (SSM port forwarding) to Grafana 3000, InfluxDB 8086 or any port; Live monitor opens InfluxDB by itself | Servers |
| **Repository as source of truth**: runs blocked until local changes are committed & pushed; sync / force-sync servers | Git · Servers |
| E-mail **from your own account** (SMTP; Gmail with an App Password) with the HTML report attached | Settings → E-mail |
| **Google Chat** messages (start / end, same thread) to default spaces + per-project spaces | Settings → Google Chat |
| **New Relic** (shared account): APM services behind each script found from its hosts/paths; their metrics for every run in the run page, e-mail, Chat, Jira and the Confluence report | Settings → New Relic · Tags → New Relic |
| **Background service** on macOS (LaunchAgent) and Windows (Task Scheduler): schedules fire without opening the app, keep-awake + wake timers | `tools/service/` · Schedules |
| **✎ JMeter**: open any script in the JMeter GUI installed on your computer (per-user path) | Tags · Scripts · Account |
| **Script quality review** R01–R20 (score + feedback in Spanish) on upload, Quality tab, Git page and GitHub Actions | Quality · Git |
| **Quick run** (<kbd>Ctrl</kbd>/<kbd>⌘</kbd>+<kbd>K</kbd>) and *Run again*; accessibility review in `docs/ACCESSIBILITY_REVIEW.md` | everywhere |
| Users with roles `admin` / `operator` / `viewer` | Users |

## Quick start

```bash
webapp/tools/service/install_macos.sh                                         # macOS: service + launcher
powershell -ExecutionPolicy Bypass -File webapp\tools\service\install_windows.ps1   # Windows
```

Scripting standards (Spanish, ready for Confluence): **[docs/Guia_Scripting_JMeter_Control_Center.md](docs/Guia_Scripting_JMeter_Control_Center.md)**.

Open **JMeter Control Center** (creates the Python environment and your login the first time), then
*Settings → AWS* (profile, region, instance ids, SSH key) and *Settings → E-mail* (address + App Password). Full guide:
**[DEPLOYMENT.md](DEPLOYMENT.md)**. Without the launcher:

```bash
cd webapp
python3 -m venv .venv && ./.venv/bin/pip install -r requirements.txt
./.venv/bin/python manage_users.py add <you> --role admin
SR_MODE=aws ./.venv/bin/python run.py      # → http://localhost:8090
```

## Appearance

The bar at the top of every page has the light / system / dark switch and the theme menu (also in My account → Appearance):
**Performance** (default), **Console** (a terminal) and **Visor** (the heads-up display of a game). The choice is kept in each
browser. A theme is a block of colours in `srapp/static/themes.css`, read by the pages and by the live charts.

The interface grows with the window from 1920 px wide (large and 4K monitors). Each user can fix the size (90 to 175 %) in
the same menu. Measures in the CSS are in `rem` for this: avoid `px` except for hairlines and media queries.

## How runs work

**AWS mode** (default with the launcher): the app checks that your clone is committed and pushed, starts the servers
if needed, fast-forwards Master and Slaves to the same commit with `aws ssm send-command`, verifies `jmeter-server` on
the Slaves (copying the project from this computer over SSH through SSM), takes a Master slot and starts `run_by_tag.sh <tag>` detached on the Master. The console is mirrored
every few seconds; at the end the result folder is downloaded through an SSM tunnel into your clone, notifications
go out, and the servers can be stopped. Closing the app does not stop the test; the app re-attaches on next start.

On the Master the project's own `run_by_tag.sh` runs unchanged with `webapp/bin` first on `PATH`. Its `jmeter` shim
calls the real JMeter and appends the UI overrides, `-Jdata_dir=<project>/data`, and in distributed mode
`-R <slave IPs>` with every `-J` mirrored as `-G`.

**Local mode** (*Settings → AWS* disabled): the same, executed on the machine where the app runs (legacy setup with
the app installed on the Master).

## Reservations of the Master

Servers → Reservations. While a reservation lasts only its owner's tests start; running tests are never stopped. One file
per installation in `.jmcc/reservations/` on the Master (`srapp/reservations.py`), checked on this computer and again just
before copying the scripts. It counts from the moment it reaches the Master: made with the servers off, it waits here.
A scheduled test that finds the Master reserved waits up to 30 minutes for it.
Installations with an older version ignore reservations.

## Worse than before

When a test ends, `srapp/regress.py` compares each transaction with the baseline (Reports → ☆ Base) or with the median of
the last 5 tests with the same load (3 at least). A difference counts over the project's percentage (Settings, 15 by
default), over 30 ms and, against several tests, worse than all of them. The verdict does not change.
A baseline that is not on this computer is brought while the test starts, so the end notices never wait for it. A report
fetched after the end of its test is compared when it arrives.

## Automatic stop

Project → Settings → Acceptance criteria → *Automatic stop* (AWS mode). `srapp/guard.py` runs on the Master next to the
test, reads the `.jtl` as JMeter writes it and, when the p95 or the errors of the last 30 s stay over the limit for the
chosen time, asks JMeter for an orderly shutdown: the report is generated and the run ends as *stopped* with the reason.
It needs `python3` on the Master. The run dialog can turn it off for one run (stress tests).

## Health of the generators

While a test runs, `srapp/health.py` reads CPU, memory, ports, disk, network and (with a JDK) the Java heap of the Master
and the Slaves in use every 30 s through SSM. The run page and the page to watch a teammate's test show them; a problem in
two readings in a row is written in the console. The limits are rules of thumb (CPU 80 %, see `LIMITS`).

## Review of the measurement

When a test ends `srapp/measure.py` compares JMeter's report, InfluxDB and the health of the generators and warns about
numbers that mislead: a saturated generator, too few requests, failed requests in the averages, transaction controllers
counted twice in the live charts, points lost by InfluxDB, and users that waited more than the percentiles say because
JMeter slowed down with the system. It never changes the result or the verdict.

## Load from the run

The run dialog asks for users, ramp-up and duration when the script reads them from properties (`${__P(threads,100)}`,
`rampup`, `duration`). A script with fixed users says so there, and *Prepare* (also in project → Scripts) changes it keeping
its numbers as defaults. Scripts with several thread groups or a table of steps are changed in JMeter. A property the
script never reads (`-Jthreads=50` with fixed users) is announced in the console instead of being ignored in silence.

## Layout

```text
webapp/
├── run.py                # waitress server (SR_HOST:SR_PORT)
├── manage_users.py       # CLI user management
├── bin/jmeter            # PATH shim (distributed + overrides)
├── srapp/                # Flask app: app.py, projects.py, runner.py, influx.py, users.py, report.py, ...
│                         #   aws.py (EC2/SSM), remote_run.py (remote pipeline), tunnels.py, push_sync.py (rsync/tar over SSM), google.py (Chat)
├── project_template/     # base for new *-jmeter-framework folders
├── tools/launcher/       # laptop launcher (macOS app / Linux menu entry) with icon
├── deploy/               # jmeter-server unit for the slaves (+ legacy Master install)
└── instance/             # (git-ignored, per computer) users, settings, encrypted tokens, run logs
```

## Confluence report

1. Each user: **Confluence** (top bar) → URL, type (Cloud: e-mail + API token · Data Center: PAT), default space / parent page → *Test connection*.
2. Reports → an execution → **Confluence**. The form follows the *Plantilla Reporte de Resultados* section by section:
   * header, *Resultados Generales* and the per-transaction table come from `html_report/statistics.json`;
   * peak users, throughput, errors/s, response-code distribution and p95 per transaction come from InfluxDB for the execution window, rendered as PNG charts;
   * acceptance criteria (avg, p95, error %, TPS) set the **SATISFACTORIA / INSATISFACTORIA** status macro automatically (overridable);
   * all narrative sections are drafted in Spanish from the measured values and stay editable (*Regenerar textos* redrafts them).
3. *Vista previa* shows the page exactly as it will look; *Publicar* creates the page (or a new version of the same page on re-publish) and uploads charts, the zipped HTML report, the .jmx and the console log as attachments.

Per-project defaults (app name, scope rows, criteria, stakeholders, space/parent) are remembered after each publish.
Tokens are encrypted with `instance/confluence.key` (Fernet); back up that file together with `instance/confluence/`.
