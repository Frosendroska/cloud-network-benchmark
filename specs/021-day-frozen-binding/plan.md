# Implementation Plan: DAY Frozen Draft and Activation

## Technical Context
- Python 3.13 framework on the reviewed CAL source; existing production `prepare_stage`, frozen draft, typed financial authorization and activation preflight.
- Add only a DAY-specific supported shape to existing draft/activation path. Preserve manual approvals and existing plan gates.
- Preserve the CAL-specific stage-ID binding, real `_common_n` recommendation reader, scoped financial approval and usable-evidence policy at its `paid_acceptance` consumer.
- No cloud access, credentials, native transfer or paid action.

## Design
`CampaignDriver.draft` prepares DAY exactly once and wraps the resulting source-bound DTO with the existing draft machinery. `validate_fixed_batch_scope` validates the one-entry/all-provider DAY shape. The bundle uses a distinct `diagnostic-day-v1` batch id. Activation accepts DAY through `activate_prepared_stage`, which revalidates frozen inputs, existing gates and exact financial preflight before writing approval evidence. The financial-card source validator adds DAY-specific stage/count checks while retaining exact generic identity matching. The joined test drives `_common_n` using a synthetic recommendation document through the real reader; a fully valid synthetic native-acceptance fixture uses the existing source-bound acceptance consumer.

## Safety
Original DAY binding delivery scope: no workflow-cap change. That scope remains true for every unprofiled DAY and all other modes. The 30 November amendment adds only the explicit DAY profile and constraints above. No authorization is synthesized. Tests may use clearly synthetic authority fixtures. No protocol, money ceiling, provider expiry, cleanup behavior or WEEK authorization policy changes.

## Validation
Focused sequential unit and integration tests for draft shape, production preparation, stable frozen identities, changed-input rejection, exact synthetic authority, preflight ordering, disposable ledger reservation and fake dispatch. Report native/provider qualification as not run.

## Scope Amendment: Opt-In DAY 26-Hour Lifetime (30 November 2026)

The existing DAY freeze and activation path gains one additional explicit `workflow_profile`: `diagnostic_day_26h_v1`. This reuses the current finite workflow-profile machinery and its source-bound profile row rather than adding a new timing or orchestration subsystem. It is valid only for standard `EXP-001`, config `exp-001-day`, mode `diagnostic_day`, `same_zone`, and the exact three-cloud AWS/Azure/GCP cohort. The profile sets `lifetime_cap_seconds=93600`; absence of the profile continues to use the checked-in 87,600-second DAY cap, with all acceptance, CAL, short-study and other existing profile values unchanged.

The fixed row is registration 900, provision 900, readiness 600, stabilization 60, measurement 86,430, shutdown 15, retrieval 1,800, cleanup 660, and provider leads AWS 360/Azure 120/GCP 30 seconds. Add the 60-second coordination reserve and maximum provider lead when enforcing cap fit: the complete bound is 91,785 seconds, leaving 1,815 seconds. Provider registration command timeout is fixed separately at 300 seconds. DAY scheduling remains required even with this profile. The source profile must be included in the selected DAY price input and bound to its fixed cap/vector; existing whole-thesis and per-run money ceilings, funding records, authorization scope and independent cleanup controls are not changed.

No source config or historical manifest is rewritten. The generated DAY config/runtime/reservation bind the opt-in profile from stage settings. The 86,430-second allowance covers the current 86,407-second protocol minimum plus 15-second shutdown and eight seconds headroom; actual continuous TCP remains 86,400 seconds. Retrieval at 1,800 seconds is only a conditional safe ceiling and remains unqualified until CAL byte-rate and end-to-end transfer/readback/archive/cleanup evidence show the complete DAY data package fits. No synthetic test or software change supplies that evidence or authorizes activation.

Implementation is limited to the existing profile producer, typed source/config/deployment/reservation/runtime constraints, their generated JSON Schemas, and credential-free synthetic regressions. Tests prove the legacy unprofiled 87,600-second behavior and opt-in profile through production DAY generation, activation, reservation and moving-clock first boundary, with no cloud call. The existing CAL admission/finance implementation and CAL-owned deterministic plan checker are unchanged.


## Scope Amendment: DAY Finance and Frozen History (30 November 2026)

Retain the existing generated-DAY and 26-hour profile design. Add a DAY-only branch to the existing typed financial model and campaign_inputs proposal/activation producer. Bind a separately validated direct DAY instruction, ceiling-only O32 lineage, exact operator-finalized scope, derived case components, generated financial plan and frozen shared-history source. Add a DAY-specific option to BudgetLedger.reconcile_cost_source that reuses locked funding arithmetic and current shared-finance checks. Use frozen-history validation only for DAY in this branch; do not import WEEK authority changes. Preserve CAL and all generic finance routes.

The joined test will create a complete synthetic DAY draft and card from the production proposal, exercise validate_paid_financial_plan, reconcile a positive bucket shortfall against a closed disposable ledger, activate and reserve the same frozen IDs, initialize recovery, advance both clocks, and reach real first-boundary revalidation before a fake provider/plan boundary. Negative cases must block before any provider call. All generated fixtures are nonauthorizing.


## Dated scope amendment - 30 November 2026

Add a preparation-only, profile-gated DAY automatic saved-plan route and independent three-peer lifecycle. Reuse the strict six-root CAL checker and existing lifecycle/archive path; bind the genuine direct DAY instruction separately from the typed financial card. The policy applies only to one DAY parent for EXP-001, diagnostic_day_26h_v1, and the exact 93,600-second config/runtime/schedule/source identities. The machine-plan authority is external to the frozen runtime hash. Unprofiled DAY retains manual plan review and its existing lifecycle behavior. CAL and acceptance behavior remain unchanged. This software scope does not authorize a cloud run, a new financial ceiling or any new provider action. The final composed CAL source is coordinator-qualified bfa73d1e0b43ef48d20cb33ecc367a65174f53ce. Its native qualification evidence is owned by the CAL stage; this DAY branch's joined qualification is synthetic and does not authorize live execution.


## 8. Periodic off-VM checkpoint extension

Port the existing bounded DAY checkpoint sealing, callback and prefix-replay implementation onto the fully reviewed DAY plus CAL source. Bind strict checkpoint settings through the public DAY preparation/runtime producer and only the separately named `diagnostic_day_27h_v1` profile. Preserve the 26-hour profile and its €85 legacy source binding. The 27-hour profile adds the exact 97,200-second cap and 5,400-second retrieval allowance, uses the genuine numeric-agreement source captured for the €90 case, and keeps finances outside the frozen runtime hash. Do not create a new transport, archive or approval framework. The one joined credential-free Linux test must traverse production draft/activation and callback wiring, then prove publication and verified prefix recovery after source loss/partial write while final GCS archival behavior remains unchanged.


## DAY27 guest free-space gate (30 November 2026)

Keep the storage review deferred only for the exact DAY27 profile and bind its 17,381,195,776-byte floor into generated runtime. Collect both role samples with the existing SSH CommandRunner after bootstrap/readiness/runtime staging and before F03. Persist source action/result timestamps and parsed bytes in the per-provider recovery journal. Fail that provider's preparation on transport, parse or floor failure; retain legacy measured review requirements and peer cleanup behavior. Verify the public CLI joined path, one low/malformed sample rejection, and schema/diff consistency.


## Phase 10 implementation note (30 November 2026)

Recognize cumulative USD funding only when the existing DAY proposal generator has validated the direct instruction, ceiling lineage, exact case and frozen history, or when activation has produced its exact typed DAY authority snapshot. Keep the old USD limits exact and avoid changing the DAY ledger reconciliation arithmetic. In the checkpoint-enabled DAY remote-poll path, compact only successful durable observer status snapshots; retain original length, digest and full live callback data. Failure evidence, native files, and CAL/acceptance/legacy polling remain unchanged.
