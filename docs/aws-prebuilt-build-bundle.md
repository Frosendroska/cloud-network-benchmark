# Optional AWS controller-prebuilt tool bundle

The default bootstrap remains the guest source build. AWS callers may explicitly select a local
bundle by supplying `prebuilt_bundle={"path": "...", "sha256": "<64 lowercase hex>"}` to
`BootstrapConfig`. The bundle is always both pinned tools for Ubuntu 24.04 x86-64; it cannot
replace source pins, patch pins, the `/var/lib/cnb/install` prefix, acquisition semantics, command
timeouts, or the existing readiness and cleanup contracts. An invalid or changed bundle fails
closed before VM creation or before each per-role upload. Bootstrap never falls back to source
builds after an opted-in bundle fails.

Create a bundle only from already completed offline build evidence and the resulting executable
files. `cloud_network_benchmark.build_bundle.build_bundle` takes the production `SourceBuild`
rows, maps each tool to its binary path and operational build-evidence JSON path, and writes a new
local archive. It performs no download, build, provider, or credential operation. The returned
`path`, `sha256`, and `size_bytes` are the explicit declaration inputs. The operational evidence
must bind the pinned source archive, packaged observation patch, successful fixed build argv,
Ubuntu 24.04 x86-64 compiler target, ELF/runtime evidence, binary digest, and acquisition marker.

On each VM, bootstrap transfers the archive once and runs the fixed guest installer/verifier.
That installer checks archive/member bounds, hashes, source and evidence pins, guest OS/architecture,
ELF interpreter and glibc requirements, runtime dependencies, actual tool banners/capabilities,
and Sockperf mode help. It then writes the unchanged `CNB_BUILD_V1` identity plus a separate
`CNB_PREBUILT_V1` origin proof. Both role proofs and the exact controller archive are retained as
closed raw artifacts and replayed by validation. `CNB_PREBUILT_V1` records origin; it does not
change the build identity or imply provider acceptance.

The test-only installer filesystem-root mapping is not an operational setting. It is generated
only when explicitly requested by unit tests. The emitted production installer uses the absolute
`/var/lib/cnb` paths and must be executed and checked on Ubuntu 24.04 x86-64 before acceptance.

## November 2026 iperf reset correction

The iperf source pin keeps upstream archive SHA-256
`d6b4d2c7b20157c5b7fbd2de66f22bd3428958b5f2e28899151b6e22745886fe` and upstream commit
`2acfcfe94e928e74542c9f107e02aa6dd4748a79`. The packaged patch now sets both
`rp->start_time` and `rp->end_time` to `now` when omit statistics reset. iperf retains prior
interval records; its next stats callback uses `rp->end_time` as the interval start whenever that
list is nonempty. Resetting the end boundary therefore makes the first measured interval begin at
the reset while preserving the historical records and byte counters. This is a functional native
reporting correction, not an instrumentation-only change. The `CNB_ACQ_V1`, `CNB_BUILD_V1`, and
`CNB_PREBUILT_V1` formats and tool version remain unchanged; the new patch SHA is
`4ba28124ead0a6aa6c82f07aea47584bef9825623f5a79700c68cd23ccf4588a`.

Root's fresh Linux build must capture its actual compiler, configure/make/install commands, target,
binary hash, version, ELF/runtime checks, and the new packaged patch hash in the usual operational
build-evidence record. Build iperf from builder commit
`31cb271998fc01c7449318d8fc49d67bdd452d90`; then use the final consumer descendant to package and
validate the mixed bundle. That consumer binds the unchanged Sockperf receipt to its original
builder `b52be5252fa081d62b7ef4bd102873908360a200` and the new iperf receipt to builder X above.
Do not reuse the old iperf build receipt or mutate an existing bundle; the Sockperf binary and
receipt may be reused unchanged if their existing hashes still validate.

On the qualified Linux host, use the already cached archive and this existing build sequence. First
verify the archive digest and extract the single pinned top-level directory with safe archive-path
checking. Then run from that extracted directory:

```sh
patch --batch --fuzz=0 -p1 -i /path/to/cloud-network-benchmark/src/cloud_network_benchmark/tool_patches/iperf-3.17.1-acquisition.patch
./configure --prefix=/var/lib/cnb/install --disable-shared
make -j2
DESTDIR=/private/tmp/cnb-iperf-reset-stage make install
```

The installed candidate is
`/private/tmp/cnb-iperf-reset-stage/var/lib/cnb/install/bin/iperf3`. Record the actual command
argv and status, compiler and target outputs, target OS, tool version/help, ELF/runtime details,
binary SHA and acquisition marker in the existing operational evidence format. The only changed
source artifact is the packaged patch; this recipe adds no dependency and preserves the existing
two-worker build, prefix, and install staging behavior.

### Offline native before/after check

Using the already available Ubuntu 24.04 x86-64 Linux build host and the existing native build
path, retain the currently deployed iperf binary as `IPERF_BEFORE` and install the fresh candidate
as `IPERF_AFTER`. Use the cached upstream archive and the packaged patch; do not change workload
or duration. For each binary, run a local server and client twice, once with one stream and once
with four. Each client invocation is `-c 127.0.0.1 -t 10 -O 5 -i 1 -J -P N`, where `N` is 1 or
4. For each run, start `CNB_ACQUISITION_ID=iperf-reset-check-<case> "$IPERF" -s -p 5201 -i 1
   --json-stream --forceflush`, redirecting stdout to that server's `.jsonl` and stderr to its
   `.acq.jsonl`. Run `CNB_ACQUISITION_ID=iperf-reset-check-<case> "$IPERF" -c 127.0.0.1 -p 5201
   -t 10 -O 5 -i 1 -J --get-server-output -P N`, saving stdout as client JSON and retaining its
   exit status. Here `N` is 1 or 4. Stop and restart the server between runs so each invocation
   has a separate log. No network interface other than loopback is involved.

For all four runs, preserve the raw native JSONL and observation logs. Check that settings report
`omit=5`, `duration=10`, and the requested stream count; each receiver stream has one initial and
one post-omit origin; post-omit receiver intervals have strictly increasing boundaries and positive
coverage. Compare each JSON interval's `end - start` to its native `seconds`, accounting only for
iperf's printed offset precision, and retain the full integer-microsecond V1 boundaries as the
boundary check. Confirm that every completed native receiver interval has a matching V1 interval
with the same stream, endpoints in time, and byte count. Report measured coverage from the interval
boundaries rather than assuming it equals the nominal five seconds exactly. The sender/receiver
final summary can differ from the sum of printed interval bytes because the summary includes data
in the final partial interval and uses its own measurement boundary; report both observed quantities
without forcing equality. A failed command, missing stream/origin/interval, non-monotonic interval,
or unexplained mismatch is a failed check.

The before/after result and newly generated build evidence and bundle are separate local artifacts.
This check establishes only local native behavior and bundle provenance; it does not authorize or
establish a provider run.
