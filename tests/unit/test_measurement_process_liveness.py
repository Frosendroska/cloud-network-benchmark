from __future__ import annotations

import queue
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from cloud_network_benchmark.contracts import CommandRequest
from cloud_network_benchmark.measurement import _Runner, MeasurementError
from cloud_network_benchmark.measurement_process import LocalMeasurementProcesses, SystemMeasurementClock
from f03_support import context, observation


class _ExitBarrierQueue:
    """Queue an exit wake-up, then hold the real watcher thread at the barrier."""

    def __init__(self) -> None:
        self._queue: queue.Queue = queue.Queue()
        self.exit_published = threading.Event()
        self.exit_consumed = threading.Event()
        self.consumer_waiting_again = threading.Event()
        self.release_watcher = threading.Event()

    def put(self, item, timeout=None) -> None:
        self._queue.put(item, timeout=timeout)
        if item.channel == "exit":
            self.exit_published.set()
            if not self.release_watcher.wait(3):
                raise AssertionError("test did not release the watcher barrier")

    def get(self, timeout=None):
        if self.exit_consumed.is_set():
            self.consumer_waiting_again.set()
        item = self._queue.get(timeout=timeout)
        if item.channel == "exit":
            self.exit_consumed.set()
        return item


def _runner(tmp_path, *, timeout: float = 3.0):
    item = observation(Path(__file__).parents[2], "acceptance")
    clock = SystemMeasurementClock()
    ctx = context(item, tmp_path, deadline=time.monotonic() + timeout)
    ctx = replace(ctx, shutdown_grace_seconds=0.05)
    processes = LocalMeasurementProcesses(clock)
    runner = _Runner(item, ctx, processes, clock)
    req = CommandRequest(action_id="liveness-child", action_type="measurement",
        argv=[sys.executable, "-c", "print('finished')"], cwd=str(tmp_path),
        timeout_seconds=timeout)
    return runner, req


def test_real_exit_event_cannot_strand_finished_command_behind_watcher(tmp_path):
    barrier = _ExitBarrierQueue()
    runner, request = _runner(tmp_path)
    runner.processes._events = barrier
    handle = runner._start(request, tmp_path / "stdout", tmp_path / "stderr")
    errors: list[BaseException] = []
    results: list[object] = []

    def finish() -> None:
        try:
            results.append(runner._finish_process(handle, request, "test-unit",
                handle.started_monotonic, handle.started_at))
        except BaseException as exc:
            errors.append(exc)

    consumer = threading.Thread(target=finish)
    consumer.start()
    try:
        assert barrier.exit_published.wait(1), "real child did not publish its exit event"
        assert barrier.consumer_waiting_again.wait(1), "consumer did not consume the exit wake-up"
        assert handle.process.poll() == 0
        assert handle.threads[-1].is_alive(), "watcher should still be held at the barrier"
        assert runner.processes.poll(handle) is None, "completion must wait for watcher and stream closure"

        released_at = time.monotonic()
        barrier.release_watcher.set()
        consumer.join(timeout=0.6)
        assert not consumer.is_alive(), "finished child was stranded until the original deadline"
        assert time.monotonic() - released_at < 0.6
        assert not errors
        assert len(results) == 1 and results[0].exit_code == 0
        assert results[0].stdout == "finished\n"
        assert not any(thread.is_alive() for thread in handle.threads)
    finally:
        barrier.release_watcher.set()
        consumer.join(timeout=1)
        if handle.process.poll() is None:
            runner.processes.stop(handle, time.monotonic() + 1)


def test_real_live_child_is_not_reported_complete_at_deadline(tmp_path):
    runner, request = _runner(tmp_path, timeout=0.35)
    request = request.model_copy(update={
        "argv": [sys.executable, "-c", "import time; time.sleep(2)"],
    })
    handle = runner._start(request, tmp_path / "stdout", tmp_path / "stderr")
    try:
        with pytest.raises(MeasurementError, match="process remained active"):
            runner._finish_process(handle, request, "test-unit", handle.started_monotonic, handle.started_at)
        assert handle.process.poll() is None, "deadline must not turn a live child into a completed result"
    finally:
        if handle.process.poll() is None:
            result = runner.processes.stop(handle, time.monotonic() + 1)
            assert result.outcome == "interrupted"
