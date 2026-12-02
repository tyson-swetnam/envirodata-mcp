"""Cross-process throttle with a fake clock and two lock holders (design §3.1)."""

from __future__ import annotations

import pytest

from envirodata_mcp.client.throttle import LOCK_NAME, Throttle


class FakeClock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.t

    async def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


async def test_one_request_per_second_fake_clock(tmp_path):
    clock = FakeClock()
    th = Throttle(1.0, tmp_path, clock=clock, sleep=clock.sleep)
    assert th.shared
    start = clock.t
    times = []
    for _ in range(5):
        await th.acquire()
        times.append(clock.t)
    assert times[0] == start
    gaps = [b - a for a, b in zip(times, times[1:], strict=False)]
    assert all(g >= 1.0 - 1e-6 for g in gaps)
    assert (tmp_path / LOCK_NAME).exists()


async def test_two_lock_holders_share_the_timestamp_file(tmp_path):
    clock = FakeClock()
    a = Throttle(1.0, tmp_path, clock=clock, sleep=clock.sleep)
    b = Throttle(1.0, tmp_path, clock=clock, sleep=clock.sleep)
    # Reservations made at the same instant by two "processes" are spaced 1 s apart.
    waits = [a.reserve(), b.reserve(), a.reserve(), b.reserve()]
    assert waits == pytest.approx([0.0, 1.0, 2.0, 3.0])
    next_free, written_at = (float(v) for v in (tmp_path / LOCK_NAME).read_text().split())
    assert next_free == pytest.approx(clock.t + 4.0)
    assert written_at == pytest.approx(clock.t)


async def test_rate_can_only_be_lowered(tmp_path):
    clock = FakeClock()
    th = Throttle(5.0, tmp_path, clock=clock, sleep=clock.sleep)
    assert th.interval == 1.0
    slow = Throttle(0.5, tmp_path / "other", clock=clock, sleep=clock.sleep)
    assert slow.interval == 2.0


async def test_fallback_per_process_when_dir_unwritable(tmp_path, caplog):
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    clock = FakeClock()
    try:
        th = Throttle(1.0, ro / "sub", clock=clock, sleep=clock.sleep)
        assert not th.shared
        assert "per-process" in caplog.text
        assert th.reserve() == 0.0
        assert th.reserve() == pytest.approx(1.0)
    finally:
        ro.chmod(0o700)


async def test_corrupt_or_far_future_timestamp_is_reset(tmp_path):
    clock = FakeClock()
    (tmp_path / LOCK_NAME).write_text(str(clock.t + 10_000))
    th = Throttle(1.0, tmp_path, clock=clock, sleep=clock.sleep)
    assert th.reserve() == 0.0
    (tmp_path / LOCK_NAME).write_text("garbage")
    clock.t += 100
    assert th.reserve() == 0.0


async def test_low_rate_queueing_never_resets_the_slot(tmp_path):
    """At 0.05 req/s (20 s apart) a long queue across processes must not burst."""
    clock = FakeClock()
    a = Throttle(0.05, tmp_path, clock=clock, sleep=clock.sleep)
    b = Throttle(0.05, tmp_path, clock=clock, sleep=clock.sleep)
    waits = [(a if i % 2 == 0 else b).reserve() for i in range(12)]
    assert waits == pytest.approx([20.0 * i for i in range(12)])


async def test_fast_process_respects_slow_process_queue(tmp_path):
    clock = FakeClock()
    slow = Throttle(0.05, tmp_path, clock=clock, sleep=clock.sleep)
    fast = Throttle(1.0, tmp_path, clock=clock, sleep=clock.sleep)
    for _ in range(10):
        slow.reserve()
    assert fast.reserve() == pytest.approx(200.0)


async def test_backwards_clock_jump_resets_the_slot(tmp_path):
    clock = FakeClock()
    th = Throttle(1.0, tmp_path, clock=clock, sleep=clock.sleep)
    for _ in range(5):
        th.reserve()
    clock.t -= 3600  # the system clock was set back an hour
    assert th.reserve() == 0.0
    assert th.reserve() == pytest.approx(1.0)
