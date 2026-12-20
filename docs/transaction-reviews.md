# Transaction reviews

Use `simplifi-review` (or `python -m simplifi.review_cli`) after browser login.
`execute` changes selected transaction fields. Dedicated `relationship-execute`
plans link/unlink transfers or unlink a recurring association. Rule creation uses
the separate rules CLI. Planning and inspection do not change live account data.

## Rolling reviews

Use a rolling directory for routine reviews. Keep fixed reviews for historical
reporting, archived evidence and any outstanding execution journals. The offline
handoff reads one or more non-overlapping fixed periods in one dataset and writes
a new, independent encrypted review. Keep the originals. Never resume an archived
plan against the new directory.

```powershell
simplifi-review rolling-init --source .local/previous --source .local/current --review .local/transaction-review-rolling
simplifi-review summary --review .local/transaction-review-rolling
simplifi-review --timings sync --review .local/transaction-review-rolling
simplifi-review unresolved --review .local/transaction-review-rolling --include-archived
```

Initialization requires no credentials. The end date reflects the latest covered
snapshot. Run sync to fetch newer data. By default the window includes the current
and preceding calendar month, using UTC dates. A longer gap extends the window
back to the last covered date for the catch-up sync. Set a persistent lookback
with `--days 35` at initialization or sync. Restore the default with
`sync --calendar`. Widening triggers a date-based backfill. Omit manual cursor
overrides for rolling sync. Nothing runs in the background.

Rolling deltas send both the modification cursor and the transaction start date.
Only new records dated within the window enter the review. If a future record
appears, the next sync on or after its date rereads the window so the record
can enter even if it was never modified again. Older backdated additions belong
in a historical review. Use periodic `sync --full` to check cached records that
fall outside the server filter, including moved or deleted transactions.

Rolling sync also checks up to 40 aging pending IDs per incremental run, at most
once per ID per UTC day. Checks start at 14 days for ordinary bank and scheduled
pending entries. A failed ID lookup (HTTP 400 or 404) leaves the record in
`missing` until it can be verified. A successful read resets the absence check.

After misses on two different UTC dates, sync checks the register from the oldest
candidate date and verifies a known cleared ID. This extra register read can
increase sync time. Its unrelated rows stay out of the review. If the pending
ID is still absent, sync archives the evidence under `retired/` before removing
the local copy and its automatic flags. The `pending_retired` count reports how
many were archived this run. Explicit decisions, linked transfers, splits,
offsets, investments and verified outcomes are protected. No replacement is
inferred and nothing changes in Simplifi. Fixed reviews retain missing records.

If a previous delta imported older history, run
`simplifi-review compact --trim-rolling --review .local/transaction-review-rolling`.
This optional local repair verifies an encrypted backup before trimming unchanged
historical additions and their automatic flags. It requires evidence of the
original sync window and preserves decisions, recorded outcomes, pending items
and linked counterparts of retained transactions.

The new directory keeps preferences, account context, accepted reimbursement
offsets, explicit deferrals, pending decisions as unresolved notes, and blocked
evidence. Automatic flags outside the window without a decision remain indexed
by source review ID, original finding number and transaction ID. The optional
archived list is a handoff index. Inspect original evidence with `show` in its
source directory. Numbers from the newest review are preserved, and older active
findings get unique numbers with their original reference in evidence. Counts
refer to finding entries and may overlap.

Only new, changed and newly due rows are checked against active peer transactions
during a normal delta. Classification metadata changes can trigger a broader
scan. Use `analyze` after changing preferences. Exact account and normalized payee
matches with a single confirmed category can suggest a category. Explicit
conventions take precedence. Suggestions never authorize updates or new rules.
Check older archives for context on transfers and reimbursements near a boundary.

The rolling original holds immutable snapshot metadata. Retained transaction
originals are stored as first-seen evidence alongside the active state.
Open findings, pending bank records, referenced offsets and blocked evidence
stay available across rotations. Before pruning, the client writes and verifies
an encrypted recovery snapshot under `retired/`. Keep these and the journal
directories private. Archive snapshots use a short filename and a full digest
in the retirement history. A failed sync does not advance the saved cursor.

Use the global `--timings` flag before a command for aggregate elapsed times and
counts on stderr. Timers can overlap. API timings measure read requests, including
any authentication retry. Scoped writes remain sequential. Independent reads can
use up to four workers with separate sessions and coordinated refresh.

## Review recent activity

Run `simplifi-review review --review .local/transaction-review-rolling` for a
read-only sync and a single JSON report. It refreshes the local encrypted
review. Each new, changed or newly due entry in the window appears once, with
its signed amount, current category, transaction-level exclusions, open finding
numbers and any suggested category. Account defaults may differ. The report
includes outstanding finding numbers, blocked counts, rule suggestions and
timings in milliseconds. It contains private data. Keep output out of logs
and source control. Regular `sync` skips reporting and rule reads.

New rolling reviews learn from their source reviews during initialization.
To enrich an older review once, supply each original directory explicitly.
The client checks the dataset, review identity and full handoff digest before
accepting prior evidence. This first run can take longer than a normal sync.

```powershell
simplifi-review review --review .local/transaction-review-rolling --source .local/previous --source .local/current
simplifi-review health --review .local/transaction-review-rolling --journal .local/external-journal
```

The encrypted review keeps compact examples of confirmed classifications and
verified category decisions, keyed by transaction identity. Account, normalized
payee and payment direction anchor the comparison. Matching bank descriptions
and exact decimal amounts narrow the sample. Weekly, fortnightly and monthly
intervals can raise confidence. High confidence requires matching examples on
at least two different dates and supporting detail, or an explicit unambiguous
category convention. Older payee-only hints are marked for review. Configured
payment channels are excluded from learned recommendations.

Two verified corrections on different dates for the same account and exact
bank description can prompt a future-only category rule. The report checks
active matches and learned examples for conflicting classifications and reads
the current rules once if needed. Broad or uncertain overlaps go to `held`.
The sample covers retained history. Check the server preview in the separate
rule creation workflow before approval. Reporting never prepares or executes
a write. A failed rule read stops the report before saving the new cursor.

`health` runs offline and reports aggregate diagnostics without printing
tokens, private paths or transaction values. It checks local token expiry,
cache consistency, referenced encrypted archives and journal checkpoints.
A refreshable token still needs a successful server refresh. This command
does not validate server access. Journal discovery covers the review tree.
Use repeatable `--journal` on either command for external journal directories.
A combined review stops before sync on an incomplete or inconsistent journal.
Investigate the original plan before resuming. Do not resend an uncertain write.

## Start a fixed review

```powershell
simplifi-review download --review .local/review --start 2026-01-01 --end 2026-12-31
simplifi-review summary --review .local/review
simplifi-review inventory --review .local/review
simplifi-review render --review .local/review --output .local/review/report.html
```

Pass `--dataset-id` before the command when multiple datasets exist. Findings flag
same-payee category differences and bank-description discrepancies for review;
neither necessarily indicates an error. Merchant analysis excludes investments
and linked transfers.

Snapshots, decisions and history use Windows-user DPAPI encryption. `inventory`,
`inspect` and `candidates` display financial details. `render` creates readable
HTML without scripts or external resources; keep it under ignored `.local/`.

## Record decisions

Use finding and category IDs from `inventory`. The following synthetic example
sets a group to Restaurants, with a transaction-specific exception:

```powershell
@'
[
  {
    "id": "decision-meals",
    "finding_id": "example-finding-id",
    "transaction_ids": ["example-1", "example-2"],
    "action": "category",
    "category_id": "restaurant-category-id",
    "exceptions": {"example-2": "camping-category-id"},
    "note": "Second payment reimbursed camping"
  }
]
'@ | simplifi-review decide --review .local/review --stdin
```

Alternatively, pass `--decisions .local/decisions.dpapi` for a list saved with
`save_encrypted`. Reuse a decision ID to revise it. Selections and exceptions must
use transaction IDs within the finding; conflicting decisions block preparation.
The library's `resolve_category` accepts category names when unambiguous.

Use `confirm` to verify a correct record without a PUT, or `dismiss` / `unresolved`
for local-only dispositions. These actions accept notes but no category targets.

## Prepare, inspect and execute

```powershell
simplifi-review plan --review .local/review --decision-id decision-meals --plan .local/meal-plan.dpapi
simplifi-review inspect --plan .local/meal-plan.dpapi
simplifi-review execute --review .local/review --plan .local/meal-plan.dpapi --confirm <digest-from-inspect> --journal .local/meal-journal
simplifi-review status --journal .local/meal-journal
```

Omitting `--decision-id` selects all executable decisions (category, transfer,
exclusions, text and confirmation). Dismissed and unresolved dispositions stay
local and do not bind the plan. Explicit selections must be unique executable
decision IDs; unknown or non-executable selections are rejected. Plans
bind the dataset, refreshed originals, exact payloads and decisions to the digest.
Preparation and execution reject changed data; a confirmation also requires the
live record to match the review snapshot.

Category edits support unsplit CASH_FLOW records with a category, the observed
`UNCATEGORIZED/0` classification, or exact generic Transfer `BALANCE_ADJUSTMENT/2`.
Generic Transfer reclassification requires a finite nonzero amount and no link;
it uses the same category decision and plan commands. Exclusions remain unchanged
unless explicitly selected in the decision. Linked transfers and investments are blocked.
Amounts and signs are preserved, with the same pending-record normalization checks
as the single-category writer.

The executor checks the whole batch, saves originals and dispatch intent, and
rechecks each record before its one-use write. It verifies each response by reading
the record back, then reconciles the entire batch at completion or resume. An
external edit to an earlier verified row can therefore be detected after later
writes have occurred. Writes never retry automatically.
Resume the same command after interruption: reads reconcile a dispatched result.
If success cannot be proved, execution stops—even if a crash occurred before the
request was sent. Retain the journal and resolve that outcome before replanning.

Verified results update the encrypted review atomically. A failed local update can
resume without replaying writes. Rerun `render` to refresh the report.

Locks prevent competing executions and decision changes within one review.
There is no confirmed server-side conditional-write contract, so outside edits
between GET and PUT remain possible. Run one process per token cache and avoid
simultaneous website edits to selected records.

## Reimbursement evidence

```powershell
simplifi-review candidates --review .local/review --credit-id example-credit --days-before 45 --days-after 3
```

Candidates use exact decimal amounts within the inclusive window and never select
a match automatically.
Add `"offsets": {"example-credit": "example-expense"}` to a category decision to
record an accepted pairing. Searches exclude accepted expenses; one expense cannot
offset two credits. User-confirmed pairings may have a nonzero amount difference.
Older or unrecorded offsets still require investigation. No transfer links are created.

## Import an existing review

```powershell
simplifi-review import-preview --source .local/legacy-review --start 2026-01-01 --end 2026-12-31
simplifi-review import-legacy --source .local/legacy-review --destination .local/imported-review --start 2026-01-01 --end 2026-12-31 --confirm <import-digest>
simplifi-review render --review .local/imported-review --output .local/imported-review/report.html
```

Import is offline and requires the preview digest and a separate destination.
It retains finding numbers, replacement IDs and original files, copying encrypted
evidence with a hash manifest under `legacy-evidence/`.

Matching saved receipts become historical confirmations, not new write requests.
Missing or conflicting evidence remains flagged. HTML and notes provide context
but cannot establish write success; import does not verify live account state.

Library entry points are `prepare_transaction_plan`, `inspect_transaction_plan`,
`execute_transaction_plan`, and `transaction_plan_status` in
`simplifi.transaction_plans`. Review storage, analysis and rendering live in
`simplifi.reviews`; versioned models are in `simplifi.review_models`.

See [API gaps](api-gaps.md) for unsupported operations.

## Transfer direction and exclusions

Use `action: "transfer"` with explicit `incoming: true` or `false` to classify an
existing eligible cash-flow record as generic Transfer. This preserves magnitude
and sets the selected sign. It does not move money or link/create a counterpart.
Add `exclusions` to a category or Transfer decision to change flags alongside its
classification, or use `action: "exclusions"` for flags alone:

```json
[
  {
    "id": "journal-transfer",
    "finding_id": "example-finding-id",
    "transaction_ids": ["example-journal"],
    "action": "transfer",
    "incoming": true,
    "exclusions": {"isExcludedFromReports": true, "isExcludedFromF2S": true},
    "note": "Existing sale proceeds journaled between accounts"
  }
]
```

`isExcludedFromF2S` controls Spending Plan exclusion. Only explicit booleans are
accepted. Unselected flags and account defaults remain unchanged. A disabled flag
may be omitted in the response; verification accepts missing as false only for
explicitly edited flags, and rejects numeric/string lookalikes. Inspection shows
before/after amounts, classification and both flags. Overlapping decisions must
agree; combine classification and flags into one decision for the same record.

Transfer and flag-only edits additionally accept existing generic Transfer
(`BALANCE_ADJUSTMENT/2`). Flag-only edits allow zero amounts; Transfer direction
requires a finite nonzero amount. All edits reject split, investment, linked-transfer
and deleted records. Use the same plan/inspect/execute/status commands for these
operations. Old category plan wire formats and confirmation digests remain valid.

## Manage a review

```powershell
simplifi-review show --review .local/review --number 7
simplifi-review unresolved --review .local/review
'Confirmed merchant purpose' | simplifi-review confirm --review .local/review --number 7 --transaction-id example-1 --note-stdin --decision-id confirmed-example
'Matching journal evidence' | simplifi-review evidence --review .local/review --number 7 --transaction-id example-1 --note-stdin
simplifi-review refresh --review .local/review --transaction-id example-1
```

`show` includes original/current values, decisions, import issues and attached
evidence. `confirm` records a local disposition without authentication or changing
the live reviewed flag. Use a confirmation plan when live verification is required.
Evidence notes do not prove a write succeeded or resolve missing receipts.
Explanations are read from stdin and saved inside the encrypted review; use
synthetic examples in shell history rather than private notes.

`refresh` performs selected API reads, never writes, preserving the original
snapshot and finding numbers. Changed records return to unresolved, invalidate
selected prepared decisions and current execution outcomes, and retain historical
receipts. Reimbursement decisions depending on changed expenses are invalidated too.
Resolve uncertain execution through its journal before refreshing or revising its
decisions. Refresh does not infer replacement IDs from similar records. Rendering
remains a separate explicit command.

### Import a separate verified operation

Use `receipt-inspect --receipt .local/receipt.dpapi`, then
`receipt-import --review .local/review --receipt .local/receipt.dpapi --number 7 --confirm <receipt-digest>`.
Import performs API reads only. It requires exact dataset/review identity, original
evidence matching the cached record, a valid scoped payload, a verified result,
and a matching live read. Reimporting an identical receipt is idempotent. A stale
or conflicting receipt is rejected without updating the review.

The encrypted input uses `simplifi.review_models.TransactionReceipt`: version 1,
kind `transaction-receipt`, `dataset_id`, `review_id`, `verified_at`, a typed
`TransactionOperation` in `operation`, and the complete read-back record in `result`.
Use `save_encrypted` and `.to_wire()` to save it. Arbitrary legacy response shapes
are not treated as verified receipts. Import records history, updates current state,
confirms the selected finding entry, and resolves matching import issues for that
entry. It never executes the operation contained in the receipt.

## Payee and memo edits

Use `action: "text"` and explicit `text_changes`, or add `text_changes` to a
category, Transfer, or exclusion decision. The same plan/inspect/execute commands
and journal handle text edits. Only unlinked, unsplit cash-flow records are eligible.

```json
[
  {"id": "merchant-fix", "finding_id": "example-finding",
   "transaction_ids": ["example-transaction"], "action": "category",
   "category_id": "dining-category",
   "text_changes": {"payee": "Synthetic Cafe", "memo": "Team dinner"}}
]
```

Omit `memo` to preserve notes. Use `"memo": ""` to explicitly clear them; nulls
and non-string values are rejected. Payees must be nonblank. Editing text does not
create rules or unlink a recurring series. Inspection shows exact text changes.

## Transfer pairs and recurring associations

Relationship plans contain exactly one operation. For linking, explicitly select
two existing unsplit cash-flow records in different accounts, with exact opposite
nonzero amounts and known equal currencies. Both must be unlinked and free of
recurring associations. No counterpart is ever created. Refresh stale selected
review evidence before planning; preparation requires it to match live originals.

```powershell
simplifi-review relationship-plan --review .local/review --action link --transaction-id example-debit --transaction-id example-credit --plan .local/link.dpapi
simplifi-review relationship-inspect --plan .local/link.dpapi
simplifi-review relationship-execute --review .local/review --plan .local/link.dpapi --confirm <digest> --journal .local/link-run
simplifi-review status --journal .local/link-run
```

For unlinking, select the existing reciprocal pair and provide the resulting
classification for **both** records through stdin. Unlinking preserves both
records and their flags even if one counterpart was entered manually:

```powershell
@'
{"example-debit":{"type":"CATEGORY","id":"dining-category"},
 "example-credit":{"type":"UNCATEGORIZED","id":"0"}}
'@ | simplifi-review relationship-plan --review .local/review --action unlink --transaction-id example-debit --transaction-id example-credit --targets-stdin --plan .local/unlink.dpapi
```

Use `relationship-inspect` and `relationship-execute` as above. Targets may be an
assignable category, exact `UNCATEGORIZED/0`, or generic Transfer
(`BALANCE_ADJUSTMENT/2`); account targets cannot silently establish a different link.

To unlink a recurring series from one existing bank transaction:

```powershell
simplifi-review relationship-plan --review .local/review --action unlink_recurring --transaction-id example-transaction --plan .local/series-unlink.dpapi
```

The original `stModelId`, bank identity and all series are bound to the plan.
Scheduled reminders, investments, splits and account-linked transfers are rejected.
Execution verifies association removal, the financial fields, unchanged series and
unrelated records. A unique verified replacement ID updates the review's replacement
map. A missing old ID is never interpreted as failure requiring another write.

Plans, backups and receipts remain encrypted. Execution uses one scoped request,
records dispatch intent, and reconciles through reads. A partial two-record batch,
unexpected new counterpart, ambiguous replacement, changed series, or altered
notes/flags blocks completion. Resume with the same plan/journal; never use a new
plan to bypass an uncertain result. A crash during local projection can resume
without repeating the API request. Findings may then be confirmed using the normal
local review command; successful relationship execution does not implicitly dismiss
other concerns in a finding. Render HTML explicitly afterward.

See [write contracts](write-contracts.md) for static frontend evidence, live-validation
status, and remaining server concurrency limitations.
