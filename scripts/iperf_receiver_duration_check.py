#!/usr/bin/env python3
"""Focused localhost proof for receiver-side iperf3 measured duration.

Build the pinned iperf3 source with
-D CNB_IPERF_TEST_OMIT_TIMER_DELAY_US=250000 and pass its binary here. The
compile-time seam delays the client omit timer after its duration timer starts,
forcing TEST_END to arrive early relative to the receiver's post-omit clock.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any


ACQUISITION_ID = "iperf-duration-regression"
STREAM_COUNTS = (1, 4)


def _run(binary: Path, duration: int, streams: int, port: int, timing_seam_us: int) -> dict[str, Any]:
    env = dict(os.environ)
    env["CNB_ACQUISITION_ID"] = ACQUISITION_ID
    server_log = tempfile.TemporaryFile(mode="w+t")
    server = subprocess.Popen(
        [str(binary), "-s", "-1", "-p", str(port), "--json-stream", "--forceflush"],
        stdout=subprocess.DEVNULL, stderr=server_log, text=True, env=env,
    )
    try:
        time.sleep(0.25)
        if server.poll() is not None:
            server_log.seek(0)
            raise RuntimeError(f"iperf3 server exited before client start: {server_log.read()}")
        client = subprocess.run(
            [str(binary), "-c", "127.0.0.1", "-p", str(port), "-P", str(streams),
             "-t", str(duration), "-O", "5", "-i", "1", "-C", "cubic", "-Z",
             "-J", "--get-server-output"],
            check=True, capture_output=True, text=True, env=env, timeout=duration + 60,
        )
        server.communicate(timeout=10)
        server_log.flush()
        server_log.seek(0)
        server_err = server_log.read()
        seam_prefix = "CNB_TEST_TIMING_SEAM omit_timer_delay_us="
        seam_rows = [line for line in client.stderr.splitlines() if seam_prefix in line]
        expected_seam = f"CNB_TEST_TIMING_SEAM omit_timer_delay_us={timing_seam_us}"
        if timing_seam_us and expected_seam not in seam_rows:
            raise RuntimeError("binary did not report the requested deterministic timing seam")
        if not timing_seam_us and seam_rows:
            raise RuntimeError("production component binary unexpectedly contains the test timing seam")
        result = json.loads(client.stdout)
        receiver = result.get("server_output_json")
        if isinstance(receiver, str):
            receiver = json.loads(receiver)
        if not isinstance(receiver, dict):
            raise RuntimeError("client JSON omitted parsed receiver server output")
        records = []
        for line in server_err.splitlines():
            marker = "CNB_ACQ_V1 "
            if marker in line:
                record = json.loads(line.split(marker, 1)[1])
                if record.get("record_kind") == "receiver_interval" and not record.get("omitted"):
                    records.append(record)
        if not records:
            raise RuntimeError("receiver emitted no non-omitted source intervals; run on Linux with /proc")
        by_stream: dict[str, list[dict[str, Any]]] = {}
        for row in records:
            by_stream.setdefault(row["stream_id"], []).append(row)
        if len(by_stream) != streams:
            raise RuntimeError(f"expected {streams} receiver streams, found {len(by_stream)}")
        stream_seconds: dict[str, float] = {}
        receiver_interval_bytes = 0
        for stream_id, rows in by_stream.items():
            rows.sort(key=lambda row: row["interval_start_us"])
            previous_end = None
            elapsed_us = 0
            for row in rows:
                start, end, size = row["interval_start_us"], row["interval_end_us"], row["bytes"]
                if not isinstance(start, int) or not isinstance(end, int) or not isinstance(size, int):
                    raise RuntimeError("receiver interval has non-integer native fields")
                if end <= start or size < 0:
                    raise RuntimeError("receiver interval has negative/reset timing or bytes")
                if previous_end is not None and start != previous_end:
                    raise RuntimeError(f"receiver stream {stream_id} has a gap or overlap")
                previous_end = end
                elapsed_us += end - start
                receiver_interval_bytes += size
            stream_seconds[stream_id] = elapsed_us / 1_000_000
            if elapsed_us < duration * 1_000_000:
                raise RuntimeError(f"receiver stream {stream_id} covered only {elapsed_us / 1_000_000:.9f}s")
        receiver_summary = receiver.get("end", {}).get("sum_received", {})
        total = receiver_summary.get("bytes")
        native_seconds = receiver_summary.get("seconds")
        if not isinstance(total, int) or receiver_interval_bytes != total:
            raise RuntimeError(f"CNB V1 interval sum {receiver_interval_bytes} != V2/native receiver total {total}")
        if not isinstance(native_seconds, (int, float)) or native_seconds < duration:
            raise RuntimeError(f"V2/native receiver JSON covered only {native_seconds!r}s")
        return {"requested_seconds": duration, "stream_count": streams,
                "receiver_seconds_by_stream": stream_seconds, "native_receiver_seconds": native_seconds,
                "cnb_v1_interval_byte_sum": receiver_interval_bytes,
                "v2_native_receiver_total_bytes": total,
                "client_exit_code": client.returncode, "server_exit_code": server.returncode}
    finally:
        if server.poll() is None:
            server.kill()
            server.wait(timeout=5)
        server_log.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("iperf3", type=Path, help="Linux iperf3 built from the patched source")
    parser.add_argument("--timing-seam-us", type=int, default=250000,
                        help="expected test-only client omit-timer delay; use 0 for a production-normal binary")
    args = parser.parse_args()
    if args.timing_seam_us < 0:
        parser.error("--timing-seam-us must be nonnegative")
    binary = args.iperf3.resolve()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        parser.error("iperf3 must be an executable file")
    results = []
    for stream_index, streams in enumerate(STREAM_COUNTS):
        for duration_index, duration in enumerate((10, 60)):
            port = 30000 + (os.getpid() % 25000) + stream_index * 4 + duration_index
            results.append(_run(binary, duration, streams, port, args.timing_seam_us))
    print(json.dumps({"scope": "localhost only; no provider traffic; duration/conservation component only",
                      "stream_counts": STREAM_COUNTS,
                      "timing_seam_us": args.timing_seam_us, "runs": results}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
