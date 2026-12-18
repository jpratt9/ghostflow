"""Local monthly Google Flow AI credit usage estimated from gflow's SQLite catalog.

Zero network / API calls: sums succeeded Flow video generations recorded in ``gflow.db``
within the current monthly billing cycle using Flow's credit schedule in
:mod:`gflow_cli.api.model_catalog`.

Google One / Flow monthly AI credit pools (on top of the 50/day free baseline):
  - free:  0 monthly credits
  - plus:  200 monthly credits
  - pro:   1,000 monthly credits
  - ultra: 25,000 monthly credits
"""

from __future__ import annotations

import calendar
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from gflow_cli.api.model_catalog import CREDIT_COSTS

PLAN_MONTHLY_CREDITS: dict[str, int] = {
    "free": 0,
    "plus": 200,
    "pro": 1000,
    "ultra": 25000,
}

PLAN_DAILY_FREE_CREDITS = 50

PLAN_TIER_ID: dict[str, int] = {
    "free": 1,
    "plus": 2,
    "pro": 2,
    "ultra": 3,
}

_DEFAULT_OMNI_SECONDS = 6


@dataclass(frozen=True)
class VideoCreditEvent:
    """One succeeded Flow video generation recorded in gflow's local catalog."""

    profile: str
    model: str
    at: datetime
    duration_seconds: float | None = None
    resolution: str | None = None


@dataclass(frozen=True)
class MonthlyCreditSummary:
    """Estimated monthly Flow AI credit usage for one profile."""

    profile: str
    tier: str
    credits_used: int
    monthly_limit: int
    used_pct: float
    videos: int
    by_model: dict[str, int]
    cycle_start: datetime
    resets_at: datetime


def normalize_tier(tier: str | None) -> str:
    """Normalize a plan tier name ('free' | 'plus' | 'pro' | 'ultra')."""
    key = (tier or "ultra").strip().lower()
    return key if key in PLAN_MONTHLY_CREDITS else "ultra"


def estimate_video_credits(
    model: str,
    duration_seconds: float | None = None,
    resolution: str | None = None,
    *,
    tier: str = "ultra",
) -> int:
    """Estimate Flow AI credits spent on one succeeded video clip from model_catalog.CREDIT_COSTS."""
    norm_tier = normalize_tier(tier)
    tier_id = PLAN_TIER_ID[norm_tier]
    m = (model or "").strip().lower()
    is_360 = (resolution or "").strip().lower() == "360p"
    sec = max(1, round(duration_seconds)) if duration_seconds and duration_seconds > 0 else _DEFAULT_OMNI_SECONDS

    if m in {"omni_1_2_flash", "macaron_cookie", "omni-1.2-flash"}:
        suffix = "_360p" if is_360 else ""
        key = f"macaron_cookie_t2v_{sec}s{suffix}"
        cost = (CREDIT_COSTS.get(key) or {}).get(tier_id)
        if isinstance(cost, int):
            return cost
        return sec * (1 if is_360 else 3)

    if m in {"omni_flash", "abra", "omni-1.1-flash"}:
        suffix = "_360p" if is_360 else ""
        key = f"abra_t2v_{sec}s{suffix}"
        cost = (CREDIT_COSTS.get(key) or {}).get(tier_id)
        if isinstance(cost, int):
            return cost
        return max(1, round(sec * (0.75 if is_360 else 1.5)))

    if m in {"veo_3_1_lite", "veo_3_1_lite_lower_priority", "veo-lite", "veo_3_1_t2v_lite"}:
        cost = CREDIT_COSTS["veo_3_1_t2v_lite"].get(tier_id)
        return int(cost) if isinstance(cost, int) else 10

    if m in {"veo_3_1_fast", "veo_3_1_t2v_fast", "veo_3_fast"}:
        cost = CREDIT_COSTS["veo_3_1_t2v_fast"].get(2)
        return int(cost) if isinstance(cost, int) else 20

    if m in {"veo_3_1_quality", "veo_3_1_t2v", "veo_3_quality"}:
        cost = CREDIT_COSTS["veo_3_1_t2v"].get(tier_id)
        return int(cost) if isinstance(cost, int) else 100

    return 0


def _clamped_day(year: int, month: int, day: int) -> int:
    return min(max(1, day), calendar.monthrange(year, month)[1])


def billing_cycle_window(now: datetime, *, reset_day: int = 1) -> tuple[datetime, datetime]:
    """Return ``(cycle_start, resets_at)`` in UTC for the monthly billing cycle containing ``now``."""
    cur = now.astimezone(UTC) if now.tzinfo is not None else now.replace(tzinfo=UTC)
    this_month_reset = datetime(
        cur.year,
        cur.month,
        _clamped_day(cur.year, cur.month, reset_day),
        tzinfo=UTC,
    )
    if cur >= this_month_reset:
        start = this_month_reset
        next_year = cur.year + (1 if cur.month == 12 else 0)
        next_month = 1 if cur.month == 12 else cur.month + 1
        end = datetime(next_year, next_month, _clamped_day(next_year, next_month, reset_day), tzinfo=UTC)
    else:
        end = this_month_reset
        prev_year = cur.year - (1 if cur.month == 1 else 0)
        prev_month = 12 if cur.month == 1 else cur.month - 1
        start = datetime(prev_year, prev_month, _clamped_day(prev_year, prev_month, reset_day), tzinfo=UTC)
    return start, end


def summarize_monthly_credits(
    events: Iterable[VideoCreditEvent],
    *,
    now: datetime,
    tier: str = "ultra",
    reset_day: int = 1,
    profiles: Iterable[str] = (),
) -> list[MonthlyCreditSummary]:
    """Aggregate monthly Flow credit usage per profile for the active billing cycle."""
    norm_tier = normalize_tier(tier)
    limit = PLAN_MONTHLY_CREDITS[norm_tier]
    start, end = billing_cycle_window(now, reset_day=reset_day)

    totals: dict[str, int] = {p: 0 for p in profiles}
    videos: dict[str, int] = {p: 0 for p in profiles}
    by_model: dict[str, dict[str, int]] = {p: {} for p in profiles}

    for ev in events:
        at = ev.at.astimezone(UTC) if ev.at.tzinfo is not None else ev.at.replace(tzinfo=UTC)
        if at < start or at >= end:
            continue
        cost = estimate_video_credits(
            ev.model,
            duration_seconds=ev.duration_seconds,
            resolution=ev.resolution,
            tier=norm_tier,
        )
        totals[ev.profile] = totals.get(ev.profile, 0) + cost
        videos[ev.profile] = videos.get(ev.profile, 0) + 1
        model_map = by_model.setdefault(ev.profile, {})
        model_map[ev.model] = model_map.get(ev.model, 0) + cost

    summaries: list[MonthlyCreditSummary] = []
    for prof in sorted(totals):
        used = totals[prof]
        pct = round(min(100.0, (used / limit) * 100.0), 1) if limit > 0 else 0.0
        summaries.append(
            MonthlyCreditSummary(
                profile=prof,
                tier=norm_tier,
                credits_used=used,
                monthly_limit=limit,
                used_pct=pct,
                videos=videos.get(prof, 0),
                by_model=dict(sorted(by_model.get(prof, {}).items(), key=lambda item: -item[1])),
                cycle_start=start,
                resets_at=end,
            )
        )
    return summaries
