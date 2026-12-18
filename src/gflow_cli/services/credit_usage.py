"""Local monthly Flow AI credit usage payload for CLI and external trackers (zero API calls)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gflow_cli import paths
from gflow_cli.config import get_settings
from gflow_cli.data.credit_usage import (
    PLAN_DAILY_FREE_CREDITS,
    PLAN_MONTHLY_CREDITS,
    billing_cycle_window,
    normalize_tier,
    summarize_monthly_credits,
)
from gflow_cli.data.queries import video_credit_events

_NOTE = (
    "Counts succeeded Flow video generations recorded locally in gflow.db (zero API calls). "
    "Images spend daily quota, not credits. Web-app generations on other machines are not included."
)


def collect_credit_usage(
    profile: str | None = None,
    *,
    tier: str = "ultra",
    reset_day: int = 1,
    db_path: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return local monthly Flow AI credit usage for one profile or all catalogued profiles."""
    cur = now or datetime.now(UTC)
    norm_tier = normalize_tier(tier)
    start, end = billing_cycle_window(cur, reset_day=reset_day)
    target = db_path or paths.env_db_path() or get_settings().resolved_db_path()
    events = video_credit_events(db_path=target, profile=profile, since=start)
    seed_profiles = (profile,) if profile else ()
    summaries = summarize_monthly_credits(
        events,
        now=cur,
        tier=norm_tier,
        reset_day=reset_day,
        profiles=seed_profiles,
    )
    return {
        "tier": norm_tier,
        "monthly_limit": PLAN_MONTHLY_CREDITS[norm_tier],
        "daily_free_credits": PLAN_DAILY_FREE_CREDITS,
        "cycle_start": start.isoformat(),
        "resets_at": end.isoformat(),
        "profiles": [
            {
                "profile": s.profile,
                "tier": s.tier,
                "credits_used": s.credits_used,
                "monthly_limit": s.monthly_limit,
                "used_pct": s.used_pct,
                "videos": s.videos,
                "by_model": s.by_model,
                "cycle_start": s.cycle_start.isoformat(),
                "resets_at": s.resets_at.isoformat(),
            }
            for s in summaries
        ],
        "note": _NOTE,
    }
