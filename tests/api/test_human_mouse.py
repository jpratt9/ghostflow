"""human_mouse: a person's click and typing on a Playwright page, and fallbacks."""

# ruff: noqa: S311 - deterministic PRNG seeds for timing/trajectory unit tests

import math
import random
from unittest.mock import AsyncMock, MagicMock

import pytest

from gflow_cli.api import human_mouse


def _locator(box: object, hit: bool = True) -> tuple[MagicMock, MagicMock]:
    page = MagicMock()
    page.mouse = MagicMock(move=AsyncMock(), down=AsyncMock(), up=AsyncMock())
    page.evaluate = AsyncMock(return_value=[1280, 800])
    locator = MagicMock(page=page)
    locator.bounding_box = AsyncMock(return_value=box)
    locator.evaluate = AsyncMock(return_value=hit)
    locator.click = AsyncMock()
    return locator, page


def test_a_move_ends_exactly_on_its_target_in_20_to_120_steps() -> None:
    for end in ((105.0, 210.0), (1200.0, 40.0)):
        points = human_mouse._path((100.0, 200.0), end)  # pyright: ignore[reportPrivateUsage]
        assert points[-1] == end
        assert 20 <= len(points) <= 120


def test_distortion_zones_deviate_smoothly_mid_flight_with_exact_endpoints() -> None:
    rng = random.Random(42)
    start, end = (100.0, 300.0), (900.0, 300.0)
    zones = human_mouse._distortion_zones(800.0, rng)  # pyright: ignore[reportPrivateUsage]
    assert 1 <= len(zones) <= 3
    for t0, t1, _amp in zones:
        assert 0.12 <= t0 < t1 <= 0.88

    # Zero at endpoints, non-zero mid-flight inside each zone
    assert human_mouse._distortion_offset(0.0, zones) == 0.0  # pyright: ignore[reportPrivateUsage]
    assert human_mouse._distortion_offset(1.0, zones) == 0.0  # pyright: ignore[reportPrivateUsage]
    t0, t1, _ = zones[0]
    assert abs(human_mouse._distortion_offset((t0 + t1) / 2, zones)) > 0.5  # pyright: ignore[reportPrivateUsage]

    # Full path has exact endpoint and no discontinuous teleport spikes
    points = human_mouse._path(start, end, rng=random.Random(7))  # pyright: ignore[reportPrivateUsage]
    assert points[-1] == end
    step_dists = [
        math.hypot(points[i][0] - points[i - 1][0], points[i][1] - points[i - 1][1])
        for i in range(1, len(points))
    ]
    median_step = sorted(step_dists)[len(step_dists) // 2]
    assert max(step_dists) < max(35.0, median_step * 4.0)


def test_a_farther_or_smaller_target_takes_longer() -> None:
    fitts = human_mouse._fitts  # pyright: ignore[reportPrivateUsage]
    assert fitts(800, 20) > fitts(100, 20) > fitts(100, 200)


def test_2d_fitts_uses_average_of_width_and_height_and_empirical_range() -> None:
    fitts = human_mouse._fitts  # pyright: ignore[reportPrivateUsage]
    # W = (200 + 20) / 2 = 110 vs W = (200 + 200) / 2 = 200 -> thinner target takes longer
    thin_mean = sum(fitts(500, 200, 20, rng=random.Random(i)) for i in range(200)) / 200
    square_mean = sum(fitts(500, 200, 200, rng=random.Random(i)) for i in range(200)) / 200
    assert thin_mean > square_mean

    # Empirical constants a=0.10, b=0.14 with +-12% variance
    expected_base = 0.10 + 0.14 * math.log2(500 / 110 + 1.0)
    assert abs(thin_mean - expected_base) < 0.03
    sample = fitts(500, 200, 20, rng=random.Random(99))
    assert expected_base * 0.88 <= sample <= expected_base * 1.12


@pytest.mark.asyncio
async def test_a_click_travels_to_a_point_inside_the_element_and_presses_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(human_mouse.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(human_mouse, "_rest", AsyncMock())  # its tremor's timing isn't tested here
    locator, page = _locator({"x": 300, "y": 500, "width": 500, "height": 120})
    await human_mouse.human_click(locator)
    locator.click.assert_not_awaited()
    assert page.mouse.move.await_count >= 20  # a path, not a jump
    x, y = page.mouse.move.await_args_list[-1].args
    assert 302 <= x <= 798 and 502 <= y <= 618  # its last move lands inside, where it presses
    page.mouse.down.assert_awaited_once()
    page.mouse.up.assert_awaited_once()


@pytest.mark.asyncio
async def test_human_click_passes_height_to_travel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(human_mouse.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(human_mouse, "_rest", AsyncMock())
    seen: list[tuple[float, float | None]] = []

    async def _fake_travel(
        _page: object,
        _start: human_mouse.Point,
        _end: human_mouse.Point,
        width: float,
        height: float | None = None,
    ) -> None:
        seen.append((width, height))

    monkeypatch.setattr(human_mouse, "_travel", _fake_travel)
    locator, _page = _locator({"x": 100, "y": 100, "width": 240, "height": 44})
    await human_mouse.human_click(locator)
    assert seen == [(240.0, 44.0)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("box", "hit"),
    [
        (None, True),  # not laid out
        ({"x": -5, "y": 10, "width": 50, "height": 40}, True),  # partly off screen
        ({"x": 10, "y": 10, "width": 50, "height": 40}, False),  # something else on top of it
        (MagicMock(), True),  # won't be measured
    ],
)
async def test_one_it_cant_aim_at_gets_playwrights_own_click(box: object, hit: bool) -> None:
    locator, page = _locator(box, hit)
    await human_mouse.human_click(locator, timeout_ms=4000)
    locator.click.assert_awaited_once_with(timeout=4000)
    page.mouse.down.assert_not_awaited()


def test_sample_key_delay_matches_empirical_right_skewed_distribution() -> None:
    rng = random.Random(1234)
    samples = [human_mouse.sample_key_delay(rng) for _ in range(2000)]
    fast = sum(1 for d in samples if 0.03 <= d < 0.10) / len(samples)
    core = sum(1 for d in samples if 0.10 <= d < 0.20) / len(samples)
    tail = sum(1 for d in samples if 0.20 <= d <= 0.55) / len(samples)
    assert 0.18 <= fast <= 0.32
    assert 0.42 <= core <= 0.58
    assert 0.18 <= tail <= 0.32
    assert min(samples) >= 0.03
    assert max(samples) <= 0.55


@pytest.mark.asyncio
async def test_human_type_uses_keyboard_per_char_and_shift_enter_for_newlines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(human_mouse.asyncio, "sleep", _fake_sleep)
    page = MagicMock()
    page.keyboard = MagicMock(type=AsyncMock(), press=AsyncMock())
    locator = MagicMock(focus=AsyncMock(), press_sequentially=AsyncMock())

    await human_mouse.human_type(page, locator, "hi\nby", rng=random.Random(5))

    locator.focus.assert_awaited_once()
    assert [c.args[0] for c in page.keyboard.type.await_args_list] == ["h", "i", "b", "y"]
    page.keyboard.press.assert_awaited_once_with("Shift+Enter")
    assert len(sleeps) == 4
    assert all(0.03 <= s <= 0.55 for s in sleeps)


@pytest.mark.asyncio
async def test_human_type_locator_bound_uses_shift_enter_without_touching_page_keyboard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(human_mouse.asyncio, "sleep", AsyncMock())
    page = MagicMock()
    page.keyboard = MagicMock(type=AsyncMock(), press=AsyncMock())
    locator = MagicMock(press_sequentially=AsyncMock(), press=AsyncMock())

    await human_mouse.human_type(page, locator, "line one\nline two", locator_bound=True)

    page.keyboard.type.assert_not_awaited()
    page.keyboard.press.assert_not_awaited()
    assert [c.args[0] for c in locator.press_sequentially.await_args_list] == [
        "line one",
        "line two",
    ]
    locator.press.assert_awaited_once_with("Shift+Enter")


@pytest.mark.asyncio
async def test_human_type_rotates_session_profile_and_leaves_unfixed_typos_when_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(human_mouse.asyncio, "sleep", AsyncMock())

    class _Session:
        pass

    s1, s2, s3 = _Session(), _Session(), _Session()
    p1 = human_mouse.get_typing_profile(s1)
    p2 = human_mouse.get_typing_profile(s2)
    p3 = human_mouse.get_typing_profile(s3)
    assert human_mouse.get_typing_profile(s1) is p1
    unique_rates = {
        (p1.typo_rate, p1.unfixed_rate),
        (p2.typo_rate, p2.unfixed_rate),
        (p3.typo_rate, p3.unfixed_rate),
    }
    assert len(unique_rates) >= 2
    for prof in (p1, p2, p3):
        assert 0.032 <= prof.typo_rate <= 0.068
        assert 0.22 <= prof.unfixed_rate <= 0.44
    assert human_mouse.qwerty_neighbor("e", random.Random(1)) in "wrsd"

    prof = human_mouse.TypingProfile(
        typo_rate=0.5,
        unfixed_rate=0.33,
        delayed_notice_rate=0.3,
        speed_scale=1.0,
    )
    sample = "the camera slowly walking through the street because people really look around"

    page_strict = MagicMock()
    page_strict.keyboard = MagicMock(type=AsyncMock(), press=AsyncMock())
    loc = MagicMock(focus=AsyncMock(), press_sequentially=AsyncMock())
    typed_strict = await human_mouse.human_type(
        page_strict,
        loc,
        sample,
        allow_unfixed_typos=False,
        profile=prof,
        rng=random.Random(7),
    )
    assert typed_strict == sample
    assert any(c.args[0] == "Backspace" for c in page_strict.keyboard.press.await_args_list)

    page_free = MagicMock()
    page_free.keyboard = MagicMock(type=AsyncMock(), press=AsyncMock())
    typed_free = await human_mouse.human_type(
        page_free,
        loc,
        sample,
        allow_unfixed_typos=True,
        profile=prof,
        rng=random.Random(7),
    )
    assert typed_free != sample

    page_email = MagicMock()
    page_email.keyboard = MagicMock(type=AsyncMock(), press=AsyncMock())
    typed_email = await human_mouse.human_type(
        page_email,
        loc,
        "user@example.com 12345",
        allow_unfixed_typos=True,
        profile=prof,
        rng=random.Random(7),
    )
    assert typed_email == "user@example.com 12345"
