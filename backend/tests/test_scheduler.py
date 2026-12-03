"""Tests for Kiki's scheduled task capability (cron parser, scheduler, agent tools & REST API)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
import pytest

from app.adapters.base import AdapterContext, AdapterInfo, AdapterResult, HeavyTaskAdapter
from app.adapters.registry import AdapterRegistry
from app.config import Settings
from app.db import Database
from app.main import create_app
from app.scheduler import CronExpression, TaskScheduler, compute_next_run_at, format_utc_iso
from app.sse import EventBus
from app.task_manager import TaskManager
from app.tools import WorkspaceToolExecutor
from app.workspace import WorkspaceManager


class _InstantStubAdapter(HeavyTaskAdapter):
    agent_type = "internal_agent"
    display_name = "Stub Agent"
    vendor = "Test"
    description = "Instant stub adapter for scheduler tests"

    def __init__(self, *, hold_event: Optional[asyncio.Event] = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.hold_event = hold_event

    def probe(self) -> AdapterInfo:
        return AdapterInfo(
            id=self.agent_type,
            name=self.display_name,
            vendor=self.vendor,
            description=self.description,
            category="builtin",
            available=True,
            binary_path="in-process",
            install_hint="",
            default_model="stub",
            models={"medium": "stub"},
        )

    async def execute(self, ctx: AdapterContext) -> AdapterResult:
        self.calls.append({"run_id": ctx.run_id, "topic_id": ctx.topic_id, "prompt": ctx.user_content})
        if self.hold_event is not None:
            await self.hold_event.wait()
        return AdapterResult(summary=f"已完成定时任务：{ctx.user_content}", model_used="stub")


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        gemini_api_key="",
        gemini_model="gemini-3.8-flash",
        database_path=tmp_path / "kiki.db",
        artifacts_dir=tmp_path / "artifacts",
        workspace_root=tmp_path / "workspace",
        auth_username="",
        auth_password_hash="",
        auth_users="",
        api_token="",
    )


def test_cron_expression_parsing_and_next_run() -> None:
    # Daily 09:00 Asia/Shanghai == 01:00 UTC
    cron = CronExpression.parse("0 9 * * *")
    base = datetime(2026, 12, 3, 0, 30, tzinfo=timezone.utc)  # 08:30 Shanghai
    nxt = cron.next_after(base, "Asia/Shanghai")
    assert nxt == datetime(2026, 12, 3, 1, 0, tzinfo=timezone.utc)

    # After 09:00 Shanghai -> next day 09:00 Shanghai
    base2 = datetime(2026, 12, 3, 1, 0, tzinfo=timezone.utc)  # exactly 09:00 Shanghai
    nxt2 = cron.next_after(base2, "Asia/Shanghai")
    assert nxt2 == datetime(2026, 12, 4, 1, 0, tzinfo=timezone.utc)

    # Weekdays only (MON-FRI): 2026-12-05 is Saturday -> jumps to Monday 2026-12-07
    weekdays = CronExpression.parse("30 8 * * MON-FRI")
    sat_utc = datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc)
    nxt_wd = weekdays.next_after(sat_utc, "Asia/Shanghai")
    assert nxt_wd == datetime(2026, 12, 7, 0, 30, tzinfo=timezone.utc)

    # Sunday = 7 alias
    sun = CronExpression.parse("0 10 * * 7")
    nxt_sun = sun.next_after(sat_utc, "Asia/Shanghai")
    assert nxt_sun == datetime(2026, 12, 6, 2, 0, tzinfo=timezone.utc)

    # Step syntax
    every_15 = CronExpression.parse("*/15 * * * *")
    assert every_15.minutes == frozenset({0, 15, 30, 45})

    with pytest.raises(ValueError):
        CronExpression.parse("0 9 * *")
    with pytest.raises(ValueError):
        CronExpression.parse("70 9 * * *")
    with pytest.raises(ValueError):
        compute_next_run_at(schedule_type="interval", interval_seconds=10)


@pytest.mark.asyncio
async def test_scheduler_tick_once_interval_max_runs_and_overlap_guard(tmp_path: Path) -> None:
    cfg = _make_settings(tmp_path)
    ws = WorkspaceManager(cfg.workspace_root, cfg.artifacts_dir)
    ws.ensure_base_layout()
    db = Database(cfg.database_path)
    db.set_workspace_manager(ws)
    db.init_db()
    bus = EventBus()

    registry = AdapterRegistry()
    stub = _InstantStubAdapter()
    registry.register(stub)
    tool_executor = WorkspaceToolExecutor(cfg.workspace_root, cfg.artifacts_dir, db, bus)
    tm = TaskManager(
        db=db,
        llm=object(),  # type: ignore[arg-type]
        event_bus=bus,
        tool_executor=tool_executor,
        adapter_registry=registry,
        settings=cfg,
        workspace_manager=ws,
    )
    scheduler = TaskScheduler(db=db, task_manager=tm, event_bus=bus)

    t0 = datetime(2026, 12, 3, 1, 0, 0, tzinfo=timezone.utc)
    once_task = scheduler.create_task(
        name="检查构建",
        prompt="检查最新构建状态",
        schedule_type="once",
        delay_seconds=300,
        now_utc=t0,
    )
    interval_task = scheduler.create_task(
        name="周期巡检",
        prompt="巡检服务健康度",
        schedule_type="interval",
        interval_seconds=600,
        max_runs=2,
        now_utc=t0,
    )

    # Not due yet
    assert await scheduler.tick(now_utc=t0 + timedelta(seconds=120)) == []

    # One-shot becomes due at t0 + 300s
    fired1 = await scheduler.tick(now_utc=t0 + timedelta(seconds=300))
    assert len(fired1) == 1
    assert fired1[0]["task"]["id"] == once_task["id"]
    assert fired1[0]["task"]["status"] == "completed"
    assert fired1[0]["task"]["next_run_at"] is None
    assert fired1[0]["task"]["topic_id"] is not None  # auto-created dedicated topic

    await asyncio.sleep(0.05)
    synced_once = db.get_scheduled_task(once_task["id"])
    assert synced_once is not None
    assert synced_once["last_run_status"] == "completed"

    # Interval fires first time at t0 + 600s
    fired2 = await scheduler.tick(now_utc=t0 + timedelta(seconds=600))
    assert len(fired2) == 1
    assert fired2[0]["task"]["id"] == interval_task["id"]
    assert fired2[0]["task"]["run_count"] == 1
    assert fired2[0]["task"]["status"] == "active"
    assert fired2[0]["task"]["next_run_at"] == format_utc_iso(t0 + timedelta(seconds=1200))
    await asyncio.sleep(0.05)

    # Interval fires second time at t0 + 1200s -> hits max_runs=2 -> completed
    fired3 = await scheduler.tick(now_utc=t0 + timedelta(seconds=1200))
    assert len(fired3) == 1
    assert fired3[0]["task"]["run_count"] == 2
    assert fired3[0]["task"]["status"] == "completed"
    assert fired3[0]["task"]["next_run_at"] is None
    await asyncio.sleep(0.05)

    # Overlap guard: if previous run is still running, automatic tick skips and advances next_run_at
    hold = asyncio.Event()
    stub.hold_event = hold
    overlap_task = scheduler.create_task(
        name="防重入测试",
        prompt="长耗时检查",
        schedule_type="interval",
        interval_seconds=60,
        now_utc=t0,
    )
    fired_overlap_1 = await scheduler.tick(now_utc=t0 + timedelta(seconds=60))
    assert len(fired_overlap_1) == 1
    await asyncio.sleep(0.02)

    # Previous run is still active -> second tick should skip
    fired_overlap_2 = await scheduler.tick(now_utc=t0 + timedelta(seconds=120))
    assert fired_overlap_2 == []
    refreshed = db.get_scheduled_task(overlap_task["id"])
    assert refreshed is not None
    assert refreshed["run_count"] == 1
    assert refreshed["next_run_at"] == format_utc_iso(t0 + timedelta(seconds=180))

    hold.set()
    await asyncio.sleep(0.05)
    await tm.shutdown()
    db.close()


@pytest.mark.asyncio
async def test_agent_schedule_tools_roundtrip(tmp_path: Path) -> None:
    cfg = _make_settings(tmp_path)
    ws = WorkspaceManager(cfg.workspace_root, cfg.artifacts_dir)
    ws.ensure_base_layout()
    db = Database(cfg.database_path)
    db.set_workspace_manager(ws)
    db.init_db()
    bus = EventBus()

    registry = AdapterRegistry()
    registry.register(_InstantStubAdapter())
    tool_executor = WorkspaceToolExecutor(cfg.workspace_root, cfg.artifacts_dir, db, bus)
    tm = TaskManager(
        db=db,
        llm=object(),  # type: ignore[arg-type]
        event_bus=bus,
        tool_executor=tool_executor,
        adapter_registry=registry,
        settings=cfg,
        workspace_manager=ws,
    )
    scheduler = TaskScheduler(db=db, task_manager=tm, event_bus=bus)
    tool_executor.set_scheduler(scheduler)

    topic = db.create_topic(title="AI 资讯")
    msg = db.create_message(topic["id"], "user", "每天 9 点帮我搜新闻")
    run = db.create_session_run(topic["id"], msg["id"])

    # Create via tool
    out_create, is_err = await tool_executor.execute(
        run["id"],
        "create_scheduled_task",
        {
            "name": "每日 AI 早报",
            "prompt": "搜索过去 24 小时 AI 重要新闻并总结",
            "schedule_type": "cron",
            "cron_expr": "0 9 * * *",
            "timezone": "Asia/Shanghai",
        },
    )
    assert not is_err
    assert "每日 AI 早报" in out_create

    tasks = scheduler.list_tasks()
    assert len(tasks) == 1
    tid = tasks[0]["id"]
    assert tasks[0]["topic_id"] == topic["id"]

    # List via tool
    out_list, is_err = await tool_executor.execute(run["id"], "list_scheduled_tasks", {})
    assert not is_err
    assert tid in out_list

    # Pause via tool
    out_upd, is_err = await tool_executor.execute(
        run["id"],
        "update_scheduled_task",
        {"task_id": tid, "status": "paused"},
    )
    assert not is_err
    assert "已暂停" in out_upd
    assert db.get_scheduled_task(tid)["status"] == "paused"  # type: ignore[index]

    # Delete via tool
    out_del, is_err = await tool_executor.execute(
        run["id"],
        "delete_scheduled_task",
        {"task_id": tid},
    )
    assert not is_err
    assert "已删除" in out_del
    assert db.get_scheduled_task(tid) is None

    await tm.shutdown()
    db.close()


@pytest.mark.asyncio
async def test_schedules_rest_api_crud_and_manual_trigger(tmp_path: Path) -> None:
    cfg = _make_settings(tmp_path)
    registry = AdapterRegistry()
    stub = _InstantStubAdapter()
    registry.register(stub)
    app = create_app(settings=cfg, adapter_registry=registry)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Create cron schedule
            resp = await client.post(
                "/api/schedules",
                json={
                    "name": "工作日晨报",
                    "prompt": "整理今日待办与资讯",
                    "schedule_type": "cron",
                    "cron_expr": "0 9 * * 1-5",
                    "timezone": "Asia/Shanghai",
                },
            )
            assert resp.status_code == 201
            created = resp.json()
            tid = created["id"]
            assert created["status"] == "active"
            assert created["next_run_at"] is not None

            # Invalid cron returns 400
            bad = await client.post(
                "/api/schedules",
                json={
                    "name": "错误任务",
                    "prompt": "test",
                    "schedule_type": "cron",
                    "cron_expr": "not-a-cron",
                },
            )
            assert bad.status_code == 400

            # List schedules
            lst = await client.get("/api/schedules")
            assert lst.status_code == 200
            assert any(item["id"] == tid for item in lst.json())

            # Pause & resume
            paused = await client.patch(f"/api/schedules/{tid}", json={"status": "paused"})
            assert paused.status_code == 200
            assert paused.json()["status"] == "paused"
            assert paused.json()["next_run_at"] is None

            resumed = await client.patch(f"/api/schedules/{tid}", json={"status": "active"})
            assert resumed.status_code == 200
            assert resumed.json()["status"] == "active"
            assert resumed.json()["next_run_at"] is not None

            # Manual trigger now
            trig = await client.post(f"/api/schedules/{tid}/run")
            assert trig.status_code == 200
            trig_data = trig.json()
            assert trig_data["task"]["run_count"] == 1
            assert trig_data["run"]["id"] == trig_data["task"]["last_run_id"]
            await asyncio.sleep(0.05)
            assert len(stub.calls) == 1

            # Delete
            deleted = await client.delete(f"/api/schedules/{tid}")
            assert deleted.status_code == 204
            missing = await client.delete(f"/api/schedules/{tid}")
            assert missing.status_code == 404
