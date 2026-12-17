# Domestic paper trading validation

This source-only repository validates a domestic paper trading application.
It does not support real-money orders through GitHub Actions.

The [desktop mode selector](DESKTOP_MODE.md) is a separate Windows runtime
candidate for supervised domestic trading. No live authorization ships with it.
Only the operator's fresh, local, interactive approval can authorize orders for
one regular session. Never put live keys into the paper workflows.

## Privacy and state

Credentials are GitHub Actions secrets, never source files. The broker subprocess's
stdout/stderr is written to private temporary files, never the public job log.
No account reports, trading records or runtime artifacts are published here.
The SQLite ledger is backed up consistently and encrypted with Fernet before it
is stored on a separate private repository branch. The encryption key is separate
from that repository. Original local records and private source history are retained.

## Single host and recovery

Paper execution is disabled until the local bot has stopped and ownership has
been handed off. The local installation has an order-block marker. Public
workflow concurrency serializes runs. A fast-forward private Git commit marks
state dirty BEFORE any orders, providing a durable ownership check.
Clean completion saves the encrypted ledger and releases the dirty marker.
Every five minutes a consistent encrypted checkpoint is saved while dirty remains
set. Any interruption, conflicting state update or failure blocks further sessions
until a person reconciles the private ledger against broker orders and holdings.
Do not clear a dirty marker without reconciling outstanding and uncertain orders.

## Schedule and limitations

The scheduled workflow starts at 23:45 UTC Sunday–Thursday (08:45 KST weekdays).
Morning and afternoon jobs hand off at approximately 12:00 KST and end at 15:50.
Holidays are handled by the application's trading calendar. The private control
file supplies the original contest expiry date. The owner-authorized repository
variable `PAPER_CONTINUE_AFTER_CONTEST=true` allows continued paper validation
after that date; it does not bypass ownership, dirty-state or duplicate-session
checks. Set `PAPER_ENABLED=false` to stop future trading jobs. Broker account
expiry is independent: this application never renews or resets an account.
After each successful afternoon session, a read-only performance audit is saved
as `reports/latest-audit.json` inside the encrypted private state. Audit failures
are flagged separately and do not discard the trading ledger.
There is a handoff gap while the next runner starts. GitHub can delay or drop
scheduled jobs. This is bounded paper validation, not guaranteed always-on hosting
or a suitable basis for unattended real-money trading. Failure notifications from
Actions must remain enabled. No automatic retry of an uncertain trading session.

The cloud profile disables paid AI calls and local subscription CLIs. Technical
rules and configured risk limits remain; this differs from local AI-assisted operation.
`workflow_dispatch` defaults to a read-only broker check. It does not test a fill.

## Health alerts and account renewal

`Paper trading health alerts` checks completed paper workflow failures,
cancellations and timeouts. Its independent scheduled checks run approximately
every ten minutes during the expected market window. It checks private state
age, trading heartbeat, recent runtime errors, uncertain orders, missed sessions
and daily audit status without sending any broker orders or changing ownership.
Incident output contains fixed generic codes only. Enable GitHub Actions failed
workflow email/web notifications and watch this repository. The manual
`test_alert=true` option intentionally fails a no-trading job to test delivery.
GitHub scheduling and email delivery can be delayed; this is not an independent
always-on external monitoring service. A full GitHub outage can affect both the
bot and its monitor. Desktop popups depend on the user's email/browser settings.

Extending the application schedule does not extend the broker's paper account.
Before renewal, stop new sessions, finish/reconcile orders, and preserve an
encrypted final ledger for the old contest. A new account or a reset paper
investment period needs a separate ledger and token cache, validated credentials,
and a read-only broker check before orders are enabled. Never replace the old
ledger's account binding to make a new account fit. Compare returns separately;
a fresh virtual cash allocation is not investment profit. This application does
not submit account applications or reset contests automatically.

## Private fill notices

New execution rows are polled every two seconds by new paper sessions. Encrypted
events and an account-bound cursor are pushed to a separate private `paper-alerts`
branch, never the trading-state branch. A workflow in the private repository
checks that the destination is still private and creates an owner-mention issue.
GitHub email/web notification delivery depends on user settings and service delays.
The watchdog also queues missing notices from the five-minute checkpoints, which
covers an older running session without restarting it. Historical fills are not
resent when the cursor is initialized. Account/ledger resets require explicit
cursor review. No account numbers, broker order IDs or credentials enter notices.
Private notification jobs consume the account's included private Actions minutes;
the free allowance is finite. Delivery failures generate Actions failure alerts.
No paid allowance is enabled by this code. A recorded fill is checked against the
broker again in the post-market review; it is not proof of profitable operation.

## Daily official news inputs

The virtual server profile collects Fed and ECB official RSS releases at startup
and every fifteen minutes in a separate worker. Dated titles/links and source
health are stored in encrypted private daily reports. This covers selected official
sources, not every market or trending story. No paid AI service is called.
An exact official policy-decision title with a verified recent publication time
pauses new entries for sixty minutes; technical signals and all existing limits
still apply afterward. Exits/reconciliation are unaffected. Domestic DART negative
and severe-disclosure rules remain in force. Missing feeds are marked unavailable,
not interpreted as bullish news. Untrusted text never executes or rewrites code.
Broader news and strategy changes require post-market review, regression tests and
separate performance validation; daily data refresh does not require daily source
rewrites. The cooldown is a paper experiment, not a validated profit improvement.

## Storage and free-budget controls

Use account-wide $0 budgets with usage blocking enabled for Actions and related
metered products. Standard public Linux runners remain the execution profile;
private notification jobs consume the account's included allowance. Do not enable
paid overages, larger runners, paid APIs or an expanded cache allowance.
This repository does not upload artifacts or maintain Actions caches.
Both repositories' Actions retention is configured to 30 days. After a successful
afternoon session the runtime removes only `logs/bot_YYYYMMDD.log` older than 30
days and `reports/news-YYYYMMDD.json` older than 90 days. Trading DB rows, account
bindings, journals, audit reports, backups and private fill issues are preserved.
The runtime clones only the latest encrypted checkpoint to reduce download size.
This does not erase old Git objects: encrypted checkpoint commit history still
grows and needs storage review separately. Never force-rewrite the active state
branch or delete the ledger to reduce storage. Existing Git snapshots can still
contain expired diagnostic files; this is retention of the current runtime copy,
not a promise of historical erasure or unlimited repository storage.

## Tests

The virtual server also rechecks an entry quote after sizing, skips a price rise
above the sizing quote or a lost signal, and uses a tick-rounded LIMIT buy price
no higher than that quote. Sell/stop orders remain unchanged. Existing partial-fill,
timeout cancellation and uncertain-order reconciliation apply; a limit can remain
unfilled and no automatic market-order fallback is introduced. This is execution
price control, not a claim of higher returns.

Private `reports/strategy-review-YYYYMMDD.json` compares actual observations before
and after 2026-12-08 and attributes closed-trade losses/costs. Historical filter
replays retain recorded exit prices/quantities and exclude some recorded entries;
they are not portfolio backtests or independent A/B evidence. The traded-notional
return in that report must not be labeled account return. With no new closed trades,
return is unknown rather than zero. Do not optimize exit thresholds from daily OHLC
paths or full-day volume, which cannot reconstruct intraday information at entry.

The private afternoon audit also reports live-readiness **observation** progress.
The current free-news cloud cohort begins 2026-12-08; older AI-assisted trades are
retained but excluded from that cohort. Initial observation milestones are 8–12
weeks and 100 completed strategy round trips, not a sufficient sample guarantee,
approval score or promised live launch date. The report lists remaining evidence
and leaves live authorization false even after those milestones. Review cohort
boundaries whenever the strategy changes. Daily user reports must distinguish
ledger observations from broker-verified evidence and prior versus current versions.

Install `requirements.txt`, then run `python -m pytest -q`. Tests use synthetic
accounts and simulated brokers. Never attach real ledgers to a public issue or PR.
