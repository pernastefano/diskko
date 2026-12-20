import asyncio

from app.integrations.ratelimit import RateLimiter, get_limiter
from tests.mbdata import FakeTime


def make(interval=1.1):
    ft = FakeTime()
    return RateLimiter(interval, clock=ft.clock, sleep=ft.sleep), ft


async def test_first_call_is_immediate_then_spaced():
    limiter, ft = make()
    for _ in range(3):
        await limiter.wait()
    assert ft.sleeps == [1.1, 1.1] or [round(s, 6) for s in ft.sleeps] == [1.1, 1.1]


async def test_no_wait_when_enough_time_has_passed():
    limiter, ft = make()
    await limiter.wait()
    ft.t += 5
    await limiter.wait()
    assert ft.sleeps == []


async def test_concurrent_callers_are_serialized():
    limiter, ft = make()
    await asyncio.gather(*(limiter.wait() for _ in range(4)))
    assert len(ft.sleeps) == 3 and sum(ft.sleeps) >= 3.3 - 1e-9


async def test_penalty_delays_the_next_call():
    limiter, ft = make()
    await limiter.wait()
    limiter.penalize(10)
    await limiter.wait()
    assert ft.sleeps and ft.sleeps[0] >= 10 - 1e-9


async def test_penalty_never_shortens_a_longer_wait():
    limiter, ft = make()
    limiter.penalize(30)
    limiter.penalize(5)
    await limiter.wait()
    assert ft.sleeps[0] >= 30 - 1e-9


def test_limiters_are_shared_per_service():
    first = get_limiter("test-service", 1.0)
    assert get_limiter("test-service", 9.0) is first and first.min_interval == 9.0
    assert get_limiter("test-service", 1.0) is not get_limiter("other-service", 1.0)


async def test_refusals_widen_the_interval_and_successes_narrow_it_again():
    limiter, ft = make()
    await limiter.wait()
    limiter.throttled()
    await limiter.wait()
    assert round(ft.sleeps[-1], 6) == 1.1  # the slot taken before the refusal
    await limiter.wait()
    assert round(ft.sleeps[-1], 6) == 1.6  # 1.1 + 0.5 after the refusal
    for _ in range(5):
        limiter.ok()
    await limiter.wait()
    await limiter.wait()
    assert round(ft.sleeps[-1], 6) == 1.1  # back to the configured interval


async def test_the_widening_has_a_ceiling():
    limiter, _ = make()
    for _ in range(50):
        limiter.throttled()
    assert limiter._extra == limiter.MAX_EXTRA


async def test_penalty_remaining_and_last_success():
    limiter, ft = make()
    assert limiter.seconds_since_ok() is None and limiter.penalty_remaining() == 0
    await limiter.wait()
    assert limiter.penalty_remaining() == 0  # normal spacing is not a penalty
    limiter.penalize(30)
    assert 28 < limiter.penalty_remaining() <= 30
    limiter.ok()
    ft.t += 60
    assert round(limiter.seconds_since_ok()) == 60
