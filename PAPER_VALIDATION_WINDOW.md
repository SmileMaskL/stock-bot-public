# Approval-scoped domestic paper validation

This feature is disabled by default. Shipping the code, passing its tests, or
setting a target readiness score does not authorize a restart or a trade.
It cannot authorize a real account. The deployment candidate excludes the
paper validation engine and loader and rejects a request to enable them.

## Reviewed limits

- Three explicitly approved consecutive trading dates, without automatic renewal.
- At most three BUY intents in the window and one per date. Rejected and uncertain
  intents consume the allowance. A retry of the same journaled intent is not a new intent.
- One instrument at a time; funded entry exposure including the 0.6% purchase
  reserve is capped at the minimum of 0.5% of initial equity, 0.5% of observed
  equity, KRW 50,000, and the remaining planned loss budget.
- Window initial equity, window high-water equity, and daily opening equity are
  separate from the historical account peak. A 0.07% loss trigger implements a
  planning reserve against the 0.10% loss-management target. Neither is a
  guaranteed loss ceiling.
- The existing 2% price-stop and 1.5% round-trip conservative cost assumptions
  remain assumptions, not confirmed broker rates or a profit forecast.
- LIMIT buys only, inside existing intraday trading/entry rules. News, disclosure,
  strategy, market, reconciliation and order identity gates remain required.
- Fresh two-sided KRX prices are required; there is no fallback that turns the
  last trade price into a bid and ask. Server-time and request-age checks reject
  observations older than five seconds, crossed quotes and excessive spreads.
- The price-time field is HHMMSS, not a separately attested market date. It is
  joined to the current Korean request date and never presented as independent
  date verification. Unsupported/missing data blocks the entry.

## Approval and activation are separate from implementation

The virtual server leaves `PAPER_VALIDATION_ENABLED` unset/false and
`PAPER_VALIDATION_APPROVAL_ID` unset unless the operator has a separate explicit
paper-resumption approval. No production approval document is included here.
Enabling only one switch is insufficient.

The private encrypted state would need `reports/paper-validation-approval.json`.
Its exact fields are defined in `paper_validation.APPROVAL_FIELDS`: schema,
approved flag, unique approval identity, virtual mode, account scope, exact source
commit, effective configuration digest, approval time, three dates, starting
equity, and original historical peak and halt evidence. Duplicate JSON keys,
nonfinite values, wrong identities and changed source/configuration are rejected.
There is no automatic approval generator, reset, renewal or live-mode escape.

Before a future activation, independently reconcile the broker and ledger to a
flat account with no unresolved orders, confirm the single GitHub trading owner,
local-host disable markers, report/alert path, exact source, and fresh account
equity. Then review the concrete dates, source and added risk with the user.
The old historical drawdown remains visible; starting a separate paper window
does not make the former historical 0.5% goal satisfied again.

## Journal and failure behavior

The engine appends approval-scoped records to `meta` under
`paper_validation:v1:<approval_id>:`. It does not erase or rebase historical
peak/halt keys, daily kill records, orders, executions or old competition results.
Reservations and final dispatch evidence commit before the broker call. Database
or commit uncertainty stops the bot for reconciliation rather than declaring an
order definitely rejected or releasing ownership after a normal completion.

Entry eligibility and permission to manage existing positions are separate.
Normal holdings and an already placed order do not force an immediate round trip
merely because the daily entry allowance is used. Loss, expiry, revocation and
unverified safety state block new entries; existing cancel/exit/reconciliation
paths remain. Unknown orders are never rewritten as cancelled or unfilled.

Presence of `paper_validation_revoked:<approval_id>` is a revocation signal,
regardless of its value. The halt is persistent for that window; deleting the
signal is not permission to resume. Configuration switches are process-start
inputs, not an instant remote kill switch for an already running process.

## Evidence limits

Synthetic tests prove specific handling of the tested inputs, not profitability,
actual broker order acceptance, actual fee/tax matching, or a readiness score.
Three limited paper entries cannot establish independent strategy profitability.
Missing original costs remain missing and are not filled with these assumptions.
Current deployment, initialization, observation, order acceptance and fills must
be verified separately in the private report.

Official quote reference:
[KIS asking-price example, including demo branch](https://github.com/koreainvestment/open-trading-api/blob/main/examples_llm/domestic_stock/inquire_asking_price_exp_ccn/inquire_asking_price_exp_ccn.py).

## Registering a user-approved window

`paper-approval.yml` is manual-only (workflow_dispatch) and shares the trading
workflow's single-owner concurrency group. `paper_validation_register.py`:

- requires the typed phrase `APPROVE-PAPER-ONLY`, an approval id and three dates;
- requires control state owned by GitHub, not dirty, no active run, and session
  authorization covering the last date;
- reads the ledger read-only: account scope, `capital_peak_v1` and
  `capital_drawdown_halt_v1` are copied verbatim; no unresolved orders, no stored
  positions, a balance row from the same KST day with zero holdings;
- pins `GITHUB_SHA` and the effective configuration digest;
- proves acceptance by running the production `configure` loader against a
  disposable copy of the ledger, then writes the approval with exclusive create
  (never overwrite) and publishes by fast-forward push only.

It never contacts the broker, never orders, never sets `PAPER_VALIDATION_*`
variables and refuses to run when the activation switch is already on. The
ledger checks are stored evidence, not a live broker reconciliation; the
runtime still syncs and observes the broker balance before any entry. Any
later commit to `main` changes the source commit and invalidates the approval
(fail closed: no paper-window entries).
