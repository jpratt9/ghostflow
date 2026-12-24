"""A person's mouse on a Playwright page: the clicks on Flow's fields before typing, and its submit.

Playwright's own click jumps the pointer to the element's exact centre and presses and releases in
the same instant. This click is modelled on the human mouse in musescore-harvester's captcha solver:
- the pointer travels a curved path to a random point inside the element, drawn about its middle:
  a cubic Bezier bowed to one side, eased by a minimum-jerk profile and timed by Fitts' law;
- on a long move it overshoots a little and comes back;
- it shakes slightly at the ends of a move;
- it rests on the target with a small, smooth tremor for a reaction time, then presses, holds and
  releases.
CDP keeps no pointer position Playwright can read, so each page's is kept here.

An element that isn't laid out on screen, or that something covers where it's aimed at, gets
Playwright's own click, which waits for it, scrolls to it and checks it.
"""

# ruff: noqa: S311 - pointer jitter and timing, not cryptography

from __future__ import annotations

import asyncio
import inspect
import math
import random
import secrets
from dataclasses import dataclass
from typing import Any

Point = tuple[float, float]
DistortionZone = tuple[float, float, float]

_POINTER: dict[int, Point] = {}  # each page's pointer, by id(page)
_HIT = (
    "(el, [x, y]) => { const t = document.elementFromPoint(x, y);"
    " return !!t && (el === t || el.contains(t)); }"
)


def _fitts(
    distance: float,
    width: float,
    height: float | None = None,
    *,
    rng: random.Random | None = None,
) -> float:
    """Seconds a move of `distance` px onto a target takes (2D Fitts' law).

    Uses effective target size W = (width + height) / 2 when `height` is provided
    and empirically-grounded pointing constants (a=0.10, b=0.14) with +-12%
    per-move natural variance.
    """
    r = rng or random
    eff = width if height is None else (width + height) / 2.0
    base = 0.10 + 0.14 * math.log2(max(1.0, distance) / max(1.0, eff) + 1.0)
    return base * r.uniform(0.88, 1.12)


def _min_jerk(t: float) -> float:
    return t * t * t * (10 - 15 * t + 6 * t * t)


def _bezier(p0: float, p1: float, p2: float, p3: float, s: float) -> float:
    return (1 - s) ** 3 * p0 + 3 * (1 - s) ** 2 * s * p1 + 3 * (1 - s) * s * s * p2 + s**3 * p3


def _distortion_zones(dist: float, rng: random.Random | None = None) -> list[DistortionZone]:
    """Generate 1-3 smooth mid-flight distortion zones strictly inside [0.12, 0.88]."""
    r = rng or random
    scale = min(1.8, max(0.7, dist / 400.0))
    zones: list[DistortionZone] = []
    for _ in range(r.randint(1, 3)):
        span = r.uniform(0.14, 0.34)
        t0 = r.uniform(0.12, max(0.12, 0.88 - span))
        t1 = min(0.88, t0 + span)
        amp = r.uniform(2.0, 7.0) * scale * r.choice((-1.0, 1.0))
        zones.append((t0, t1, amp))
    return zones


def _distortion_offset(t: float, zones: list[DistortionZone]) -> float:
    """C1-smooth raised-cosine perpendicular offset across active distortion zones."""
    total = 0.0
    for t0, t1, amp in zones:
        if t0 < t < t1:
            u = (t - t0) / (t1 - t0)
            total += amp * (math.sin(math.pi * u) ** 2)
    return total


def _path(
    start: Point,
    end: Point,
    *,
    rng: random.Random | None = None,
) -> list[Point]:
    """The points of one curved move from `start` to `end`, the last exactly `end`."""
    r = rng or random
    (x0, y0), (x3, y3) = start, end
    dx, dy = x3 - x0, y3 - y0
    dist = math.hypot(dx, dy) or 1.0
    px, py = -dy / dist, dx / dist  # perpendicular to the move, to bow it to one side
    bow = r.uniform(0.08, 0.22) * dist * r.choice((-1, 1))
    jitter = r.uniform(8, 25)

    def control(lo: float, hi: float, bend: float) -> Point:
        return (
            x0 + dx * r.uniform(lo, hi) + px * bow * bend + r.uniform(-jitter, jitter),
            y0 + dy * r.uniform(lo, hi) + py * bow * bend + r.uniform(-jitter, jitter),
        )

    (x1, y1), (x2, y2) = control(0.10, 0.25, 1.0), control(0.55, 0.75, 0.5)
    zones = _distortion_zones(dist, r)
    steps = max(20, min(120, int(dist / 6)))
    points = []
    for i in range(1, steps + 1):
        t = i / steps
        s = _min_jerk(t)
        offset = _distortion_offset(t, zones)
        points.append(
            (
                _bezier(x0, x1, x2, x3, s) + px * offset,
                _bezier(y0, y1, y2, y3, s) + py * offset,
            )
        )
    points[-1] = end
    return points


async def _walk(page: Any, points: list[Point], seconds: float) -> None:
    pause = seconds / len(points)
    for x, y in points:
        await page.mouse.move(x, y)
        await asyncio.sleep(max(0.005, pause + random.uniform(-0.002, 0.002)))
    _POINTER[id(page)] = points[-1]


async def _travel(
    page: Any,
    start: Point,
    end: Point,
    width: float,
    height: float | None = None,
) -> None:
    """A move from `start` onto `end`, a target `width` x `height` px: on a long one, 70% of the
    time, a little past it and back, in the time 2D Fitts' law gives the whole."""
    dx, dy = end[0] - start[0], end[1] - start[1]
    if math.hypot(dx, dy) > 50 and random.random() < 0.7:
        past = (end[0] + dx * random.uniform(0.03, 0.12), end[1] + dy * random.uniform(0.03, 0.12))
        seconds = _fitts(math.hypot(past[0] - start[0], past[1] - start[1]), width, height)
        await _walk(page, _path(start, past), 0.85 * seconds)
        await _walk(page, _path(past, end), 0.15 * seconds)
    else:
        await _walk(page, _path(start, end), _fitts(math.hypot(dx, dy), width, height))


async def _rest(page: Any, at: Point, seconds: float) -> None:
    """The hand resting on `at` for `seconds`: a small, smooth tremor (an Ornstein-Uhlenbeck
    wobble of about 1 px), then still on it."""
    off_x = off_y = 0.0
    loop = asyncio.get_running_loop()
    until = loop.time() + seconds
    while loop.time() < until:
        off_x += -8 * off_x * 0.014 + math.sqrt(2 * 8 * 0.014) * random.gauss(0, 1)
        off_y += -8 * off_y * 0.014 + math.sqrt(2 * 8 * 0.014) * random.gauss(0, 1)
        await page.mouse.move(at[0] + off_x, at[1] + off_y)
        await asyncio.sleep(0.014 + random.uniform(0, 0.006))
    await page.mouse.move(*at)


def _lognormal(median: float, sigma: float, low: float, high: float) -> float:
    return min(high, max(low, random.lognormvariate(math.log(median), sigma)))


def _aim(start: float, span: float) -> float:
    """A point across [start, start + span], drawn about its middle (sigma a quarter of it),
    2 px inside its edges."""
    middle = random.gauss(start + span / 2, max(1.0, span / 4))
    return min(start + span - 2, max(start + 2, middle))


async def _target(locator: Any) -> tuple[Point, float, float, list[float]] | None:
    """Where to click `locator`, its width/height and the viewport's size; None when it isn't laid
    out on screen, something else is under the point aimed at, or it won't be measured at all."""
    try:
        box = await locator.bounding_box()
        if not isinstance(box, dict) or box["width"] <= 4 or box["height"] <= 4:
            return None
        view = await locator.page.evaluate("() => [innerWidth, innerHeight]")
        if not (
            box["x"] >= 0
            and box["y"] >= 0
            and box["x"] + box["width"] <= view[0]
            and box["y"] + box["height"] <= view[1]
        ):
            return None
        target = (_aim(box["x"], box["width"]), _aim(box["y"], box["height"]))
        if not await locator.evaluate(_HIT, list(target)):
            return None
        return target, float(box["width"]), float(box["height"]), view
    except Exception:  # noqa: BLE001 - Playwright's own click then says what's wrong with it
        return None


async def human_click(locator: Any, *, timeout_ms: float | None = None) -> None:
    """`locator` clicked as a person clicks it (the module's docstring says how); Playwright's own
    click when it isn't on screen to aim at, or something else is under the point aimed at."""
    aimed = await _target(locator)
    if aimed is None:
        await locator.click(**({"timeout": timeout_ms} if timeout_ms else {}))
        return
    target, width, height, view = aimed
    page = locator.page
    start = _POINTER.get(id(page)) or (
        random.uniform(0.2, 0.8) * view[0],
        random.uniform(0.3, 0.9) * view[1],
    )
    await _travel(page, start, target, width, height)
    if random.random() < 0.6:
        await _rest(page, target, random.uniform(0.15, 0.5))  # looking it over
    await _rest(page, target, _lognormal(0.20, 0.30, 0.08, 0.6))  # the reaction before the press
    await asyncio.sleep(random.uniform(0.02, 0.05))
    await page.mouse.down()
    await asyncio.sleep(_lognormal(0.09, 0.30, 0.04, 0.3))
    await page.mouse.up()


def sample_key_delay(rng: random.Random | None = None) -> float:
    """Sample an inter-keystroke delay (seconds) from an empirical right-skewed
    human typing distribution:
      - ~25% fast: 0.03-0.10s
      - ~50% core: 0.10-0.20s
      - ~18% slower: 0.20-0.32s
      - ~7% hesitation tail: 0.32-0.55s
    """
    r = rng or random
    u = r.random()
    if u < 0.25:
        return r.uniform(0.03, 0.10)
    if u < 0.75:
        return r.uniform(0.10, 0.20)
    if u < 0.93:
        return r.uniform(0.20, 0.32)
    return r.uniform(0.32, 0.55)


def _has_async_method(obj: Any, attr: str) -> bool:
    fn = getattr(obj, attr, None)
    return fn is not None and inspect.iscoroutinefunction(fn)


_QWERTY_SAME_ROW: dict[str, str] = {
    "q": "w", "w": "qe", "e": "wr", "r": "et", "t": "ry",
    "y": "tu", "u": "yi", "i": "uo", "o": "ip", "p": "o",
    "a": "s", "s": "ad", "d": "sf", "f": "dg", "g": "fh",
    "h": "gj", "j": "hk", "k": "jl", "l": "k",
    "z": "x", "x": "zc", "c": "xv", "v": "cb", "b": "vn",
    "n": "bm", "m": "n",
}
_QWERTY_ADJ_ROW: dict[str, str] = {
    "q": "as", "w": "asd", "e": "sd", "r": "df", "t": "fg",
    "y": "gh", "u": "hj", "i": "jk", "o": "kl", "p": "l",
    "a": "qwz", "s": "qwezx", "d": "werxc", "f": "ertcv", "g": "rtyvb",
    "h": "tyubn", "j": "yuinm", "k": "uiom", "l": "iop",
    "z": "as", "x": "sd", "c": "df", "v": "fg", "b": "gh",
    "n": "hj", "m": "jk",
}
COMMON_MISSPELLINGS: dict[str, str] = {
    "the": "teh", "and": "adn", "with": "wiht", "from": "fomr",
    "that": "taht", "this": "htis", "have": "ahve", "because": "becuase",
    "definitely": "definately", "separate": "seperate", "receive": "recieve",
    "different": "diffrent", "through": "thruogh", "around": "aroudn",
    "really": "realy", "people": "poeple", "something": "somethign",
    "without": "wihtout", "before": "befroe", "should": "shoudl",
    "would": "woudl", "could": "coudl", "about": "abuot", "their": "thier",
    "there": "tehre", "where": "wehre", "which": "whcih", "while": "whlie",
    "first": "fisrt", "still": "sitll", "right": "rihgt", "light": "lihgt",
    "slowly": "slwoly", "camera": "camrea", "standing": "stadning",
    "walking": "wakling", "looking": "loooking", "background": "backround",
    "street": "stret", "window": "widnow", "between": "betwen",
    "always": "alwyas", "never": "nevre", "going": "goign", "other": "otehr",
    "after": "atfer", "under": "udner", "again": "agian", "just": "jsut",
    "like": "liek", "make": "maek", "time": "tiem", "back": "bcak",
    "into": "inot", "over": "ovre", "only": "olny", "very": "vrey",
    "good": "godo", "more": "mroe", "some": "smoe", "what": "waht",
    "when": "wehn", "they": "tehy", "them": "tehm", "been": "bene",
    "your": "yuor",
}


@dataclass(frozen=True)
class TypingProfile:
    """Per-session typing cadence & typo rates rotated randomly between sessions."""

    typo_rate: float
    unfixed_rate: float
    delayed_notice_rate: float
    speed_scale: float


def get_typing_profile(
    session: Any,
    rng: random.Random | None = None,
) -> TypingProfile:
    """Return the `TypingProfile` bound to `session`, rolling a fresh one once
    per session via `secrets.SystemRandom()` when absent."""
    existing = getattr(session, "_typing_profile", None)
    if isinstance(existing, TypingProfile):
        return existing
    r = rng if rng is not None else secrets.SystemRandom()
    profile = TypingProfile(
        typo_rate=r.uniform(0.032, 0.068),
        unfixed_rate=r.uniform(0.22, 0.44),
        delayed_notice_rate=r.uniform(0.20, 0.40),
        speed_scale=r.uniform(0.85, 1.18),
    )
    try:
        session._typing_profile = profile  # noqa: SLF001
    except (AttributeError, TypeError):
        pass
    return profile


def qwerty_neighbor(ch: str, rng: random.Random | None = None) -> str:
    """Return a realistic QWERTY-adjacent key slip (75% same-row, 25% adjacent-row)."""
    r = rng or random
    low = ch.lower()
    same = _QWERTY_SAME_ROW.get(low)
    adj = _QWERTY_ADJ_ROW.get(low)
    if not same and not adj:
        return r.choice("abcdefghijklmnopqrstuvwxyz")
    if same and adj:
        pool = same if r.random() < 0.75 else adj
    else:
        pool = same or adj or "abcdefghijklmnopqrstuvwxyz"
    wrong = r.choice(pool)
    return wrong.upper() if ch.isupper() else wrong


def _match_word_case(source: str, replacement: str) -> str:
    if source.isupper():
        return replacement.upper()
    if source[:1].isupper() and source[1:].islower():
        return replacement[:1].upper() + replacement[1:]
    return replacement


_OUTER_PUNCT = ".,!?;:()\"'"


def _token_bounds(text: str, idx: int) -> tuple[int, int]:
    start = idx
    while start > 0 and not text[start - 1].isspace():
        start -= 1
    end = idx + 1
    while end < len(text) and not text[end].isspace():
        end += 1
    while start < end and text[start] in _OUTER_PUNCT:
        start += 1
    while end > start and text[end - 1] in _OUTER_PUNCT:
        end -= 1
    return (start, end)


def _is_plain_alpha_word(text: str, idx: int) -> bool:
    if not text[idx].isalpha():
        return False
    start, end = _token_bounds(text, idx)
    if not (start <= idx < end):
        return False
    word = text[start:end]
    return len(word) >= 2 and word.isalpha() and not word.isupper()


def _word_span_at(text: str, idx: int) -> tuple[int, int] | None:
    if not text[idx].isalpha():
        return None
    start, end = _token_bounds(text, idx)
    if start != idx:
        return None
    word = text[start:end]
    if len(word) < 2 or not word.isalpha() or word.isupper():
        return None
    return (start, end)


def _scaled_delay(profile: TypingProfile, rng: random.Random | None = None) -> float:
    return min(0.55, max(0.03, sample_key_delay(rng) * profile.speed_scale))


async def human_type(
    page: Any,
    locator: Any,
    text: str,
    *,
    click_first: bool = False,
    clear: bool = False,
    multiline_shift_enter: bool = True,
    locator_bound: bool = False,
    typos: bool = True,
    allow_unfixed_typos: bool = False,
    profile: TypingProfile | None = None,
    rng: random.Random | None = None,
) -> str:
    """Type `text` into `locator` using empirical right-skewed human inter-keystroke
    delays and session-rotating realistic typos (QWERTY-adjacent slips,
    transpositions, double-taps, omissions, word-level common misspellings, and
    delayed backspace corrections).

    - Uses `page.keyboard.type` / `page.keyboard.press` per character when the page
      exposes an async keyboard (real Playwright pages and full mocks).
    - Newlines are sent as `Shift+Enter` when `multiline_shift_enter=True` so
      multi-line composers do not accidentally submit.
    - When `locator_bound=True` (e.g. dual-composer Slate editors where page-global
      keyboard calls could follow a late focus bounce), all keystrokes stay bound
      to `locator` via `press_sequentially` / `press("Shift+Enter")`.
    - Unfixed typos are only left when `allow_unfixed_typos=True` and strictly
      inside plain alphabetic words (with session-rotating probability ~33%).
    Returns the actually typed text.
    """
    r = rng or random
    prof = profile or get_typing_profile(page, rng)
    if click_first:
        await human_click(locator)
    if clear:
        await locator.fill("")
    if not text:
        return ""

    if locator_bound:
        if "\n" in text and multiline_shift_enter:
            lines = text.split("\n")
            for idx, line in enumerate(lines):
                if line:
                    await locator.press_sequentially(line)
                if idx < len(lines) - 1:
                    await locator.press("Shift+Enter")
                    await asyncio.sleep(_scaled_delay(prof, r))
        elif len(text) <= 80:
            for idx, ch in enumerate(text):
                await locator.press_sequentially(ch)
                if idx < len(text) - 1:
                    await asyncio.sleep(_scaled_delay(prof, r))
        else:
            await locator.press_sequentially(text)
        return text

    keyboard = getattr(page, "keyboard", None)
    if keyboard is not None and _has_async_method(keyboard, "type"):
        if not click_first and _has_async_method(locator, "focus"):
            await locator.focus()
        can_backspace = _has_async_method(keyboard, "press")
        out: list[str] = []
        i = 0
        n = len(text)
        while i < n:
            if typos and can_backspace:
                span = _word_span_at(text, i)
                if span is not None:
                    word = text[span[0]:span[1]]
                    misspelled = COMMON_MISSPELLINGS.get(word.lower())
                    if misspelled and r.random() < prof.typo_rate:
                        wrong_word = _match_word_case(word, misspelled)
                        leave_unfixed = allow_unfixed_typos and r.random() < prof.unfixed_rate
                        for wch in wrong_word:
                            await keyboard.type(wch)
                            await asyncio.sleep(_scaled_delay(prof, r))
                        if leave_unfixed:
                            out.append(wrong_word)
                        else:
                            await asyncio.sleep(r.uniform(0.16, 0.34))
                            diff = 0
                            while (
                                diff < len(word)
                                and diff < len(wrong_word)
                                and word[diff] == wrong_word[diff]
                            ):
                                diff += 1
                            for _ in range(len(wrong_word) - diff):
                                await keyboard.press("Backspace")
                                await asyncio.sleep(r.uniform(0.06, 0.14))
                            for wch in word[diff:]:
                                await keyboard.type(wch)
                                await asyncio.sleep(_scaled_delay(prof, r))
                            out.append(word)
                        i = span[1]
                        continue

            ch = text[i]
            if ch == "\n":
                key = "Shift+Enter" if multiline_shift_enter else "Enter"
                if can_backspace:
                    await keyboard.press(key)
                else:
                    await keyboard.type(ch)
                out.append(ch)
                if i < n - 1:
                    await asyncio.sleep(_scaled_delay(prof, r))
                i += 1
                continue

            can_leave = allow_unfixed_typos and _is_plain_alpha_word(text, i)
            if (
                typos
                and can_backspace
                and ch.isalpha()
                and i < n - 1
                and r.random() < prof.typo_rate
            ):
                leave_unfixed = can_leave and r.random() < prof.unfixed_rate
                kind = r.random()

                if (
                    kind < 0.25
                    and text[i + 1].isalpha()
                    and ch.lower() != text[i + 1].lower()
                ):
                    nxt = text[i + 1]
                    await keyboard.type(nxt)
                    await asyncio.sleep(_scaled_delay(prof, r))
                    await keyboard.type(ch)
                    if leave_unfixed:
                        out.append(nxt + ch)
                    else:
                        await asyncio.sleep(r.uniform(0.15, 0.30))
                        await keyboard.press("Backspace")
                        await asyncio.sleep(r.uniform(0.06, 0.14))
                        await keyboard.press("Backspace")
                        await asyncio.sleep(r.uniform(0.08, 0.16))
                        await keyboard.type(ch)
                        await asyncio.sleep(_scaled_delay(prof, r))
                        await keyboard.type(nxt)
                        out.append(ch + nxt)
                    if i + 2 < n:
                        await asyncio.sleep(_scaled_delay(prof, r))
                    i += 2
                    continue

                if kind < 0.37:
                    await keyboard.type(ch)
                    await asyncio.sleep(r.uniform(0.04, 0.10))
                    await keyboard.type(ch)
                    if leave_unfixed:
                        out.append(ch + ch)
                    else:
                        await asyncio.sleep(r.uniform(0.14, 0.28))
                        await keyboard.press("Backspace")
                        out.append(ch)
                    if i + 1 < n:
                        await asyncio.sleep(_scaled_delay(prof, r))
                    i += 1
                    continue

                if kind < 0.45 and leave_unfixed:
                    i += 1
                    continue

                wrong = qwerty_neighbor(ch, r)
                await keyboard.type(wrong)
                if leave_unfixed:
                    out.append(wrong)
                    if i + 1 < n:
                        await asyncio.sleep(_scaled_delay(prof, r))
                    i += 1
                    continue

                if r.random() < prof.delayed_notice_rate and i + 1 < n and text[i + 1] != "\n":
                    extra_n = min(r.randint(1, 2), n - (i + 1))
                    extra = text[i + 1:i + 1 + extra_n].split("\n", 1)[0]
                    if extra:
                        for ech in extra:
                            await keyboard.type(ech)
                            await asyncio.sleep(_scaled_delay(prof, r))
                        await asyncio.sleep(r.uniform(0.16, 0.34))
                        for _ in range(1 + len(extra)):
                            await keyboard.press("Backspace")
                            await asyncio.sleep(r.uniform(0.06, 0.14))
                        for rch in ch + extra:
                            await keyboard.type(rch)
                            await asyncio.sleep(_scaled_delay(prof, r))
                        out.append(ch + extra)
                        i += 1 + len(extra)
                        continue

                await asyncio.sleep(r.uniform(0.14, 0.28))
                await keyboard.press("Backspace")
                await asyncio.sleep(r.uniform(0.08, 0.18))

            await keyboard.type(ch)
            out.append(ch)
            if i < n - 1:
                await asyncio.sleep(_scaled_delay(prof, r))
            i += 1
        return "".join(out)

    # Lightweight stub fallback (e.g. unit-test SimpleNamespace without page.keyboard).
    if "\n" in text and multiline_shift_enter and _has_async_method(locator, "press"):
        lines = text.split("\n")
        for idx, line in enumerate(lines):
            if line:
                await locator.press_sequentially(line)
            if idx < len(lines) - 1:
                await locator.press("Shift+Enter")
    else:
        await locator.press_sequentially(text)
    return text
