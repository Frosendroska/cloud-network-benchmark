# Feature Specification: DAY Frozen Draft and Activation

**Feature Branch**: `codex/day-bounded-lifetime-26h`
**Created**: 2026-11-30
**Status**: Draft
**Input**: Add one source-bound DAY draft and activation route using existing campaign machinery.

## Scope Amendment: Opt-In DAY 26-Hour Lifetime

**Added 30 November 2026 after reviewing the measured CAL setup and safety allowance.** This amendment applies only when the DAY operator explicitly selects `diagnostic_day_26h_v1` in source-bound stage settings. It does not change the original DAY configuration or manifests: unprofiled DAY remains at its registered 87,600-second cap, and every other mode and profile retains its existing cap and behavior.

The new finite profile is restricted to the registered `EXP-001` standard `diagnostic_day` S1 configuration (`exp-001-day`) across AWS, Azure and GCP in `same_zone`. It fixes the cap at 93,600 seconds; registration 900, provisioning 900, readiness 600, stabilization 60, measurement 86,430, measurement shutdown 15, retrieval 1,800, cleanup 660, provider leads AWS 360/Azure 120/GCP 30, and a 60-second coordination reserve. The full admitted amount including the longest provider lead and reserve is 91,785 seconds, leaving 1,815 seconds to expiry. Provider registration command timeout remains 300 seconds and is separate from the 900-second workflow registration allowance.

The measurement allowance covers the current 86,407-second DAY protocol minimum plus the 15-second shutdown allowance and eight seconds of headroom. The actual retained TCP measurement remains exactly 86,400 uninterrupted seconds. The 1,800-second retrieval allowance is a conditional ceiling only: CAL-measured raw/compressed byte rates and end-to-end transfer, readback, archive and cleanup evidence must prove the complete DAY package fits before profile activation. This amendment authorizes implementation and qualification of the opt-in software profile only; it is not approval to launch a 26-hour run or spend money. It adds no paid authorization, budget ceiling, lifetime mutation to historical records, checkpoint behavior, or provider/native qualification.

## User Scenarios & Testing

### User Story 1 - Freeze and activate one DAY (Priority: P1)

As the DAY operator, I can prepare one reviewable diagnostic-day binding and later activate that same binding after the existing evidence and paid authorization gates pass.

**Why this priority**: The supported one-shot start path generates new identities, so it cannot satisfy a human authorization bound to identities reviewed earlier.

**Independent Test**: Use synthetic source files and no-call fakes to generate a DAY draft through production `prepare_stage`, confirm exact stable identity/source hashes, validate typed synthetic authority against the frozen IDs, and exercise existing activation/preflight with fake dispatch.

**Acceptance Scenarios**:

1. **Given** a DAY plan with reviewed settings, **When** the operator requests a draft, **Then** the production preparer freezes one DAY entry with three unique AWS/Azure/GCP child IDs and writes a non-executable `diagnostic-day-v1` draft.
2. **Given** a frozen DAY draft, **When** activation is attempted, **Then** frozen source and settings hashes and the exact typed financial authorization are checked before approval files or READY state are published, and activation reuses the existing IDs and runtime.
3. **Given** missing or mismatched DAY authorization or required gates, **When** activation is attempted, **Then** it remains blocked without dispatch.
4. **Given** a valid synthetic DAY authorization, **When** the actual F11 reservation and saved recovery initialize, **Then** moving UTC and monotonic clocks by five seconds still reaches the injected no-call plan boundary and the actual creation claim revalidates the open DAY reservation successfully.
5. **Given** the same complete DAY allowance but only five seconds remain before the original provider trigger, **When** the registration-stage fit is rechecked, **Then** F11 returns `workflow_time_insufficient` before the injected command boundary, preserving the original cleanup reserve.

## Requirements

### Functional Requirements

- **FR-001**: Draft generation MUST accept exactly one DAY stage, one DAY entry and exactly three unique provider child run IDs for AWS, Azure and GCP.
- **FR-002**: DAY drafts MUST use batch id `diagnostic-day-v1` and bind plan, settings, source, config, runtime, cost and manifest files through existing draft integrity machinery.
- **FR-003**: Activation MUST use the frozen prepared stage without regenerating its identities, configs or runtime.
- **FR-004**: DAY activation MUST require a typed `FinancialAuthorization` matching the frozen stage ID, batch ID, ledger scope, campaign ID, and all three provider run IDs; existing source-bound financial preflight MUST complete before evidence publication.
- **FR-005**: Existing `common_n`, `diagnostic_day_authorized`, `size_export_review`, `paid_acceptance`, quota, F10 and other applicable DAY gates MUST remain required.
- **FR-006**: DAY MUST NOT inherit acceptance-plan authority. Existing acceptance and calibration behavior MUST remain unchanged, including the CAL usable-evidence policy and its actual acceptance-review consumer. The existing one-shot start path remains unchanged.
- **FR-007**: Tests MUST use synthetic-only evidence and fake dispatch; they MUST NOT claim provider, native transfer, or paid qualification.
- **FR-008**: The joined regression MUST traverse the production DAY draft/financial preflight, actual `BudgetLedger.reserve`, durable saved recovery initialization, actual `claim_creation` revalidation and stage-fit checks using a moving UTC/monotonic clock and an injected no-call runner. It MUST preserve the complete remaining allowance and cleanup reserve, and distinguish a passing five-second delay from a zero-request insufficient-time denial.
- **FR-009**: Only explicit `diagnostic_day_26h_v1` selection may use the 93,600-second cap. It MUST be restricted to standard `EXP-001`, config `exp-001-day`, `diagnostic_day`, `same_zone`, and exactly AWS, Azure and GCP. Unprofiled DAY MUST retain the 87,600-second cap and all other mode caps MUST remain unchanged.
- **FR-010**: The profile MUST bind the exact registered allowance vector, 60-second coordination reserve, 300-second provider-registration timeout, and AWS/Azure/GCP expiry leads to the generated config, runtime, price-source profile record, reservation request, and typed exact authorization. The profile MUST continue to require the DAY schedule, common N and all existing approval gates. It MUST preserve the hard-budget and protected-buffer limits and MUST NOT grant or imply financial authority.
- **FR-011**: The profile MUST retain 86,400 measured TCP seconds and the existing native protocol. Its measurement allowance MUST cover the existing 86,407-second protocol minimum plus shutdown grace. Its 1,800-second retrieval ceiling MUST remain conditional on externally measured CAL transfer/readback evidence and MUST NOT be treated as qualified by synthetic tests.
- **FR-012**: The joined synthetic regression MUST cover profile generation through activation, exact finance preflight, actual reservation and first moving-clock claim boundary for both sufficient and insufficient time. It MUST assert the same provider leads, unchanged cleanup reserve, profile-specific 93,600-second cap, schedule presence, and zero fake requests on the insufficient-time case; a separate unprofiled case MUST prove the legacy 87,600-second path remains unchanged.

## Key Entities

- **Frozen DAY draft**: A hash-bound bundle containing one production prepared DAY stage, its plan/settings and input file digests, and the pending gate list.
- **Financial authorization**: Existing typed approval record that identifies the exact frozen campaign and child runs, stage/batch/ledger scope, ceilings and valid interval.

## Success Criteria

- **SC-001**: A production-prepared DAY can be drafted and reloaded with identical stage ID, campaign ID, three child IDs and source hashes.
- **SC-002**: Synthetic exact authority is accepted by the DAY-specific binding checks; changed stage/batch/scope/campaign/run identity is rejected.
- **SC-003**: Existing activation calls preflight before publishing READY state, and a fake dispatch observes the same frozen identities.
- **SC-004**: Relevant existing acceptance and calibration tests pass unchanged.
- **SC-005**: On the frozen reviewed CAL source, the joined DAY regression demonstrates that its own newly reserved open liability passes real financial revalidation after five seconds, all three synthetic claims are admitted, and an insufficient original-trigger remainder blocks before any injected command request.
- **SC-006**: The new profile is accepted only for the exact registered DAY scope, generates a 93,600-second cap with a required schedule, and binds its complete fixed allowance and provider leads into the priced source and runtime. Unprofiled DAY still resolves to 87,600 seconds.
- **SC-007**: The generated campaign and reservation JSON Schemas accept the exact opt-in profile binding and reject a missing profile, changed cap, altered vector, or wrong mode/scope. Runtime validation accepts only its exact profile allowance and 300-second provider-registration timeout.
- **SC-008**: The joined profile case passes and fails at the actual moving-clock boundary according to remaining allowance while preserving the full 660-second cleanup reserve and 60-second coordination reserve; the legacy joined case retains its original cap and timing behavior.

## Assumptions

- Existing `prepare_stage`, frozen-draft integrity checks, activation, approval generation and financial preflight remain authoritative.
- The reviewed CAL source's current common-N recommendation reader and usable-evidence acceptance review remain authoritative; this feature does not replace or broaden either policy.
- DAY gates remain human-evidence-dependent. The only new lifetime is the explicitly selected, source-bound profile above; no plan authority, monetary ceiling, provider-expiry lead or cleanup policy is introduced or weakened.
- Provider and native qualification occur in a separate authorized stage.


## Scope Amendment: Source-Bound DAY Finance and Shared History (30 November 2026)

This amendment adds only the explicitly delegated single standard DAY financial path. The direct human DAY instruction and standing EUR 1,000 total/personal-cash source remain separate: the former permits one DAY; the latter is a ceiling only. O32 is validated only as the existing EUR 1,000 ceiling lineage and never treated as DAY permission. The existing CAL EUR9.44 authority, generic EUR300 route, and S1/S3-only financial sources retain their scope.

A source-bound operator-finalized scope must bind the one frozen DAY entry, exact source/config/stage/run IDs, diagnostic_day_26h_v1, complete priced costs and FX, transfer/archive amounts counted once, valid window, and a complete derived case no greater than EUR85. EUR85 is a derived software bound, not a literal human quote. The source-bound case must fit the existing total and personal-cash ceiling with protected allocation zero, preserve every existing hold and unknown bill, and admit only the actual positive USD bucket shortfall. It creates no new reserve or funding authority.

Frozen shared history is checked under the existing ledger lock. An exact append for this cost source and one reservation under this grant may be admitted; changed/foreign history and another original DAY under the same grant must reject. The own open reservation must pass real post-reserve revalidation. Generic EUR300, CAL, WEEK, source freshness anchors and cleanup protections remain unchanged.

The regression must use synthetic, explicitly nonauthorizing evidence through production DAY draft proposal/card binding, actual cost/funding validators and reconcile_cost_source, frozen activation preflight, real disposable-ledger reserve and recovery initialization, moving-clock first claim/plan boundary, and actual own-financial revalidation. Include fail-closed cases for missing or malformed instruction, O32-only authority, CAL-card reuse, scope/cost/source/history tampering, duplicate grant use, over-case/project/cash ceilings, and insufficient remaining time. This amendment does not establish current actual cost, post-CAL history, quota, storage/retrieval fit, launch readiness, or paid authority.


## Phase 8: DAY 27-hour checkpointed profile (30 November 2026)

This opt-in amendment keeps `diagnostic_day_26h_v1`, the unprofiled 87,600-second DAY, and all other modes unchanged. `diagnostic_day_27h_v1` is a separate exact EXP-001 `exp-001-day` same-zone AWS/Azure/GCP profile with a 97,200-second workflow cap. It retains 86,400 measured TCP seconds, 300-second maximum Sockperf chunks, the existing provider expiry leads and cleanup reserve, and a 5,400-second retrieval ceiling. It is available only with source-bound checkpoint settings and the current exact DAY numerical agreement; it does not authorize dispatch by itself.

Off-VM checkpoints use a 900-second cadence and the existing bounded source acquisition/publication path. Each attempt may publish at most 128 MiB and read at most 2 GiB of guest source; transfer must fit within 90 seconds and the original cleanup deadline. The complete invocation is limited to 110 durable attempts per provider. The configured average-I/O rejection bound is measured and source-bound; it is checked after copying and is not a throttle. Each checkpoint atomically publishes immutable files and a hash/offset manifest in private per-run Halle scratch. Sockperf chunks are copied only after closed; iperf receiver JSONL contributes only complete-line deltas, with the prior cumulative prefix reread to verify its hash. Source loss or a partial new write cannot invalidate an earlier verified prefix. A failed checkpoint is recorded and does not interrupt the measured DAY workload. The normal final GCS archive, generation/checksum verification, replay, cleanup and absence checks remain mandatory.

The human agreed to one four-stream AWS/Azure/GCP DAY with 86,400 measured seconds, a 97,200-second workflow cap, verified 900-second off-VM checkpoints, and a €90 all-in personal-cash case limit; expected cost at agreement was €34.96. The agreement source is a separate exact source-bound field from the earlier DAY instruction. It must bind the actual reply timestamp and source, exact profile/checkpoint terms, current priced case, and the final immutable runtime. This amendment and synthetic tests do not create a card, funding, reservation, or dispatch authority.

**FR-010**: The new DAY profile MUST reject missing or altered checkpoint terms, invalid private destination, excessive attempt/source/payload/time bounds, and any use outside the exact registered DAY scope. Checkpoint callback failure MUST be recorded without aborting F03; verified checkpoint predecessors MUST remain recoverable. The final archive path MUST remain intact.


## Scope Amendment: DAY27 Guest Free-Space Preflight (30 November 2026)

Only the opt-in `diagnostic_day_27h_v1` profile may defer guest-free evidence in its prelaunch storage review. The review must state `deferred_until_guest_boot` and bind the exact 17,381,195,776-byte minimum; it must not invent or infer a measured free-space value from provisioned disk size. Before any F03 measurement, the existing preparation SSH boundary must run the bounded `df -B1 --output=avail` check for both VM roles. The result must retain each command, timestamp, role and parsed available-byte count in the existing provider result/recovery record. Both roles must meet the bound. Missing, malformed, failed or insufficient evidence fails that provider's preparation before acquisition while normal cleanup and peer independence remain intact. Other profiles continue to require their existing measured guest-free review.

- **FR-011**: DAY27 runtime generation MUST bind the exact guest-free floor and timeout. Before F03, the production preparation path MUST collect and persist successful command-bound samples for vm_a and vm_b. The pending review MUST be profile-gated and MUST NOT substitute allocation size for observed free space.


## Phase 10: Preserve cumulative DAY funding and bounded status evidence (30 November 2026)

A source-validated DAY proposal or typed DAY card may carry the existing cumulative funding declaration above the legacy USD 300 threshold. This recognition preserves the existing USD 300 total, USD 250 working, and USD 50 protected declaration limits; it does not authorize reserve release or restore historical funding. The existing locked DAY reconciliation remains responsible for adding only the positive, exact case shortfall while preserving all retained history and holds.

For the exact checkpointed DAY workflow, successful full observer progress remains available to live health and checkpoint callbacks, but repeated durable status-action records must not retain unbounded copies of the growing progress payload. Persist bounded successful status evidence with the original stdout byte length and SHA-256 and the progress digest. Preserve full failed or malformed poll evidence, native guest result files, and the final command journal.
