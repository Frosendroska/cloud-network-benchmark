# Source-bound acquisition evidence validation

This amendment owns the serialized shared-contract/build/F03 source-observation change for
`specs/016-acquisition-evidence`. It preserves the existing measurement CLI, timing, omit,
warm-up, phase sequence, and native Sockperf/iperf output. Runtime acquisition remains unknown
until a patched, identified tool emits complete source records and the closed files pass the
existing retrieval integrity checks. The branch does not change F08 runtime or declare the
F08 eligibility/coverage gate complete.

## Upstream identity and source audit

The pinned Sockperf 3.10 annotated tag object
`396f9daa9e9e4991dd3661ff294ce89996d92b41` resolves to unsigned commit
`5ebd327da983225321818c0355db922515e026bd`. The inspected `src/client.cpp` SHA-256 is
`a79a3b29dfad3f7c5adf8f93f770598d6cd6d380889c00d63a179f127534245f`; related unmodified
source file hashes and references are in `specs/016-acquisition-evidence/research.md`.
Sockperf `COPYING` carries the Mellanox three-condition BSD-style notice; the patch changes
only `src/client.cpp` and does not copy upstream source into fixtures.

The pinned iperf3 3.17.1 annotated tag object
`6326580298857302356a615bf31d7491f8046469` resolves to unsigned commit
`2acfcfe94e928e74542c9f107e02aa6dd4748a79`. Inspected source SHA-256 values are:

| File | SHA-256 |
| --- | --- |
| `src/iperf_api.c` | `960341011c83b3990de0e431d082001d5126b05390cacdca23b23b6731e577fb` |
| `src/iperf_server_api.c` | `12a19ecf2dc20d500dfb60af740d9c5a96b562c53552c5cc65af41f7a31646e5` |
| `src/iperf_client_api.c` | `dfd7a23abc9be5d644bed38c756037024f31625da033a3e8cde35965a1b3a72b` |
| `src/iperf_time.c` | `f7d52905eb00bb196f0930f50709dd872d7521d089feb9a0e28bdbeacc717a54` |

The iperf license is retained with its upstream distribution. Its patch changes only
`src/iperf_api.c` and adds `src/cnb_acquisition.h`.

The reviewed Sockperf control flow exits before measurement on setup, network, affinity,
thread-start, or early interrupt failures; the new normal-window record is emitted only after
the existing statistics/file cleanup path, and requires the timer signal, both loop-entry
timestamps, and native filter endpoints. Atomic entry capture occurs once at sender and
receiver loop entry, not for each send, receive, or probe. Native time-filter bounds are read
from the existing time-based statistics filter. The observation anchor is taken after existing
warm-up and before `Starting test...`; it does not adjust the test timer.

The iperf hook exports existing native values after initialization/reset and after receiver
interval statistics are populated. It is server-role TCP only, carries the native cookie,
stream socket identity and endpoints, and writes observation records to stderr. Existing JSON,
JSONL, counters, protocol flow, and interval callbacks remain in place. Records are absent on
setup/early failure paths that never reach the native callbacks. An absent ending interval is
not extrapolated.

Exact patch digests packaged for the pinned commits:

| Patch | SHA-256 |
| --- | --- |
| `sockperf-3.10-acquisition.patch` | `3f0bb59a3c70b247e5ebde77254e1427c35dc6ec39e2a78a3c779cff7015a285` |
| `iperf-3.17.1-acquisition.patch` | `11b96daadb4a1f17dc24376bb3d0d7feec330efeedc550b1979b1566e9b81661` |

The source archives were fetched from the official GitHub repository archive endpoints at the
pinned commits. Their downloaded gzip bytes had SHA-256
`a35a1daf310551b9f675af4fb7d95a6a10389fda4c7605d70a21554be0773f8e` (Sockperf) and
`d6b4d2c7b20157c5b7fbd2de66f22bd3428958b5f2e28899151b6e22745886fe` (iperf3). The extracted
source trees were retained under `/private/tmp/cnb-acq-sources` for patch application checks;
the downloaded archive files were not retained. Unsigned Git tags and archive checksums establish
content identity, not publisher signatures.

## Conservative evidence limits

`CNB_ACQ_V1 ` records belong to the source instrumentation. Ordinary stderr notices are retained
as bytes and ignored by the parser. Recognized malformed or truncated records fail replay;
records are byte-bounded and streamed. Sockperf support is the intersection of sender/receiver
loop enablement, native filter bounds, and normal timer termination. It does not mean continuous
CPU scheduling, every-send success, cadence, or delivery. iperf intervals use the native receiver
clock and whole-microsecond truncation bounds of `[t, t + 1000 ns]`; a zero-byte interval remains
valid duration evidence, while omitted intervals do not support measurement.

Cross-host windows remain incomparable unless trusted existing clock evidence establishes the
same boot/domain and bounded mapping. A clock anchor is retained as evidence but is not, alone,
proof of synchronized clocks. Missing mapping uncertainty stays unknown. The lower-bound helper
uses inner probe support against the outer receiver duration, preserves disjoint gaps, and returns
unknown for different producers/boots/domains. The existing RTT plot tolerance remains a separate
100 ms criterion. The established generation threshold stays independent.

Old build records remain parseable and unavailable for acquisition capability. New patch identity
must be supplied with the pinned upstream commit; cache identity includes the patch digest and an
unpatched stale cache is rejected. The installed binary is checked for the `CNB_ACQ_V1` marker.
The bootstrap source patch is applied with `patch --batch --fuzz=0 -p1`. The existing tool argv is
unchanged. The iperf persistent listener receives the non-secret action ID in
`CNB_ACQUISITION_ID`; no cookie or raw output is copied into durable command evidence.

## Validation record

Environment: macOS Darwin arm64 with Python 3.11 in `/private/tmp/cnb-offline-venv`. The current
offline toolchain is not a supported Linux guest build environment; no Linux compilation, VM,
cloud, SSH, benchmark traffic, or credential use was performed. Instrumented executable behavior
therefore remains unproved pending the approved Linux build check.

Patch-application command, run from the feature worktree against clean extracted snapshots:

```text
patch --batch --fuzz=0 -p1 -d /private/tmp/cnb-acq-final-source-check/sockperf < src/cloud_network_benchmark/tool_patches/sockperf-3.10-acquisition.patch
exit 0
patch --batch --fuzz=0 -p1 -d /private/tmp/cnb-acq-final-source-check/iperf < src/cloud_network_benchmark/tool_patches/iperf-3.17.1-acquisition.patch
exit 0
```

Static source review confirmed the Sockperf patch touches only `src/client.cpp`, and the iperf3
patch touches `src/iperf_api.c` plus its new observation header. No timer, rate, omit, protocol,
command-line, native file-format, or measured-duration settings were changed.

The fake-process integration exercises command-bound environment IDs and observation file paths.
It does not impersonate the VM B persistent receiver, a Linux kernel clock, a patched tool binary,
or complete four-mode source output. Acquisition references are only accepted after materialized
bytes verify against closed ArtifactRecords and exact command/build/session identities. B-side
iperf records still require the existing post-measurement retrieval path before replay.

## Follow-up for the serialized downstream consumer

After this branch converges and merges, F08 should call the shared replay helper for both loaded
RTT sample selection and source-supported coverage, retain native receiver duration and the
existing 99% diagnostic-day rule, and keep generation checks independent. It must complete valid
four-mode and eligible prior-calibration peer replay, preserve old bundles as unknown, and leave
paid acceptance, actual tool output, guest clock mapping, disk overhead, and exported bundle checks
as separate gates. Do not use this change to consume or edit an unmerged F08 runtime.

## Recorded checks and task coverage

The completed and tested source tree is committed as
`c2acff441a763db96218a34c010a737b858a7152`, based on verified main
`e03a07eaa5ed9ea372c695db19fd6fbcffdad024`. The focused command
`env PYTHONPATH=src THESIS_ROOT=/Users/katya/Desktop/University/Masters/Thesis /private/tmp/cnb-offline-venv/bin/python -m pytest -q tests/integration/test_acquisition_producer.py tests/unit/test_measurement_timing.py tests/unit/test_acquisition.py tests/contract/test_acquisition_contract.py`
exited 0 with **53 passed in 23.68s** after all-mode replay, streaming lower-bound assembly,
and gap-boundary tests were added. The full offline command
`env PYTHONPATH=src THESIS_ROOT=/Users/katya/Desktop/University/Masters/Thesis /private/tmp/cnb-offline-venv/bin/python -m pytest -q`
exited 0 with **816 passed in 76.83s**. The canonical schema check
`env PYTHONPATH=src /private/tmp/cnb-offline-venv/bin/python -m cloud_network_benchmark.contracts.schema --output specs/003-v2-shared-contracts/contracts --check`
and `git diff --check` both exited 0. The pinned source patch application was separately rerun
against fresh exact extracts; both commands exited 0. No supported Linux compilation was
available, so compile remains **not run**.

All 20 tasks are checked. The four-mode fake process exercise traverses F03 commands through the
F01R binder and replay helper, keeps the 100 ms diagnostics alignment test separate, rejects
cross-host windows without a bounded common transform, preserves gap duration in the receiver
denominator, and checks repeated replay hashes plus a generated 50,000-interval stream. The final
day chunk without positive post-warm-up support remains unknown. Compilation is still not run.

## Serialized convergence repair (T021–T025)

The coordinator appended five trust-boundary tasks. The feature owner completed them in three code
commits: `f29156c4c528034a2b8cbd6e073c5bc62b8747a2`,
`f92232ed0f57f606d8bbeb35552e616155f4eda1`, and
`a89442c49dfc56d241337261c54fb557fc10b534`. The branch already contained verified `origin/main`
at `e03a07eaa5ed9ea372c695db19fd6fbcffdad024`; a normal merge check returned “Already up to date.”

Bootstrap now emits an immutable `CNB_BUILD_V1` sidecar with source/archive, upstream, patch,
compiler, build configuration, installed executable path/version/digest, capability and semantics.
The exact sidecar stdout bytes are materialized under the attempt's `metadata/build/` directory as
a closed, hashed `build-identity` ArtifactRecord. F03 returns those records and requires their
verified bytes to match the captured BuildObservation as well as the producing command path and
environment. A legacy build with no captured sidecar remains unavailable. The normal iperf
receiver hook records protocol/settings and initial/post-omit origins. Replay now corroborates
receiver intervals against native client JSON/JSONL session settings, server-receiver stream rows,
endpoints, offsets, omission and bytes; cookie-only files and self-consistent substituted logs do
not authorize windows. Failed producer outcomes or malformed tails retain already closed windows
and report an unknown tail per source. Other units' valid sources remain independent. The coverage
numerator intersects probe inner support with the union of receiver inner support while retaining
the full continuous receiver envelope in the denominator.

Validation on the final code before documentation updates, including native omitted-row
corroboration against each stream's post-omit reset origin:

```text
env PYTHONPATH=src THESIS_ROOT=/Users/katya/Desktop/University/Masters/Thesis \
  /private/tmp/cnb-offline-venv/bin/python -m pytest -q
  exit 0: 824 passed in 63.21s

env PYTHONPATH=src THESIS_ROOT=/Users/katya/Desktop/University/Masters/Thesis \
  /private/tmp/cnb-offline-venv/bin/python -m pytest \
  tests/integration/test_acquisition_producer.py -q
  exit 0: 26 passed in 19.01s

env PYTHONPATH=src THESIS_ROOT=/Users/katya/Desktop/University/Masters/Thesis \
  /private/tmp/cnb-offline-venv/bin/python -m pytest \
  tests/unit/test_acquisition.py tests/unit/test_measurement_timing.py \
  tests/integration/test_acquisition_producer.py tests/unit/test_bootstrap.py \
  tests/unit/test_measurement_commands.py tests/unit/test_measurement_modes.py \
  tests/integration/test_measurement_runner.py -q
  exit 0: 114 passed in 28.96s

env PYTHONPATH=src /private/tmp/cnb-offline-venv/bin/python \
  -m cloud_network_benchmark.contracts.schema \
  --output specs/003-v2-shared-contracts/contracts --check
exit 0

git diff --check
exit 0
```

The updated iperf patch SHA-256 is
`11b96daadb4a1f17dc24376bb3d0d7feec330efeedc550b1979b1566e9b81661`; Sockperf remains
`3f0bb59a3c70b247e5ebde77254e1427c35dc6ec39e2a78a3c779cff7015a285`. Both actual patch files
applied with `--batch --fuzz=0` to clean extracted pinned-source copies. The iperf files matched
the research hashes before application: `src/iperf_api.c`
`960341011c83b3990de0e431d082001d5126b05390cacdca23b23b6731e577fb`,
`src/iperf_server_api.c` `12a19ecf2dc20d500dfb60af740d9c5a96b562c53552c5cc65af41f7a31646e5`,
`src/iperf_client_api.c` `dfd7a23abc9be5d644bed38c756037024f31625da033a3e8cde35965a1b3a72b`, and
`src/iperf_time.c` `f7d52905eb00bb196f0930f50709dd872d7521d089feb9a0e28bdbeacc717a54`. Sockperf
`src/client.cpp` matched research hash
`a79a3b29dfad3f7c5adf8f93f770598d6cd6d380889c00d63a179f127534245f`.

For a final patch-application check, the exact extracted pinned-source trees previously used for
patch validation were copied into `/private/tmp/cnb-acquisition-final-patch-proof/`. The
coordinator-verified patch that had been applied to each copy was first reverse-applied with
`--fuzz=0`; the resulting original source files matched the listed upstream SHA-256 values. The
current packaged patches were then applied to those same reconstructed trees with `--fuzz=0`; all
reverse and forward patch commands returned 0. The forward commands were:

```text
patch --batch --fuzz=0 -p1 -d /private/tmp/cnb-acquisition-final-patch-proof/iperf \
  < src/cloud_network_benchmark/tool_patches/iperf-3.17.1-acquisition.patch
patch --batch --fuzz=0 -p1 -d /private/tmp/cnb-acquisition-final-patch-proof/sockperf \
  < src/cloud_network_benchmark/tool_patches/sockperf-3.10-acquisition.patch
```

These checks establish source-context applicability and offline fake-boundary behavior only. A
Linux compile, installed tool help check, patched executable run, guest clock verification, cloud,
SSH, benchmark traffic, and credential use were not run. The retrieval integration fixture now
matches exact unit command IDs and artifact paths so similarly prefixed actions cannot be mistaken
for the producing client; this fixture repair stays inside the assigned feature test harness.
Convergence task markers T021–T025 were checked at the preceding checkpoint. The serialized
T026–T029 convergence added actual pinned iperf grammar/origin handling, bounded session preflight
and chronological coverage, strict global-proof gating before any window is published, and
per-unit isolation for corrupt Sockperf candidates. The day-scale fixture now emits 100,000
receiver intervals and matching native JSONL rows through public replay, rather than relying on a
large unrelated log notice. The tests also mutate shared session settings/origins/stream count and
verify failure before the first yield; command failure and genuinely truncated tails preserve only
corroborated closed prefixes.

The code checkpoint is `18aac5c` (`fix(acquisition): preflight native streams and bound replay`)
on top of the normal merge of `origin/main` at `24a964505210b2e4e8593861bcabf8ce5ec2e9d6`.
Validation after that code commit:

```text
PATH=/private/tmp/cnb-tools/powershell-7.5.11:$PATH PYTHONPATH=src \
  THESIS_ROOT=/Users/katya/Desktop/University/Masters/Thesis \
  /private/tmp/cnb-offline-venv/bin/python -m pytest -q
exit 0: 915 passed in 100.60s

PYTHONPATH=src THESIS_ROOT=/Users/katya/Desktop/University/Masters/Thesis \
  /private/tmp/cnb-offline-venv/bin/python -m pytest -q \
  tests/unit/test_measurement_timing.py tests/integration/test_acquisition_producer.py
exit 0: 50 passed in 48.84s

PYTHONPATH=src /private/tmp/cnb-offline-venv/bin/python \
  -m cloud_network_benchmark.contracts.schema \
  --output specs/003-v2-shared-contracts/contracts --check
exit 0

git diff --check
exit 0
```

The current packaged Sockperf and iperf patches were reverse-applied from the previously
zero-fuzz-patched copies, restoring the exact pinned-source hashes listed above, then reapplied
with `patch --batch --fuzz=0 -p1`; both reapplications exited 0. The packaged patch SHA-256 values
remain unchanged. The tests cover raw source binding and replay for all four modes, including the
diagnostic B receiver JSONL artifact; no protocol/CLI flags, warm-up, workload, or native output
files changed. Linux compilation, patched native executable/help checks, cloud, SSH, credentials,
and benchmark traffic were not run. The later Phase 8 convergence is recorded below.

## Phase 8 convergence (T030–T032)

Code checkpoint: `66ef7c8666436026a6337eb47de30e595f1882de`.

The exact-code full offline suite, including the official PowerShell executable on `PATH`, passed:

```text
PATH=/private/tmp/cnb-tools/powershell-7.5.11:$PATH PYTHONPATH=src \
  THESIS_ROOT=/Users/katya/Desktop/University/Masters/Thesis \
  /private/tmp/cnb-offline-venv/bin/python -m pytest -q
exit 0: 923 passed in 119.32s
```

The focused bootstrap and source-producer tests were also run after the Phase 8 changes; the
process output was truncated by the test-session tool before a reliable final count was captured,
so no focused-test count is claimed. The full-suite result above includes those tests.

Schema validation and `git diff --check` both exited 0. On the pinned source copies, both
packaged native patches were reverse-applied and reapplied with `patch --batch --fuzz=0`; every
reverse and forward application exited 0. The verified pre-patch source hashes are iperf3
`src/iperf_api.c` `960341011c83b3990de0e431d082001d5126b05390cacdca23b23b6731e577fb`,
`src/iperf_server_api.c` `12a19ecf2dc20d500dfb60af740d9c5a96b562c53552c5cc65af41f7a31646e5`,
`src/iperf_client_api.c` `dfd7a23abc9be5d644bed38c756037024f31625da033a3e8cde35965a1b3a72b`,
and `src/iperf_time.c` `f7d52905eb00bb196f0930f50709dd872d7521d089feb9a0e28bdbeacc717a54`; Sockperf
`src/client.cpp` `a79a3b29dfad3f7c5adf8f93f770598d6cd6d380889c00d63a179f127534245f`.
The packaged patch hashes remain iperf3 `11b96daadb4a1f17dc24376bb3d0d7feec330efeedc550b1979b1566e9b81661`
and Sockperf `3f0bb59a3c70b247e5ebde77254e1427c35dc6ec39e2a78a3c779cff7015a285`.

No Linux native compilation, patched executable/help check, cloud or SSH access, credentials, or
benchmark traffic was run. These checks establish patch applicability and offline framework
behavior only; they do not establish a compiled native binary or cloud measurement capability.
All 34 feature tasks are checked.

## Phase 9 convergence (T033–T034)

The final integrated code head after merging `origin/main` at `b0a728ba428c150abefc5f1b13382b6ee9de8a78` is
`be63146f7f7f716cb89f02e558bafe3c5668a1e7`. The focused bootstrap and source-producer suite passed:

```text
PYTHONPATH=src:tests THESIS_ROOT=/Users/katya/Desktop/University/Masters/Thesis \
  /private/tmp/cnb-offline-venv/bin/python -m pytest -q \
  tests/unit/test_bootstrap.py tests/integration/test_acquisition_producer.py
exit 0: 71 passed in 47.41s
```

The final integrated full suite, with official PowerShell on `PATH`, passed:

```text
PATH=/private/tmp/cnb-tools/powershell-7.5.11:$PATH PYTHONPATH=src \
  THESIS_ROOT=/Users/katya/Desktop/University/Masters/Thesis \
  /private/tmp/cnb-offline-venv/bin/python -m pytest -q
exit 0: 1003 passed in 104.28s

PYTHONPATH=src /private/tmp/cnb-offline-venv/bin/python \
  -m cloud_network_benchmark.contracts.schema \
  --output specs/003-v2-shared-contracts/contracts --check
exit 0

git diff --check
exit 0
```

The focused integration regression takes the actual multiline `BuildObservation` returned by
`run_bootstrap`, materializes its captured sidecar bytes as a build `ArtifactRecord`, binds the
source, and successfully replays receiver windows. The skewed terminal fixture shifts the second
stream end by one microsecond; replay retains four earlier source/native-correlated windows and
reports both terminal stream bounds as unsupported. Existing positive-byte, normal one-second
zero-byte, and failed-receiver counterexamples remain covered.

For source proof, the pinned Sockperf 3.10 and iperf3 3.17.1 patch files were each reverse-applied
and reapplied with `patch --batch --fuzz=0`; all four operations exited 0. Pre-patch source hashes:
iperf `src/iperf_api.c` `960341011c83b3990de0e431d082001d5126b05390cacdca23b23b6731e577fb`,
`src/iperf_server_api.c` `12a19ecf2dc20d500dfb60af740d9c5a96b562c53552c5cc65af41f7a31646e5`,
`src/iperf_client_api.c` `dfd7a23abc9be5d644bed38c756037024f31625da033a3e8cde35965a1b3a72b`,
`src/iperf_time.c` `f7d52905eb00bb196f0930f50709dd872d7521d089feb9a0e28bdbeacc717a54`, and Sockperf
`src/client.cpp` `a79a3b29dfad3f7c5adf8f93f770598d6cd6d380889c00d63a179f127534245f`. Packaged patch
hashes: iperf `11b96daadb4a1f17dc24376bb3d0d7feec330efeedc550b1979b1566e9b81661`, Sockperf
`3f0bb59a3c70b247e5ebde77254e1427c35dc6ec39e2a78a3c779cff7015a285`.

No Linux native compilation, installed patched executable/help check, cloud or SSH access,
credentials, or benchmark traffic was run. The results establish offline source/build identity
plumbing, patch applicability, and framework replay behavior; they do not establish native
compilation or cloud measurement capability. No CLI, workload, native file format, or research
threshold changed.

## Phase 10 convergence (T035)

The pinned Sockperf checkout's `src/sockperf.cpp` prints `MODULE_NAME ", version %s"` at line
370, and its `src/defs.h` defines `MODULE_NAME` as `sockperf`; the inspected source therefore
prints `sockperf, version 3.10`. Bootstrap now accepts this numeric version grammar without
accepting unrelated comma text. The regression includes upstream compiled/copyright lines and
uses the actual bootstrap-created Sockperf BuildObservation and sidecar ArtifactRecord in public
binding/replay alongside iperf3. The focused authentic-banner/bootstrap-and-replay regressions
passed:

```text
PYTHONPATH=src:tests THESIS_ROOT=/Users/katya/Desktop/University/Masters/Thesis \
  /private/tmp/cnb-offline-venv/bin/python -m pytest -q \
  tests/unit/test_bootstrap.py::test_pinned_bootstrap_records_observed_patch_and_capability_identity \
  tests/integration/test_acquisition_producer.py::test_run_bootstrap_build_observation_materializes_and_replays_exact_multiline_identity
exit 0: 2 passed in 0.41s
```

The full integrated suite on code head `09e7d5039bd369f32ab32dfdcff77b98f05a08d9`, with the
official PowerShell executable on `PATH`, passed: `1003 passed in 104.41s`. Canonical schema
validation and `git diff --check` exited 0. The exact pinned Sockperf source banner format was
inspected in the zero-fuzz patch proof checkout (`src/sockperf.cpp:370`; `src/defs.h:286`); both
packaged native patches again reverse-applied and reapplied with `--fuzz=0`, all four operations
exiting 0. No native compilation/help, cloud, SSH, credentials, or benchmark traffic was run.

## Post-omit interval boundary correction (2026-11-29)

The exact reset defect is in the pinned iperf source: `iperf_reset_stats` resets received bytes,
interval counters and `rp->start_time`, but leaves `rp->end_time` at the old pre-omit boundary.
Because `iperf_stats_callback` uses the last retained interval plus `rp->end_time` as the next
interval start, clamping JSON offsets to the new `start_time` disagreed with the old-boundary
`interval_duration`. The updated packaged patch sets `rp->end_time = now` at reset as well. It
preserves historical interval records and existing byte accounting and changes no parser behavior,
workload, duration, CLI, native file grammar, or tool version.

The public archive SHA remains
`d6b4d2c7b20157c5b7fbd2de66f22bd3428958b5f2e28899151b6e22745886fe`; the refreshed complete
iperf patch SHA is
`4ba28124ead0a6aa6c82f07aea47584bef9825623f5a79700c68cd23ccf4588a`. The existing
`CNB_ACQ_V1` observation semantics remain `iperf-3.17.1-stats-v1`; the patch's functional reporting
correction is bound through the source/build patch digest, not mislabeled as instrumentation-only.
The prior hash table and evidence above describe the earlier frozen patch and build. New source
builds and prebuilt receipts must use this refreshed pin; old sources remain valid for their old
evidence.

Before/after native acceptance is a separate Root-owned Linux step. Use localhost only, `-t 10
-O 5`, one stream and four streams per binary; retain the native server JSONL, client JSON and
`CNB_ACQ_V1` observations. Compare post-omit JSON offsets with the interval's native seconds at the
JSON's display precision and corroborate all receiver interval boundaries and bytes against V1.
Record observed coverage and final summary bytes separately from the sum of closed interval bytes.
This source patch application check is not a compile or native execution result.
