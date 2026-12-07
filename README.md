# Domestic paper trading validation

This source-only repository validates a domestic paper trading application.
It does not support real-money orders through GitHub Actions.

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

## Tests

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

Install `requirements.txt`, then run `python -m pytest -q`. Tests use synthetic
accounts and simulated brokers. Never attach real ledgers to a public issue or PR.
