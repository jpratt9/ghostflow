"""Tests for local monthly Google Flow AI credit usage tracking."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from gflow_cli.data.credit_usage import (
    PLAN_MONTHLY_CREDITS,
    VideoCreditEvent,
    billing_cycle_window,
    estimate_video_credits,
    summarize_monthly_credits,
)
from gflow_cli.data.models import (
    AssetKind,
    AssetRecord,
    OperationAssetRole,
    OperationKind,
    OperationRecord,
    OperationStatus,
)
from gflow_cli.data.repository import DataRepository
from gflow_cli.data.store import DataStore
from gflow_cli.services.credit_usage import collect_credit_usage


def test_estimate_video_credits_matches_flow_schedule() -> None:
    # Omni 1.2 Flash: 3 cr/sec at 720p (default), 1 cr/sec at 360p
    assert estimate_video_credits("omni_1_2_flash", 6.0, "720p", tier="ultra") == 18
    assert estimate_video_credits("omni_1_2_flash", 6.0, None, tier="ultra") == 18
    assert estimate_video_credits("omni_1_2_flash", 10.0, "720p", tier="pro") == 30
    assert estimate_video_credits("omni_1_2_flash", 6.0, "360p", tier="ultra") == 6
    assert estimate_video_credits("omni_1_2_flash", 12.0, "720p", tier="ultra") == 36
    # Veo 3.1 Lite: 5 cr on Ultra, 10 cr on Pro/Plus/Free
    assert estimate_video_credits("veo_3_1_lite", 8.0, None, tier="ultra") == 5
    assert estimate_video_credits("veo_3_1_lite", 8.0, None, tier="pro") == 10
    # Legacy Veo 3.1 Fast / Quality
    assert estimate_video_credits("veo_3_1_fast", 8.0, None, tier="ultra") == 20
    assert estimate_video_credits("veo_3_1_quality", 8.0, None, tier="ultra") == 100
    # Plan limits
    assert PLAN_MONTHLY_CREDITS == {"free": 0, "plus": 200, "pro": 1000, "ultra": 25000}


def test_billing_cycle_window_and_summarize_monthly_credits() -> None:
    now = datetime(2026, 12, 18, 17, 0, tzinfo=UTC)
    start, end = billing_cycle_window(now, reset_day=1)
    assert start == datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    assert end == datetime(2027, 1, 1, 0, 0, tzinfo=UTC)

    # Custom reset day after current day -> cycle started previous month
    start2, end2 = billing_cycle_window(now, reset_day=25)
    assert start2 == datetime(2026, 11, 25, 0, 0, tzinfo=UTC)
    assert end2 == datetime(2026, 12, 25, 0, 0, tzinfo=UTC)

    events = [
        VideoCreditEvent("billpratt99", "omni_1_2_flash", datetime(2026, 11, 30, 23, 59, tzinfo=UTC), 6.0, "720p"),
        VideoCreditEvent("billpratt99", "omni_1_2_flash", datetime(2026, 12, 2, 10, 0, tzinfo=UTC), 6.0, "720p"),
        VideoCreditEvent("billpratt99", "veo_3_1_lite", datetime(2026, 12, 5, 10, 0, tzinfo=UTC), 8.0, None),
    ]
    summaries = summarize_monthly_credits(events, now=now, tier="ultra", reset_day=1)
    assert len(summaries) == 1
    s = summaries[0]
    assert s.profile == "billpratt99"
    assert s.videos == 2
    assert s.credits_used == 23  # 18 + 5 (Nov 30 excluded)
    assert s.monthly_limit == 25000
    assert s.by_model == {"omni_1_2_flash": 18, "veo_3_1_lite": 5}


def test_collect_credit_usage_reads_sqlite_catalog_and_ignores_failed_or_images(tmp_path: Path) -> None:
    db = tmp_path / "gflow.db"
    now = datetime(2026, 12, 18, 17, 0, tzinfo=UTC)

    # Nonexistent DB returns clean zero summary without creating DB
    empty = collect_credit_usage("billpratt99", tier="pro", db_path=db, now=now)
    assert not db.exists()
    assert empty["profiles"][0]["credits_used"] == 0
    assert empty["profiles"][0]["monthly_limit"] == 1000

    with DataStore.open(db) as store:
        repo = DataRepository(store)
        repo.upsert_profile("billpratt99", tmp_path / "profile_billpratt99")

        def _vid_asset(aid: str, mid: str, model: str, dur: float) -> AssetRecord:
            return AssetRecord(
                id=aid,
                profile_name="billpratt99",
                flow_project_id="p1",
                flow_media_id=mid,
                flow_workflow_id=None,
                flow_media_generation_id=None,
                kind=AssetKind.VIDEO,
                status="MEDIA_GENERATION_STATUS_SUCCESSFUL",
                model=model,
                aspect_ratio="9:16",
                width=None,
                height=None,
                duration_seconds=dur,
                seed=None,
                metadata_json={},
            )

        def _op(
            oid: str,
            cmd: str,
            mode: OperationKind,
            status: OperationStatus,
            model: str,
            ts: str,
        ) -> OperationRecord:
            return OperationRecord(
                id=oid,
                profile_name="billpratt99",
                flow_project_id="p1",
                command=cmd,
                mode=mode,
                status=status,
                flow_operation_id=None,
                flow_batch_id=None,
                prompt="test",
                prompt_hash=None,
                prompt_redacted=False,
                model=model,
                aspect_ratio="9:16",
                error_type=None,
                error_detail=None,
                started_at=ts,
                completed_at=ts,
            )

        # Succeeded 6s 360p Omni 1.2 Flash -> 6 credits
        repo.upsert_asset(_vid_asset("a1", "m1", "omni_1_2_flash", 6.0))
        repo.insert_operation(
            _op("op1", "video i2v", OperationKind.I2V, OperationStatus.SUCCEEDED, "omni_1_2_flash", "2026-12-10T12:00:00Z")
        )
        repo.link_operation_asset("op1", "a1", OperationAssetRole.OUTPUT, 0)
        repo.set_operation_metadata("op1", {"resolution": "360p"})

        # Succeeded Veo 3.1 Lite -> 10 credits on Pro, 5 on Ultra
        repo.upsert_asset(_vid_asset("a2", "m2", "veo_3_1_lite", 8.0))
        repo.insert_operation(
            _op("op2", "video i2v", OperationKind.I2V, OperationStatus.SUCCEEDED, "veo_3_1_lite", "2026-12-12T12:00:00Z")
        )
        repo.link_operation_asset("op2", "a2", OperationAssetRole.OUTPUT, 0)

        # Failed video (refunded by Flow) -> must NOT count
        repo.insert_operation(
            _op("op3", "video i2v", OperationKind.I2V, OperationStatus.FAILED, "omni_1_2_flash", "2026-12-13T12:00:00Z")
        )

        # Succeeded image -> 0 credits, must NOT count as video
        repo.insert_operation(
            _op("op4", "image t2i", OperationKind.T2I, OperationStatus.SUCCEEDED, "NARWHAL", "2026-12-14T12:00:00Z")
        )

    pro_res = collect_credit_usage("billpratt99", tier="pro", db_path=db, now=now)
    assert pro_res["profiles"][0]["videos"] == 2
    assert pro_res["profiles"][0]["credits_used"] == 16  # 6 (360p) + 10 (pro veo lite)
    assert pro_res["profiles"][0]["used_pct"] == 1.6

    ultra_res = collect_credit_usage("billpratt99", tier="ultra", db_path=db, now=now)
    assert ultra_res["profiles"][0]["credits_used"] == 11  # 6 (360p) + 5 (ultra veo lite)
