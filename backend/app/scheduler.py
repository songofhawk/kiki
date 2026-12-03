"""Cron / Interval / One-shot scheduled task engine for Kiki."""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .artifact_verification import infer_artifact_requirement
from .db import Database
from .sse import EventBus

if TYPE_CHECKING:
    from .task_manager import TaskManager

logger = logging.getLogger(__name__)

MIN_INTERVAL_SECONDS = 60
DEFAULT_TIMEZONE = "Asia/Shanghai"

_MONTH_ALIASES = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
_DOW_ALIASES = {
    "SUN": 0, "MON": 1, "TUE": 2, "WED": 3, "THU": 4, "FRI": 5, "SAT": 6,
}


def get_local_timezone_name() -> str:
    """Detect the host's IANA timezone name, falling back to Asia/Shanghai."""
    env_tz = (os.getenv("TZ") or "").strip()
    if env_tz:
        try:
            ZoneInfo(env_tz)
            return env_tz
        except ZoneInfoNotFoundError:
            pass
    localtime = Path("/etc/localtime")
    try:
        resolved = str(localtime.resolve())
        marker = "zoneinfo/"
        if marker in resolved:
            candidate = resolved.split(marker, 1)[1].strip("/")
            if candidate:
                ZoneInfo(candidate)
                return candidate
    except (OSError, ZoneInfoNotFoundError):
        pass
    return DEFAULT_TIMEZONE


def resolve_timezone(tz_name: Optional[str]) -> tuple[str, ZoneInfo]:
    name = (tz_name or "").strip() or get_local_timezone_name()
    try:
        return name, ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"无效的时区名称: {name}") from exc


def format_utc_iso(dt: datetime) -> str:
    utc_dt = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_iso_datetime(raw: str, *, default_tz: Optional[str] = None) -> datetime:
    """Parse an ISO-8601 datetime string into a timezone-aware UTC datetime."""
    text = (raw or "").strip()
    if not text:
        raise ValueError("时间字符串不能为空")
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"无效的 ISO 时间格式: {raw}") from exc
    if dt.tzinfo is None:
        _, tz = resolve_timezone(default_tz)
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(timezone.utc)


def _replace_aliases(token: str, aliases: dict[str, int]) -> str:
    out = token.upper()
    for name, num in aliases.items():
        out = out.replace(name, str(num))
    return out


def _parse_cron_field(
    field: str,
    min_val: int,
    max_val: int,
    *,
    aliases: Optional[dict[str, int]] = None,
    map_seven_to_zero: bool = False,
) -> tuple[set[int], bool]:
    raw = (field or "").strip()
    if not raw:
        raise ValueError("Cron 字段不能为空")
    if aliases:
        raw = _replace_aliases(raw, aliases)

    is_wildcard = raw == "*"
    values: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"无效的 Cron 片段: {field}")
        step = 1
        if "/" in part:
            range_part, step_str = part.split("/", 1)
            try:
                step = int(step_str)
            except ValueError as exc:
                raise ValueError(f"无效的 Cron 步长: {part}") from exc
            if step <= 0:
                raise ValueError(f"Cron 步长必须大于 0: {part}")
        else:
            range_part = part

        if range_part == "*":
            start, end = min_val, max_val
        elif "-" in range_part:
            lo_s, hi_s = range_part.split("-", 1)
            try:
                start, end = int(lo_s), int(hi_s)
            except ValueError as exc:
                raise ValueError(f"无效的 Cron 范围: {part}") from exc
            if start > end:
                raise ValueError(f"Cron 范围起始值不能大于结束值: {part}")
        else:
            try:
                val = int(range_part)
            except ValueError as exc:
                raise ValueError(f"无效的 Cron 数值: {part}") from exc
            if "/" in part:
                start, end = val, max_val
            else:
                start, end = val, val

        if start < min_val or end > max_val:
            raise ValueError(f"Cron 数值超出范围 [{min_val}, {max_val}]: {part}")

        for v in range(start, end + 1, step):
            if map_seven_to_zero and v == 7:
                values.add(0)
            else:
                values.add(v)

    if not values:
        raise ValueError(f"Cron 字段未匹配任何值: {field}")
    return values, is_wildcard


@dataclass(frozen=True)
class CronExpression:
    """Standard 5-field POSIX cron expression: minute hour dom month dow."""

    expr: str
    minutes: frozenset[int]
    hours: frozenset[int]
    days_of_month: frozenset[int]
    months: frozenset[int]
    days_of_week: frozenset[int]
    dom_wildcard: bool
    dow_wildcard: bool

    @classmethod
    def parse(cls, expr: str) -> "CronExpression":
        cleaned = " ".join((expr or "").strip().split())
        parts = cleaned.split(" ")
        if len(parts) != 5:
            raise ValueError(
                f"Cron 表达式必须为 5 段（分 时 日 月 周），例如 '0 9 * * *'，当前收到: '{expr}'"
            )
        mins, _ = _parse_cron_field(parts[0], 0, 59)
        hrs, _ = _parse_cron_field(parts[1], 0, 23)
        doms, dom_wc = _parse_cron_field(parts[2], 1, 31)
        months, _ = _parse_cron_field(parts[3], 1, 12, aliases=_MONTH_ALIASES)
        dows, dow_wc = _parse_cron_field(
            parts[4], 0, 7, aliases=_DOW_ALIASES, map_seven_to_zero=True
        )
        return cls(
            expr=cleaned,
            minutes=frozenset(mins),
            hours=frozenset(hrs),
            days_of_month=frozenset(doms),
            months=frozenset(months),
            days_of_week=frozenset(dows),
            dom_wildcard=dom_wc,
            dow_wildcard=dow_wc,
        )

    def _matches_day(self, dt: datetime) -> bool:
        dom_ok = dt.day in self.days_of_month
        # Python weekday(): Monday=0 .. Sunday=6 -> Cron dow: Sunday=0, Monday=1 .. Saturday=6
        cron_dow = (dt.weekday() + 1) % 7
        dow_ok = cron_dow in self.days_of_week
        if not self.dom_wildcard and not self.dow_wildcard:
            return dom_ok or dow_ok
        return dom_ok and dow_ok

    def next_after(self, after_utc: datetime, tz_name: str) -> datetime:
        """Compute the next matching UTC datetime strictly after `after_utc`."""
        _, tz = resolve_timezone(tz_name)
        base_utc = (
            after_utc.astimezone(timezone.utc)
            if after_utc.tzinfo
            else after_utc.replace(tzinfo=timezone.utc)
        )
        local_dt = base_utc.astimezone(tz).replace(second=0, microsecond=0) + timedelta(minutes=1)
        max_year = local_dt.year + 5

        while local_dt.year <= max_year:
            if local_dt.month not in self.months:
                next_year = local_dt.year + (1 if local_dt.month == 12 else 0)
                next_month = 1 if local_dt.month == 12 else local_dt.month + 1
                local_dt = local_dt.replace(year=next_year, month=next_month, day=1, hour=0, minute=0)
                continue
            if not self._matches_day(local_dt):
                local_dt = (local_dt + timedelta(days=1)).replace(hour=0, minute=0)
                continue
            if local_dt.hour not in self.hours:
                local_dt = (local_dt + timedelta(hours=1)).replace(minute=0)
                continue
            if local_dt.minute not in self.minutes:
                local_dt = local_dt + timedelta(minutes=1)
                continue
            return local_dt.astimezone(timezone.utc)

        raise ValueError(f"Cron 表达式在未来 5 年内没有可执行的时间点: {self.expr}")


def compute_next_run_at(
    *,
    schedule_type: str,
    cron_expr: Optional[str] = None,
    interval_seconds: Optional[int] = None,
    run_at: Optional[str] = None,
    delay_seconds: Optional[int] = None,
    timezone_name: Optional[str] = None,
    now_utc: Optional[datetime] = None,
    allow_past_once: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Validate schedule specification and return (next_run_at_iso, normalized_fields)."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)

    tz_name, _ = resolve_timezone(timezone_name)

    if schedule_type == "cron":
        if not (cron_expr or "").strip():
            raise ValueError("cron 类型任务必须提供 cron_expr（例如 '0 9 * * *'）")
        parsed = CronExpression.parse(cron_expr or "")
        next_dt = parsed.next_after(now, tz_name)
        return format_utc_iso(next_dt), {
            "cron_expr": parsed.expr,
            "interval_seconds": None,
            "run_at": None,
            "timezone": tz_name,
        }

    if schedule_type == "interval":
        if interval_seconds is None:
            raise ValueError("interval 类型任务必须提供 interval_seconds")
        sec = int(interval_seconds)
        if sec < MIN_INTERVAL_SECONDS:
            raise ValueError(f"定时任务最小间隔为 {MIN_INTERVAL_SECONDS} 秒")
        next_dt = now + timedelta(seconds=sec)
        return format_utc_iso(next_dt), {
            "cron_expr": None,
            "interval_seconds": sec,
            "run_at": None,
            "timezone": tz_name,
        }

    if schedule_type == "once":
        if delay_seconds is not None:
            delay = int(delay_seconds)
            if delay < 1:
                raise ValueError("delay_seconds 必须大于 0")
            target_dt = now + timedelta(seconds=delay)
        elif (run_at or "").strip():
            target_dt = parse_iso_datetime(run_at or "", default_tz=tz_name)
        else:
            raise ValueError("once 类型任务必须提供 run_at 或 delay_seconds")

        if not allow_past_once and target_dt <= now - timedelta(seconds=5):
            raise ValueError("一次性定时任务的执行时间必须晚于当前时间")
        iso = format_utc_iso(target_dt)
        return iso, {
            "cron_expr": None,
            "interval_seconds": None,
            "run_at": iso,
            "timezone": tz_name,
        }

    raise ValueError(f"不支持的调度类型: {schedule_type}")


class TaskScheduler:
    """Polls SQLite for due scheduled tasks and dispatches them via TaskManager."""

    def __init__(
        self,
        db: Database,
        task_manager: TaskManager,
        event_bus: EventBus,
        *,
        default_agent_provider: Optional[Callable[[], Optional[str]]] = None,
        poll_interval_seconds: float = 10.0,
    ) -> None:
        self.db = db
        self.task_manager = task_manager
        self.event_bus = event_bus
        self._default_agent_provider = default_agent_provider
        self.poll_interval_seconds = max(0.5, float(poll_interval_seconds))
        self._task: Optional[asyncio.Task[Any]] = None
        self._stopped = False
        self._lock = asyncio.Lock()

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stopped = False
        self._task = asyncio.create_task(self._poll_loop())

    async def shutdown(self) -> None:
        self._stopped = True
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def _poll_loop(self) -> None:
        while not self._stopped:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("TaskScheduler poll error: %s", exc)
            try:
                await asyncio.sleep(self.poll_interval_seconds)
            except asyncio.CancelledError:
                raise

    def _resolve_agent_type(self, raw_agent: Optional[str]) -> Optional[str]:
        if raw_agent is None:
            return None
        cleaned = raw_agent.strip()
        if not cleaned or cleaned.lower() == "auto":
            return None
        canonical = self.task_manager.adapter_registry.try_resolve_type(cleaned)
        if not canonical:
            raise ValueError(f"未知的执行引擎 agent_type: {raw_agent}")
        return canonical

    def create_task(
        self,
        *,
        name: str,
        prompt: str,
        schedule_type: str,
        cron_expr: Optional[str] = None,
        interval_seconds: Optional[int] = None,
        run_at: Optional[str] = None,
        delay_seconds: Optional[int] = None,
        timezone_name: Optional[str] = None,
        topic_id: Optional[str] = None,
        agent_type: Optional[str] = None,
        max_runs: Optional[int] = None,
        now_utc: Optional[datetime] = None,
    ) -> dict[str, Any]:
        if topic_id is not None:
            topic = self.db.get_topic(topic_id)
            if topic is None or topic.get("status") == "deleted":
                raise ValueError(f"话题不存在: {topic_id}")
        if max_runs is not None and int(max_runs) < 1:
            raise ValueError("max_runs 必须大于等于 1")

        resolved_agent = self._resolve_agent_type(agent_type)
        next_run_at, norm = compute_next_run_at(
            schedule_type=schedule_type,
            cron_expr=cron_expr,
            interval_seconds=interval_seconds,
            run_at=run_at,
            delay_seconds=delay_seconds,
            timezone_name=timezone_name,
            now_utc=now_utc,
        )
        task = self.db.create_scheduled_task(
            name=name,
            prompt=prompt,
            schedule_type=schedule_type,
            cron_expr=norm["cron_expr"],
            interval_seconds=norm["interval_seconds"],
            run_at=norm["run_at"],
            timezone_name=norm["timezone"],
            topic_id=topic_id,
            agent_type=resolved_agent,
            max_runs=int(max_runs) if max_runs is not None else None,
            next_run_at=next_run_at,
            status="active",
        )
        self.event_bus.publish("scheduled_task_updated", {"action": "created", "task": task})
        return task

    def update_task(
        self,
        task_id: str,
        *,
        name: Optional[str] = None,
        prompt: Optional[str] = None,
        schedule_type: Optional[str] = None,
        cron_expr: Any = ...,
        interval_seconds: Any = ...,
        run_at: Any = ...,
        delay_seconds: Optional[int] = None,
        timezone_name: Optional[str] = None,
        topic_id: Any = ...,
        agent_type: Any = ...,
        status: Optional[str] = None,
        max_runs: Any = ...,
        now_utc: Optional[datetime] = None,
    ) -> Optional[dict[str, Any]]:
        existing = self.db.get_scheduled_task(task_id)
        if existing is None:
            return None

        if topic_id is not ... and topic_id is not None:
            topic = self.db.get_topic(topic_id)
            if topic is None or topic.get("status") == "deleted":
                raise ValueError(f"话题不存在: {topic_id}")
        if max_runs is not ... and max_runs is not None and int(max_runs) < 1:
            raise ValueError("max_runs 必须大于等于 1")

        resolved_agent: Any = ...
        if agent_type is not ...:
            resolved_agent = self._resolve_agent_type(agent_type)

        next_status = status or existing["status"]
        target_schedule_type = schedule_type or existing["schedule_type"]
        target_cron = existing["cron_expr"] if cron_expr is ... else cron_expr
        target_interval = existing["interval_seconds"] if interval_seconds is ... else interval_seconds
        target_run_at = existing["run_at"] if run_at is ... else run_at
        target_tz = timezone_name or existing["timezone"]

        schedule_changed = any(
            [
                schedule_type is not None,
                cron_expr is not ...,
                interval_seconds is not ...,
                run_at is not ...,
                delay_seconds is not None,
                timezone_name is not None,
            ]
        )
        resuming = status == "active" and existing["status"] != "active"

        next_run_at: Any = ...
        norm_cron: Any = cron_expr
        norm_interval: Any = interval_seconds
        norm_run_at: Any = run_at
        norm_tz: Optional[str] = timezone_name

        if next_status == "paused" or next_status == "completed":
            if schedule_changed:
                _, norm = compute_next_run_at(
                    schedule_type=target_schedule_type,
                    cron_expr=target_cron,
                    interval_seconds=target_interval,
                    run_at=target_run_at,
                    delay_seconds=delay_seconds,
                    timezone_name=target_tz,
                    now_utc=now_utc,
                    allow_past_once=True,
                )
                norm_cron = norm["cron_expr"]
                norm_interval = norm["interval_seconds"]
                norm_run_at = norm["run_at"]
                norm_tz = norm["timezone"]
            next_run_at = None
        elif schedule_changed or resuming:
            computed_next, norm = compute_next_run_at(
                schedule_type=target_schedule_type,
                cron_expr=target_cron,
                interval_seconds=target_interval,
                run_at=target_run_at,
                delay_seconds=delay_seconds,
                timezone_name=target_tz,
                now_utc=now_utc,
            )
            next_run_at = computed_next
            norm_cron = norm["cron_expr"]
            norm_interval = norm["interval_seconds"]
            norm_run_at = norm["run_at"]
            norm_tz = norm["timezone"]

        updated = self.db.update_scheduled_task(
            task_id,
            name=name,
            prompt=prompt,
            topic_id=topic_id,
            agent_type=resolved_agent,
            schedule_type=schedule_type,
            cron_expr=norm_cron,
            interval_seconds=norm_interval,
            run_at=norm_run_at,
            timezone_name=norm_tz,
            status=status,
            max_runs=max_runs,
            next_run_at=next_run_at,
        )
        if updated:
            self.event_bus.publish("scheduled_task_updated", {"action": "updated", "task": updated})
        return updated

    def delete_task(self, task_id: str) -> bool:
        ok = self.db.delete_scheduled_task(task_id)
        if ok:
            self.event_bus.publish("scheduled_task_updated", {"action": "deleted", "task_id": task_id})
        return ok

    def list_tasks(
        self,
        *,
        status: Optional[str] = None,
        include_completed: bool = True,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        return self.db.list_scheduled_tasks(
            status=status,
            include_completed=include_completed,
            limit=limit,
        )

    async def tick(self, *, now_utc: Optional[datetime] = None) -> list[dict[str, Any]]:
        """Check for due tasks and trigger them. Returns list of triggered task records."""
        async with self._lock:
            now = now_utc or datetime.now(timezone.utc)
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)
            else:
                now = now.astimezone(timezone.utc)
            due_tasks = self.db.list_due_scheduled_tasks(now_iso=format_utc_iso(now))
            triggered: list[dict[str, Any]] = []
            for task in due_tasks:
                result = await self._trigger_task(task, now_utc=now, manual=False)
                if result is not None:
                    triggered.append(result)
            return triggered

    async def trigger_now(self, task_id: str) -> Optional[dict[str, Any]]:
        """Manually trigger a scheduled task immediately without altering its recurring cadence."""
        async with self._lock:
            task = self.db.get_scheduled_task(task_id)
            if task is None:
                return None
            return await self._trigger_task(task, now_utc=datetime.now(timezone.utc), manual=True)

    async def _trigger_task(
        self,
        task: dict[str, Any],
        *,
        now_utc: datetime,
        manual: bool,
    ) -> Optional[dict[str, Any]]:
        task_id = task["id"]
        now_iso = format_utc_iso(now_utc)

        # Prevent overlapping runs for the same scheduled task on automatic ticks
        if not manual and task.get("last_run_id"):
            prev_run = self.db.get_session_run(task["last_run_id"])
            if prev_run and prev_run.get("status") in ("queued", "running", "waiting_input"):
                next_iso = self._compute_following_run_at(task, now_utc)
                self.db.update_scheduled_task(task_id, next_run_at=next_iso)
                logger.info("Skipping overlapping scheduled task %s (previous run %s active)", task_id, prev_run["id"])
                return None

        # Ensure target topic exists
        topic_id = task.get("topic_id")
        topic = self.db.get_topic(topic_id) if topic_id else None
        if topic is None or topic.get("status") == "deleted":
            topic = self.db.create_topic(
                title=f"⏰ {task['name']}",
                summary=f"定时任务「{task['name']}」的自动执行记录",
            )
            topic_id = topic["id"]
            self.event_bus.publish("topic_created", {"topic": topic})
        else:
            topic_id = topic["id"]

        # Create trigger message in topic stream
        trigger_text = f"⏰ [定时任务: {task['name']}] {task['prompt']}"
        trigger_msg = self.db.create_message(
            topic_id=topic_id,
            role="user",
            content=trigger_text,
            metadata={
                "source": "scheduled_task",
                "scheduled_task_id": task_id,
                "scheduled_task_name": task["name"],
                "manual_trigger": manual,
            },
        )
        self.event_bus.publish("message_created", {"message": trigger_msg})

        # Determine agent_type
        chosen_agent = task.get("agent_type")
        if not chosen_agent and self._default_agent_provider is not None:
            default_pref = self._default_agent_provider()
            if default_pref and default_pref.lower() != "auto":
                chosen_agent = default_pref

        artifact_req = infer_artifact_requirement(task["prompt"])
        run = self.task_manager.enqueue_run(
            topic_id=topic_id,
            trigger_message_id=trigger_msg["id"],
            user_content=task["prompt"],
            agent_type=chosen_agent,
            artifact_requirement=artifact_req,
        )

        new_run_count = int(task.get("run_count") or 0) + 1
        max_runs = task.get("max_runs")
        next_status = task["status"]
        next_run_at: Optional[str] = task.get("next_run_at")

        if not manual:
            if task["schedule_type"] == "once" or (max_runs is not None and new_run_count >= int(max_runs)):
                next_status = "completed"
                next_run_at = None
            else:
                next_run_at = self._compute_following_run_at(task, now_utc)
        elif max_runs is not None and new_run_count >= int(max_runs) and next_status == "active":
            next_status = "completed"
            next_run_at = None

        updated_task = self.db.update_scheduled_task(
            task_id,
            topic_id=topic_id,
            status=next_status,
            run_count=new_run_count,
            last_run_at=now_iso,
            last_run_id=run["id"],
            last_run_status=run.get("status", "queued"),
            last_error=None,
            next_run_at=next_run_at,
        )
        if updated_task:
            self.event_bus.publish("scheduled_task_updated", {"action": "triggered", "task": updated_task})
        return {"task": updated_task or task, "run": run, "trigger_message": trigger_msg}

    @staticmethod
    def _compute_following_run_at(task: dict[str, Any], now_utc: datetime) -> Optional[str]:
        stype = task["schedule_type"]
        if stype == "once":
            return None
        try:
            next_iso, _ = compute_next_run_at(
                schedule_type=stype,
                cron_expr=task.get("cron_expr"),
                interval_seconds=task.get("interval_seconds"),
                timezone_name=task.get("timezone"),
                now_utc=now_utc,
            )
            return next_iso
        except Exception as exc:
            logger.warning("Failed to compute next_run_at for %s: %s", task.get("id"), exc)
            return None
