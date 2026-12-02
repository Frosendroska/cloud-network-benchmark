# Tasks: DAY Frozen Draft and Activation on the Reviewed CAL Base

## Phase 1: Setup
- [X] T001 Inspect the current reviewed CAL base's draft, stage preparation, activation, source-bound finance, and usable-evidence policy consumers.

## Phase 2: User Story 1
- [X] T002 [US1] Extend frozen-batch validation for exactly one DAY entry and three unique provider run IDs in `src/cloud_network_benchmark/campaign_draft.py`.
- [X] T003 [US1] Add DAY-only draft routing, `diagnostic-day-v1` identity, activation support, and exact typed card cardinality checks while preserving the current CAL activation and finance path in `src/cloud_network_benchmark/campaign.py` and `src/cloud_network_benchmark/campaign_inputs.py`.
- [X] T004 [US1] Add synthetic production DAY generation-to-typed-financial-preflight-to-real-disposable-ledger-to-fake-dispatch coverage using the existing usable-evidence consumer without changing its policy in `tests/unit/test_campaign_draft.py` and `tests/integration/test_campaign_admission.py`.

## Phase 3: Polish

## Phase 4: Joined F11 Timing and Post-Reserve Validation

## Phase 5: Explicit DAY 26-Hour Lifetime Profile (Scope Amendment)

- [X] T007 Record the dated, opt-in-only lifetime amendment in the existing spec and plan; retain the earlier default-cap delivery history and explicitly separate software implementation authorization from live-run or spending authority.
- [X] T008 Add focused contract tests in `tests/contract/test_day_bounded_lifetime.py` for `diagnostic_day_26h_v1`: exact EXP-001 DAY three-provider scope, fixed 93,600-second cap and vector, generated schema parity, required schedule, profile/provider registration bound, invalid profile mutations, and unchanged unprofiled DAY 87,600-second default. Tests are authored; focused execution is recorded under T012.
- [X] T009 Add the finite profile vector and producer/source-price binding in `src/cloud_network_benchmark/validation_profiles.py` and `src/cloud_network_benchmark/campaign_inputs.py`, including opt-in DAY config/runtime propagation, profile-aware schedule/credential horizon, and profile-selected DAY cost envelope. Keep the existing DAY config and other profile pricing scopes unchanged.
- [X] T010 Extend typed admission/config/deployment/reservation/Azure constraints and generated schemas to accept the exact DAY profile scope, cap and fixed vector. Reuse `lifecycle_runtime.py`'s existing generic fixed-profile validator through the new exact `PROFILE_SPECS` row; no runtime behavior change was needed. Keep DAY scheduling, provider expiry leads, 60-second coordination reserve, 300-second provider-registration timeout, source identity and cleanup controls enforced.
- [X] T011 Extend `tests/integration/test_campaign_admission.py` with the joined synthetic DAY generation→activation→exact preflight→actual reservation→moving-clock first-boundary profile case and preserve an unprofiled legacy case. Cover sufficient and insufficient remaining time, full cleanup reserve and no provider calls; do not claim retrieval/storage qualification or financial authorization. Focused execution is recorded under T012.


## Phase 6: Source-Bound DAY Finance and Shared History (Scope Amendment, 30 November 2026)

- [x] T013 [US1] Extend FinancialAuthorization with mutually exclusive DAY directive, ceiling-lineage, operator-finalized scope and frozen-history sources; validate the direct message's stable underlying identity and the exact derived case, while keeping O32 ceiling-only and generic/CAL/WEEK behavior unchanged.
- [x] T014 [US1] Extend the existing DAY finance proposal and frozen activation path in campaign_inputs.py to carry exact direct-instruction, ceiling and operator-scope fields from draft through the generated typed card and activation preflight.
- [x] T015 [US1] Add a DAY-specific BudgetLedger.reconcile_cost_source path that consumes the actual generated plan/request, reuses existing locked USD bucket arithmetic, admits only the positive source-bound shortfall, preserves all prior funding/holds/unknown bills, counts archive once, rejects duplicate grant use, and recognizes exact replay idempotently.
- [x] T016 [US1] Add a DAY-only frozen-history validator under the existing shared ledger lock. Require the unchanged prefix; permit only the exact cost-source append and the same card's one reservation; allow own-reservation revalidation while rejecting changed, foreign, stale or second-DAY history. Do not enable or alter WEEK authority.
- [x] T017 [US1] Add one joined synthetic nonauthorizing regression from production DAY draft proposal through generated typed card, real authority/cost/funding validation and reconciliation, frozen activation, actual disposable-ledger reservation, durable recovery, moving-clock first boundary and real financial revalidation before a fake provider boundary. Cover required missing-source, O32-only, CAL reuse, tamper, duplicate-grant, over-case/project/cash and insufficient-time denials.
- [x] T018 Run the affected finance, DAY draft, activation and moving-clock tests sequentially on the network-disabled Halle environment; preserve the log/JUnit externally and record exact head, commands, and any remaining source-dependent or live qualification gaps.



## Phase 7: DAY Automatic Saved-Plan and Independent Peer Lifecycle (Scope Amendment, 30 November 2026)

- [X] T019 Record the opt-in-only automatic-plan and independent-peer amendment. Keep manual review available for unprofiled DAY and preserve CAL/acceptance semantics.
- [X] T020 Reuse the strict six-root CAL saved-plan checker for exact diagnostic_day_26h_v1 DAY entry, binding genuine direct DAY source, one EXP-001 parent, three provider runs, six VMs, 93,600-second config, frozen runtime/config/schedule, implementation source, state roots, provider identities, variable sets, expiry leads and exact create-only plan decisions. Keep machine authority outside the frozen runtime hash.
- [X] T021 Propagate only the source-bound DAY opt-in through existing draft, activation, campaign supervisor, lifecycle CLI/provider and shared plan-checker hooks. Enable existing three-participant independent-ready measurement and provider-local close/archive/readback paths only for the exact DAY profile. Preserve 86,400 measured TCP seconds, Sockperf chunk bound, original cap/cleanup/provider leads and no manual/chat fallback for this opt-in.
- [X] T022 Add a credential-free production CLI joined regression from frozen DAY draft through activation, actual six Terraform saved-plan decisions and real reservation/recovery/first boundary, with fake provider/transport/native execution only. Prove a post-plan peer failure retains truthful partial evidence while healthy peers continue and independently archive/restore; exact plan tamper must fail at the intended checker.
- [X] T023 Regenerate canonical schemas only if runtime contract fields require it, then run affected network-disabled synthetic selectors sequentially. Record qualified CAL dependency SHA and preserve prior 63-test finance evidence.



## Phase 8: DAY checkpointed 27-hour profile (scope amendment, 30 November 2026)

- [ ] T024 Add the exact `diagnostic_day_27h_v1` allowance/cap profile and strict admission, frozen-runtime, saved-plan, provider and source-bound authority support; preserve 26-hour and legacy profiles.
- [ ] T025 Port the existing bounded DAY checkpoint publication/replay code and wire exact runtime settings from the public frozen draft/activation producer to the existing F03 callback. Persist the 110-attempt ceiling per provider; retain closed Sockperf chunks, complete receiver JSONL deltas, source offsets/hashes, atomic private publication, failure continuation and prior prefixes.
- [ ] T026 Bind a separate typed numeric-agreement Source only to the 27-hour/€90 DAY scope. Validate exact captured user message identity, reply timestamp, raw text hash, agreed four-stream/86,400/97,200/900-second terms, current priced case and all existing shared-finance caps. Keep the 26-hour/€85 path unchanged; do not create cards/funding/reservations.
- [ ] T027 Add one joined network-disabled production CLI draft/activation/runtime callback test with an isolated short workload and moving clock; publish an off-guest prefix, inject source loss/partial write, reconstruct the verified earlier prefix, and prove workload completion plus unchanged final archive boundary. Retain healthy-peer behavior and actual validators; fake only provider/SSH/native execution boundaries.


## Phase 9: DAY27 Guest Free-Space Preflight (Scope Amendment, 30 November 2026)

- [X] T029 [US1] Permit only the exact DAY27 storage review to mark guest free bytes pending until boot, validate the exact floor formula and bind the floor/timeout into generated runtime; preserve measured review for every other profile.
- [X] T030 [US1] Run the existing authenticated SSH command boundary for vm_a and vm_b after preparation and before F03, enforce the floor, and persist command/result/timestamp/role evidence in the existing recovery record; fail closed without changing cleanup or peer isolation.
- [X] T031 [US1] Extend the existing joined production CLI test with two command-bound role samples and assert durable recovery evidence; add malformed, failed and insufficient output cases; regenerate/check schemas and run focused selectors.
- Evidence: the joined source-loss case uses the real generated runtime and SSH boundary and retains both role commands, timestamps and available bytes in lifecycle-recovery.json. The joined case verifies a first checkpoint while F03 is running, then source loss and prefix recovery; separate focused checkpoint transport selectors cover interrupted/short-copy rejection and preservation of the earlier atomic prefix. Synthetic-only combined verification on this source: day-guest-free-05.xml had 2 passed (joined CLI plus malformed/low-space tests, audit blocked attempts empty). The final clean-commit combined run is recorded in the external qualification dossier; no provider behavior is established.


## Phase 10: DAY Cumulative Funding Guard and Capsule-Bounded Progress Evidence (30 November 2026)

- [X] T032 Preserve the unchanged USD 300 total, USD 250 working and USD 50 protected limits while allowing only the exact source-validated DAY proposal/card context through the legacy cumulative-funding guard. Keep DAY reconciliation to its positive source-bound case shortfall; preserve history and existing O3/CAL paths.
- [X] T034 Extend the existing joined production DAY test with synthetic retained funding above USD 300 and a closed history prefix, plus generic/modified-cap negatives; assert successful DAY full-poll evidence is compact and hash/length-bound. Run only affected guard, joined DAY, CAL regression and schema/diff checks; record exact source/logs without replacing q01 evidence.

- Final reserve-guard repair evidence (30 November 2026): exact joined DAY27 path asserts the synthetic retained commitment $847.3793578483842904453333333, remaining $66.81009571526429044533333333, rounded request $66.8102, primary $51.39238131943406957333333333, uncertainty $15.417714395830220872, and explicit zero tax. It passes source-valid DAY recognition and rejects altered grant, foreign scope, changed binding/history, expired authority and generic legacy use. The 17-selector network-disabled Halle run passed; final clean-commit command and hashes are recorded in the external qualification dossier.
