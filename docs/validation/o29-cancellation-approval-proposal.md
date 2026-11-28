# O29-only proven-unused accounting proposal

**Status: offline implementation candidate; no accounting operation has run.**
The direct O29-only human decision is retained in the immutable Source
identified below and its exact path/hash are pinned by candidate code. The
existing four-reservation November 23 allowlist and its source pins remain
unchanged. Root must independently review and qualify this candidate before
any live ledger operation.

## Proposed scope

The candidate adds exactly two reservation identities as one paired scope to
the existing `cancel-unused` preview/apply mechanism. It does not change the
historical allowlist, add a generic approval flag, accept caller-selected
authority hashes, or introduce another ledger framework. The single-member
entrypoint rejects both O29 IDs, including forged pair context and
prevalidated dictionaries. The typed pair entrypoint re-reads and verifies the
pinned source and evidence on every call.

The pair must bind both reservation IDs, campaign/stage/entry/attempt/config
identities, the exact qualified source commit and tree, each terminal failed
protection journal hash, each complete lifecycle recovery hash, and all six
provider outcomes. Each provider must prove no expiry registration, no
creation, no transfer, no incurred charge, and no prior release. Proof must
also establish fresh controller quiescence, both campaign locks, complete
sourced cleanup, exact original funding deltas, and retained original rows
and history. Any write, accepted review/approval, creation, transfer, nonzero
or unknown liability, active campaign process/lock, unrecognized or changed
host process, cleanup gap, altered funding, or duplicate release blocks the
pair.

The O29 full `/proc` scan admits a permission-denied working directory only
for the three exact identities and complete ancestry pinned by
`P29/native-protected-cwd-observation-O29-01.json` and
`P29/native-protected-cwd-ancestry-O29-01.json`. It re-reads every identity and
requires the captured boot ID, UID, clock rate, and each original O29 cap
anchor. Any PID/start/hash/ancestry or host-context difference, or any other
unreadable process, keeps the scan inconclusive. The historical four-case
exception and its pins remain unchanged.

## Required genuine authorization source

The code pin references an immutable, human-authored accounting
authorization source that explicitly names only the two O29 reservations and
binds the SHA-256 digests of the paired terminal, recovery, cleanup, provider
outcome, and ledger evidence. The code must verify the source bytes against a
reviewed digest; absent, unknown, malformed, stale, or mismatched source data
must fail closed. A proof-file field, command-line flag, environment variable,
or caller-provided hash alone cannot establish authority. The source is pinned
to the direct human answer and exact immutable digest recorded below.

The authorization may permit restoration only of each reservation's exact
original funding allocation after both pair proofs pass. It must preserve
original ledger rows, source history, retained holds, and external-liability
high-water marks. It cannot assert final zero invoices, release reserves,
change other reservations, or infer provider absence from missing inventory.
Preview remains read-only. Apply runs two existing durable per-member ledger
transactions in fixed pair order under the normal campaign and ledger locks.
Each restores only that member's original funding delta and retains the
original row and event history. After the first commit, admission blocks all
new reservations until both exact cancellation events and rows are present and
consistent. If member two fails, member one remains durably closed; the result
names the completed and pending member, and the same exact pair request can be
retried safely. Stable event identity prevents duplicate restoration. If a
write result is uncertain, inspect the ledger and retry only the same pinned
pair request. Root retains ownership of any actual preview or application.

## Financial bounds retained

The approved whole-thesis and cumulative personal-cash ceiling remains EUR
700. The batch cap remains EUR 16, the parent cap EUR 8, and new reserve
release remains zero. The O29 modeled current liability is EUR 694.99. The
EUR 710.13 figure is the separate no-cancellation plus fully new batch case
(EUR 694.99 + EUR 15.14), not the cancellation-and-reuse counterfactual. None
of these modeled values establishes actual charges, unused allocations, or
eligibility to restore funding. No CAL, DAY, or WEEK scope is included.

## Reuse restored funding in a later identical case

The production cancellation path restores each exact original
`funding_moves` amount into `funding_remaining`. `check_shared_finances` omits
the `cancelled_unused` row from prior gross commitments, but includes the
restored balance in its future-funding term. Thus the modeled total changes by
the removed reservation exposure minus the EUR value of restored USD funding;
omitting the reservation's gross line alone does not establish available
ceiling headroom. For the currently reported EUR 694.99 modeled cash plus EUR
15.14 retained amount, the fully new-batch scenario is EUR 710.13, EUR 10.13
above the approved ceiling. It must remain separate from the cancellation and
reuse counterfactual. Root's read-only calculator run against the pinned
closed979 ledger and closeout found EUR 694.96 after hypothetical
cancellation/restoration and EUR 694.99 after the identical successor.

The bounded offline operator-helper adaptation is per-bucket,
deficit-only replenishment. Let `R[b]` be exact current ledger remainder after
reconciliation, `C[b]` be unchanged net historical commitments, and `N[b]`
be the candidate envelope requirement. Construct a reviewed source total as
`C[b] + R[b] + max(N[b] - R[b], 0)`. Reconcile through the existing ledger
boundary, then verify the resulting remainder is at least `N[b]` before
preflight. Do not add the full candidate template to the reconstructed source
total when restored balances already cover it. Preserve original source totals
and source history; any genuine new shortfall must be a separately reviewed,
source-backed addition within existing authority. This adaptation is confined
to the credential-free reduced-operator test helper and has focused synthetic
coverage; it does not change production admission or the ledger.

Root ran the calculator against the original immutable inputs
`P29/budget-ledger-O29-closed-979.snapshot.json` (SHA-256
`855925002c4d2507a136df5c1ff9732e3501513c28b029211b4c015163274b3c`) and
`P29/O29-CLEANUP-CLOSED-01.json` (SHA-256
`f4a2edfadf6fba9b20846b26bf99d7427147cbba1111848206f4ec33aabb0820`). Its
retained conditional analysis is
`P29/conditional-unused-accounting-and-identical-reuse-preview-O29-01.json`
(SHA-256 `c722fbb18eb5982b24ee9c883b1c27ec306a5823c6e02bc694a595e8a502881f`).
The calculator's
read-only output reported exact hypothetical restoration of USD
`11.628330266525296171428572` from `primary` and USD
`3.488499079957588851428572` from `uncertainty`. Current unreserved remainder
was USD `0.0017460021205574285714195` primary and
`0.0095138006361672285714201` uncertainty. The identical successor had zero
shortfall in every bucket. All authority/mutation indicators were false. This
is arithmetic from immutable evidence only; it does not establish cancellation
eligibility or authorization.

For mechanism evidence only, a TEMP-only production-path preview used the
existing synthetic one-reservation fixture with its full funding balance. The
EUR 0.50 gross hold and USD 0.50 restored allocation used fixture 1:1 FX. Before
preview, remaining funding was USD 147.32 and modeled exposure EUR 147.82; the
production `BudgetLedger` preview showed USD 0.50 restorable. After a
TEMP-only synthetic apply, remaining funding was USD 147.82 and exposure
remained EUR 147.82. Production `check_shared_finances` passed before and after.
This demonstrates the offsetting treatment for this fixture, not the O29
totals or eligibility.

## Read-only calculator

The isolated calculator is
`/private/tmp/cnb-o29-proposal/scripts/o29_financial_preview.py`. It pins the
closed979 and closeout SHA-256 values, exact O29 reservation IDs, and the
closeout's exact stage, source commit, and source tree. It also checks the
closeout's two row-level cleanup states against the ledger rows. It reads both
JSON files and prints to stdout only. From
`/private/tmp/cnb-o29-proposal`, set the two file paths to Root's original
read-only P29 files and run:

```sh
O29_LEDGER=/absolute/path/to/P29/budget-ledger-O29-closed-979.snapshot.json
O29_CLOSEOUT=/absolute/path/to/P29/O29-CLEANUP-CLOSED-01.json
PYTHONPATH=src:. /Users/katya/Desktop/University/Masters/cloud-network-benchmark/.venv/bin/python \
  scripts/o29_financial_preview.py --ledger "$O29_LEDGER" --closeout "$O29_CLOSEOUT"
```

The report separates current funding, exact hypothetical restoration,
post-restoration exposure, and exposure after the next identical candidate is
reserved. The candidate requirement is derived from the pair's original
source-bound provider envelopes; a changed quote or candidate must be reviewed
separately. The calculator does not call `validate_stored_commitment`, which
would read referenced private approval sources; exact closed979 and closeout
byte pins constrain this arithmetic view. No calculation result authorizes
accounting cancellation or new work.

With this unchanged identical candidate, the pinned rows show zero shortfall
in every bucket, and reserving it returns gross-plus-funding exposure to EUR
694.99. This is the cancellation-and-reuse scenario. The separate EUR 710.13
fully new-batch scenario remains distinct. The calculator does not infer any
new paid-work authorization from either scenario.

## Accounting decision and operation boundary

The user has authorized accounting cancellation and reuse of only these two
exact O29 allocations under the immutable, human-authored, pair-bound
accounting Source. It does not change the EUR 700
ceiling, EUR 16 batch cap, EUR 8 parent cap, zero-new-reserve rule, or approve
a run card or another experiment. The genuine direct answer is now pinned by
the candidate, but the pin does not execute cancellation. Native quiescence and
campaign-lock freshness must be re-established at any future Root-owned
preview or application, and all pair gates must still pass. The historical
four-ID path remains unchanged; no operational ledger was modified here.

This is an offline implementation candidate only. It does not alter a ledger,
apply the authorized O29 accounting treatment, release a hold, authorize
provider activity, or claim fresh terminal/controller qualification by this
chat.
