"""SQLite persistence layer for Kiki V1 (5 core tables in WAL mode)."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

GENERAL_TOPIC_ID = "topic-general"
GENERAL_TOPIC_TITLE = "日常闲聊"
MEMORY_CATEGORIES = ("profile", "preference", "project", "lesson")
SETTING_DEFAULT_AGENT = "default_agent"

SCHEMA_SQL = """
-- 1. 话题表 (Topics)
CREATE TABLE IF NOT EXISTS topics (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    summary TEXT,
    summary_msg_count INTEGER DEFAULT 0,
    status TEXT CHECK(status IN ('active', 'archived', 'deleted')) DEFAULT 'active',
    unread INTEGER DEFAULT 0,
    workspace_dir TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- 2. 消息记录表 (Messages)
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    topic_id TEXT NOT NULL,
    role TEXT CHECK(role IN ('user', 'assistant', 'system')) NOT NULL,
    content TEXT NOT NULL,
    metadata JSON,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(topic_id) REFERENCES topics(id) ON DELETE CASCADE
);

-- 3. 后台重型任务运行表 (SessionRuns)
CREATE TABLE IF NOT EXISTS session_runs (
    id TEXT PRIMARY KEY,
    topic_id TEXT NOT NULL,
    trigger_message_id TEXT NOT NULL,
    agent_type TEXT NOT NULL,
    status TEXT CHECK(status IN ('queued', 'running', 'waiting_input', 'completed', 'failed', 'cancelled')) DEFAULT 'queued',
    current_step TEXT,
    error_message TEXT,
    artifact_requirement TEXT,
    verification_status TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(topic_id) REFERENCES topics(id) ON DELETE CASCADE,
    FOREIGN KEY(trigger_message_id) REFERENCES messages(id) ON DELETE CASCADE
);

-- 4. 任务步骤日志表 (StepLogs)
CREATE TABLE IF NOT EXISTS step_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    step_number INTEGER NOT NULL,
    action_type TEXT NOT NULL,
    detail TEXT NOT NULL,
    status TEXT CHECK(status IN ('success', 'failed', 'in_progress')) NOT NULL,
    evidence JSON,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(run_id) REFERENCES session_runs(id) ON DELETE CASCADE
);

-- 5. 任务产出物表 (Artifacts)
CREATE TABLE IF NOT EXISTS artifacts (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    file_path TEXT NOT NULL,
    file_type TEXT NOT NULL,
    description TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(run_id) REFERENCES session_runs(id) ON DELETE CASCADE
);

-- 6. 工作空间目录挂载表 (WorkspaceMounts)
CREATE TABLE IF NOT EXISTS workspace_mounts (
    id TEXT PRIMARY KEY,
    scope TEXT CHECK(scope IN ('global', 'topic')) NOT NULL,
    topic_id TEXT,
    path TEXT NOT NULL,
    label TEXT,
    is_primary INTEGER DEFAULT 0,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(topic_id) REFERENCES topics(id) ON DELETE CASCADE
);

-- 7. 长期记忆表 (Memories)
CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    category TEXT CHECK(category IN ('profile', 'preference', 'project', 'lesson')) NOT NULL DEFAULT 'preference',
    content TEXT NOT NULL,
    source_topic_id TEXT,
    confidence REAL DEFAULT 0.9,
    pinned INTEGER DEFAULT 0,
    status TEXT CHECK(status IN ('active', 'superseded', 'deleted')) DEFAULT 'active',
    access_count INTEGER DEFAULT 0,
    last_used_at DATETIME,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(source_topic_id) REFERENCES topics(id) ON DELETE SET NULL
);

-- 8. 应用偏好设置表 (AppSettings)
CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- 9. 用户上传附件表 (Uploads)
CREATE TABLE IF NOT EXISTS uploads (
    id TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    file_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    storage_path TEXT NOT NULL,
    topic_id TEXT,
    message_id TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(topic_id) REFERENCES topics(id) ON DELETE SET NULL,
    FOREIGN KEY(message_id) REFERENCES messages(id) ON DELETE SET NULL
);

-- 10. 定时任务表 (ScheduledTasks)
CREATE TABLE IF NOT EXISTS scheduled_tasks (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    prompt TEXT NOT NULL,
    topic_id TEXT,
    agent_type TEXT,
    schedule_type TEXT CHECK(schedule_type IN ('cron', 'interval', 'once')) NOT NULL,
    cron_expr TEXT,
    interval_seconds INTEGER,
    run_at DATETIME,
    timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
    status TEXT CHECK(status IN ('active', 'paused', 'completed', 'deleted')) NOT NULL DEFAULT 'active',
    max_runs INTEGER,
    run_count INTEGER NOT NULL DEFAULT 0,
    last_run_at DATETIME,
    last_run_id TEXT,
    last_run_status TEXT,
    last_error TEXT,
    next_run_at DATETIME,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(topic_id) REFERENCES topics(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_topic_id ON messages(topic_id);
CREATE INDEX IF NOT EXISTS idx_messages_created_at ON messages(created_at);
CREATE INDEX IF NOT EXISTS idx_session_runs_topic_id ON session_runs(topic_id);
CREATE INDEX IF NOT EXISTS idx_session_runs_topic_status ON session_runs(topic_id, status);
CREATE INDEX IF NOT EXISTS idx_session_runs_trigger_msg ON session_runs(trigger_message_id);
CREATE INDEX IF NOT EXISTS idx_step_logs_run_id ON step_logs(run_id);
CREATE INDEX IF NOT EXISTS idx_artifacts_run_id ON artifacts(run_id);
CREATE INDEX IF NOT EXISTS idx_workspace_mounts_scope_topic ON workspace_mounts(scope, topic_id);
CREATE INDEX IF NOT EXISTS idx_memories_status_cat ON memories(status, category);
CREATE INDEX IF NOT EXISTS idx_memories_updated_at ON memories(updated_at);
CREATE INDEX IF NOT EXISTS idx_uploads_topic_id ON uploads(topic_id);
CREATE INDEX IF NOT EXISTS idx_uploads_message_id ON uploads(message_id);
CREATE INDEX IF NOT EXISTS idx_scheduled_tasks_status_next ON scheduled_tasks(status, next_run_at);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _parse_metadata(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


class Database:
    """Thread-safe SQLite wrapper using WAL mode and foreign key enforcement."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._workspace_manager: Optional[Any] = None
        self._fts_enabled: bool = False

    def set_workspace_manager(self, workspace_manager: Optional[Any]) -> None:
        self._workspace_manager = workspace_manager

    def ensure_all_topic_workspaces(self) -> int:
        """Backfill workspace_dir and on-disk directories for any pre-existing topics."""
        if self._workspace_manager is None:
            return 0
        updated = 0
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, workspace_dir FROM topics WHERE status != 'deleted'"
            ).fetchall()
            for row in rows:
                tid = row["id"]
                existing_dir = row["workspace_dir"]
                if existing_dir:
                    target = Path(existing_dir).expanduser().resolve()
                    target.mkdir(parents=True, exist_ok=True)
                    (target / "artifacts").mkdir(parents=True, exist_ok=True)
                    (target / "files").mkdir(parents=True, exist_ok=True)
                else:
                    created_dir = self._workspace_manager.ensure_topic_dir(tid)
                    conn.execute(
                        "UPDATE topics SET workspace_dir = ? WHERE id = ?",
                        (str(created_dir), tid),
                    )
                    updated += 1
            if updated:
                conn.commit()
        return updated

    def init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA_SQL)
            # Ensure newer columns exist on pre-existing DBs
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(topics)").fetchall()}
            if "unread" not in cols:
                conn.execute("ALTER TABLE topics ADD COLUMN unread INTEGER DEFAULT 0")
            if "workspace_dir" not in cols:
                conn.execute("ALTER TABLE topics ADD COLUMN workspace_dir TEXT")
            if "summary_msg_count" not in cols:
                conn.execute("ALTER TABLE topics ADD COLUMN summary_msg_count INTEGER DEFAULT 0")
            run_cols = {row["name"] for row in conn.execute("PRAGMA table_info(session_runs)")}
            for name in ("artifact_requirement", "verification_status"):
                if name not in run_cols:
                    conn.execute(f"ALTER TABLE session_runs ADD COLUMN {name} TEXT")
            step_cols = {row["name"] for row in conn.execute("PRAGMA table_info(step_logs)")}
            if "evidence" not in step_cols:
                conn.execute("ALTER TABLE step_logs ADD COLUMN evidence JSON")
            self._init_fts(conn)
            conn.commit()

    def _init_fts(self, conn: sqlite3.Connection) -> None:
        """Initialize FTS5 virtual tables for memories and messages (with graceful fallback)."""
        self._fts_enabled = False
        for tokenizer in ("trigram", "unicode61"):
            try:
                conn.execute(
                    f"""
                    CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                        memory_id UNINDEXED,
                        content,
                        tokenize='{tokenizer}'
                    )
                    """
                )
                conn.execute(
                    f"""
                    CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                        message_id UNINDEXED,
                        topic_id UNINDEXED,
                        content,
                        tokenize='{tokenizer}'
                    )
                    """
                )
                self._fts_enabled = True
                break
            except sqlite3.OperationalError:
                continue

        if not self._fts_enabled:
            return

        # Backfill FTS tables on first upgrade if main table has rows but FTS is empty
        mem_fts_count = conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0]
        if mem_fts_count == 0:
            active_mems = conn.execute(
                "SELECT id, content FROM memories WHERE status = 'active'"
            ).fetchall()
            if active_mems:
                conn.executemany(
                    "INSERT INTO memories_fts (memory_id, content) VALUES (?, ?)",
                    [(r["id"], r["content"]) for r in active_mems],
                )

        msg_fts_count = conn.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0]
        if msg_fts_count == 0:
            existing_msgs = conn.execute(
                "SELECT id, topic_id, content FROM messages WHERE LENGTH(TRIM(content)) > 0"
            ).fetchall()
            if existing_msgs:
                conn.executemany(
                    "INSERT INTO messages_fts (message_id, topic_id, content) VALUES (?, ?, ?)",
                    [(r["id"], r["topic_id"], r["content"]) for r in existing_msgs],
                )

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._conn is None:
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(
                    str(self.db_path), timeout=30.0, check_same_thread=False
                )
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys = ON")
                conn.execute("PRAGMA synchronous = NORMAL")
                conn.execute("PRAGMA busy_timeout = 30000")
                self._conn = conn
            yield self._conn

    def reconcile_orphaned_state(self) -> dict[str, int]:
        """Converge stale in-flight runs, step logs, and streaming placeholders left by a restart."""
        now = utc_now_iso()
        with self._connect() as conn:
            run_cur = conn.execute(
                """
                UPDATE session_runs
                SET status = 'failed',
                    current_step = '服务重启导致后台任务中断',
                    error_message = COALESCE(error_message, '服务重启导致后台任务中断'),
                    updated_at = ?
                WHERE status IN ('queued', 'running')
                """,
                (now,),
            )
            step_cur = conn.execute(
                """
                UPDATE step_logs
                SET status = 'failed'
                WHERE status = 'in_progress'
                  AND run_id NOT IN (
                      SELECT id FROM session_runs WHERE status = 'waiting_input'
                  )
                """
            )
            streaming_rows = conn.execute(
                "SELECT id, content, metadata FROM messages WHERE metadata LIKE '%\"streaming\"%'"
            ).fetchall()
            fixed_messages = 0
            for row in streaming_rows:
                meta = _parse_metadata(row["metadata"])
                if meta.get("streaming") is True:
                    meta["streaming"] = False
                    content = row["content"] if (row["content"] or "").strip() else "（服务重启，流式回复已中断）"
                    conn.execute(
                        "UPDATE messages SET content = ?, metadata = ? WHERE id = ?",
                        (content, json.dumps(meta, ensure_ascii=False), row["id"]),
                    )
                    fixed_messages += 1
            conn.commit()
            return {
                "runs": max(0, run_cur.rowcount),
                "step_logs": max(0, step_cur.rowcount),
                "messages": fixed_messages,
            }

    # ------------------------------------------------------------------
    # Topics
    # ------------------------------------------------------------------
    @staticmethod
    def _topic_row_from_joined(row: sqlite3.Row) -> dict[str, Any]:
        keys = row.keys()
        return {
            "id": row["id"],
            "title": row["title"],
            "summary": row["summary"],
            "summary_msg_count": int(row["summary_msg_count"] or 0) if "summary_msg_count" in keys else 0,
            "status": row["status"],
            "unread": bool(row["unread"]),
            "workspace_dir": row["workspace_dir"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "message_count": int(row["message_count"] or 0),
            "last_message_at": row["last_message_at"],
            "active_run_count": int(row["active_run_count"] or 0),
        }

    def _hydrate_topics_by_ids(
        self,
        conn: sqlite3.Connection,
        topic_ids: list[str],
    ) -> dict[str, dict[str, Any]]:
        unique_ids = list(dict.fromkeys(tid for tid in topic_ids if tid))
        if not unique_ids:
            return {}
        placeholders = ", ".join("?" for _ in unique_ids)
        rows = conn.execute(
            f"""
            SELECT
                t.*,
                COALESCE(m.cnt, 0) AS message_count,
                m.last_at AS last_message_at,
                COALESCE(r.active_cnt, 0) AS active_run_count
            FROM topics t
            LEFT JOIN (
                SELECT topic_id, COUNT(*) AS cnt, MAX(created_at) AS last_at
                FROM messages
                WHERE topic_id IN ({placeholders})
                GROUP BY topic_id
            ) m ON m.topic_id = t.id
            LEFT JOIN (
                SELECT topic_id, COUNT(*) AS active_cnt
                FROM session_runs
                WHERE topic_id IN ({placeholders})
                  AND status IN ('queued', 'running', 'waiting_input')
                GROUP BY topic_id
            ) r ON r.topic_id = t.id
            WHERE t.id IN ({placeholders})
            """,
            [*unique_ids, *unique_ids, *unique_ids],
        ).fetchall()
        return {row["id"]: self._topic_row_from_joined(row) for row in rows}

    def _hydrate_topic_row(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        return self._hydrate_topics_by_ids(conn, [row["id"]])[row["id"]]

    def list_topics(self, include_archived: bool = False) -> list[dict[str, Any]]:
        where_clause = "t.status != 'deleted'" if include_archived else "t.status = 'active'"
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    t.*,
                    COALESCE(m.cnt, 0) AS message_count,
                    m.last_at AS last_message_at,
                    COALESCE(r.active_cnt, 0) AS active_run_count
                FROM topics t
                LEFT JOIN (
                    SELECT topic_id, COUNT(*) AS cnt, MAX(created_at) AS last_at
                    FROM messages
                    GROUP BY topic_id
                ) m ON m.topic_id = t.id
                LEFT JOIN (
                    SELECT topic_id, COUNT(*) AS active_cnt
                    FROM session_runs
                    WHERE status IN ('queued', 'running', 'waiting_input')
                    GROUP BY topic_id
                ) r ON r.topic_id = t.id
                WHERE {where_clause}
                ORDER BY t.updated_at DESC
                """
            ).fetchall()
            return [self._topic_row_from_joined(r) for r in rows]

    def get_topic(self, topic_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM topics WHERE id = ?", (topic_id,)).fetchone()
            if not row:
                return None
            return self._hydrate_topic_row(conn, row)

    def create_topic(
        self,
        title: str,
        summary: Optional[str] = None,
        topic_id: Optional[str] = None,
        workspace_dir: Optional[str] = None,
    ) -> dict[str, Any]:
        tid = topic_id or _new_id("topic")
        resolved_ws_dir = workspace_dir
        if resolved_ws_dir is None and self._workspace_manager is not None:
            resolved_ws_dir = str(self._workspace_manager.ensure_topic_dir(tid))
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO topics (id, title, summary, status, unread, workspace_dir, created_at, updated_at)
                VALUES (?, ?, ?, 'active', 0, ?, ?, ?)
                """,
                (tid, title.strip(), summary, resolved_ws_dir, now, now),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM topics WHERE id = ?", (tid,)).fetchone()
            return self._hydrate_topic_row(conn, row)

    def ensure_general_topic(self) -> dict[str, Any]:
        existing = self.get_topic(GENERAL_TOPIC_ID)
        if existing:
            if existing["status"] != "active":
                return self.update_topic(GENERAL_TOPIC_ID, status="active") or existing
            return existing
        return self.create_topic(
            title=GENERAL_TOPIC_TITLE,
            summary="前台轻量闲聊与随口提问",
            topic_id=GENERAL_TOPIC_ID,
        )

    def update_topic(
        self,
        topic_id: str,
        *,
        title: Optional[str] = None,
        summary: Optional[str] = None,
        summary_msg_count: Optional[int] = None,
        status: Optional[str] = None,
        unread: Optional[bool] = None,
        workspace_dir: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        fields: list[str] = []
        values: list[Any] = []
        if title is not None:
            fields.append("title = ?")
            values.append(title.strip())
        if summary is not None:
            fields.append("summary = ?")
            values.append(summary)
        if summary_msg_count is not None:
            fields.append("summary_msg_count = ?")
            values.append(max(0, int(summary_msg_count)))
        if status is not None:
            fields.append("status = ?")
            values.append(status)
        if unread is not None:
            fields.append("unread = ?")
            values.append(1 if unread else 0)
        if workspace_dir is not None:
            fields.append("workspace_dir = ?")
            values.append(workspace_dir)

        if not fields:
            return self.get_topic(topic_id)

        fields.append("updated_at = ?")
        values.append(utc_now_iso())
        values.append(topic_id)

        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE topics SET {', '.join(fields)} WHERE id = ?",
                values,
            )
            conn.commit()
            if cur.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM topics WHERE id = ?", (topic_id,)).fetchone()
            return self._hydrate_topic_row(conn, row)

    def touch_topic(self, topic_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE topics SET updated_at = ? WHERE id = ?",
                (utc_now_iso(), topic_id),
            )
            conn.commit()

    # ------------------------------------------------------------------
    # SessionRuns, StepLogs, Artifacts
    # ------------------------------------------------------------------
    @staticmethod
    def _step_log_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {**dict(row), "evidence": _parse_metadata(row["evidence"]) or None}

    def _hydrate_run_row(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        run_id = row["id"]
        step_rows = conn.execute(
            "SELECT * FROM step_logs WHERE run_id = ? ORDER BY step_number ASC, id ASC",
            (run_id,),
        ).fetchall()
        art_rows = conn.execute(
            "SELECT * FROM artifacts WHERE run_id = ? ORDER BY created_at ASC",
            (run_id,),
        ).fetchall()
        return {
            "id": run_id,
            "topic_id": row["topic_id"],
            "trigger_message_id": row["trigger_message_id"],
            "agent_type": row["agent_type"],
            "status": row["status"],
            "current_step": row["current_step"],
            "error_message": row["error_message"],
            "artifact_requirement": row["artifact_requirement"],
            "verification_status": row["verification_status"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "step_logs": [self._step_log_dict(s) for s in step_rows],
            "artifacts": [dict(a) for a in art_rows],
            "raw_logs": [],
            "hitl_request": None,
        }

    def create_session_run(
        self,
        topic_id: str,
        trigger_message_id: str,
        agent_type: str = "internal_agent",
        status: str = "queued",
        current_step: Optional[str] = None,
        run_id: Optional[str] = None,
        artifact_requirement: Optional[str] = None,
    ) -> dict[str, Any]:
        rid = run_id or _new_id("run")
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO session_runs
                    (id, topic_id, trigger_message_id, agent_type, status, current_step, artifact_requirement, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (rid, topic_id, trigger_message_id, agent_type, status, current_step, artifact_requirement, now, now),
            )
            conn.execute("UPDATE topics SET updated_at = ? WHERE id = ?", (now, topic_id))
            conn.commit()
            row = conn.execute("SELECT * FROM session_runs WHERE id = ?", (rid,)).fetchone()
            return self._hydrate_run_row(conn, row)

    def update_session_run(
        self,
        run_id: str,
        *,
        status: Optional[str] = None,
        current_step: Optional[str] = None,
        error_message: Optional[str] = None,
        artifact_requirement: Optional[str] = None,
        verification_status: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        fields: list[str] = []
        values: list[Any] = []
        if status is not None:
            fields.append("status = ?")
            values.append(status)
        if current_step is not None:
            fields.append("current_step = ?")
            values.append(current_step)
        if error_message is not None:
            fields.append("error_message = ?")
            values.append(error_message)
        if artifact_requirement is not None:
            fields.append("artifact_requirement = ?")
            values.append(artifact_requirement)
        if verification_status is not None:
            fields.append("verification_status = ?")
            values.append(verification_status)

        if not fields:
            return self.get_session_run(run_id)

        fields.append("updated_at = ?")
        values.append(utc_now_iso())
        values.append(run_id)

        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE session_runs SET {', '.join(fields)} WHERE id = ?",
                values,
            )
            conn.commit()
            if cur.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM session_runs WHERE id = ?", (run_id,)).fetchone()
            return self._hydrate_run_row(conn, row)

    def get_session_run(self, run_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM session_runs WHERE id = ?", (run_id,)).fetchone()
            if not row:
                return None
            return self._hydrate_run_row(conn, row)

    def get_latest_topic_run(self, topic_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM session_runs
                WHERE topic_id = ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (topic_id,),
            ).fetchone()
            if not row:
                return None
            return self._hydrate_run_row(conn, row)

    def list_active_session_runs(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM session_runs
                WHERE status IN ('queued', 'running', 'waiting_input')
                ORDER BY updated_at DESC
                """
            ).fetchall()
            return [self._hydrate_run_row(conn, r) for r in rows]

    def list_session_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM session_runs
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [self._hydrate_run_row(conn, r) for r in rows]

    def add_step_log(
        self,
        run_id: str,
        step_number: int,
        action_type: str,
        detail: str,
        status: str = "in_progress",
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO step_logs (run_id, step_number, action_type, detail, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (run_id, step_number, action_type, detail, status, now),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM step_logs WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
            return self._step_log_dict(row)

    def update_step_log(
        self,
        step_log_id: int,
        status: str,
        detail: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            if detail is not None:
                conn.execute(
                    "UPDATE step_logs SET status = ?, detail = ? WHERE id = ?",
                    (status, detail, step_log_id),
                )
            else:
                conn.execute(
                    "UPDATE step_logs SET status = ? WHERE id = ?",
                    (status, step_log_id),
                )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM step_logs WHERE id = ?",
                (step_log_id,),
            ).fetchone()
            return self._step_log_dict(row) if row else None

    def record_step_evidence(self, run_id: str, step_id: int, evidence: dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE step_logs SET evidence = ? WHERE id = ? AND run_id = ?",
                (json.dumps(evidence, ensure_ascii=False), step_id, run_id),
            )
            conn.commit()

    def list_run_artifacts(self, run_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM artifacts WHERE run_id = ? ORDER BY created_at, rowid", (run_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def add_artifact(
        self,
        run_id: str,
        file_path: str,
        file_type: str,
        description: Optional[str] = None,
        artifact_id: Optional[str] = None,
    ) -> dict[str, Any]:
        aid = artifact_id or _new_id("art")
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO artifacts (id, run_id, file_path, file_type, description, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (aid, run_id, file_path, file_type, description, now),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM artifacts WHERE id = ?", (aid,)).fetchone()
            return dict(row)

    def get_artifact(self, run_id: str, artifact_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM artifacts WHERE id = ? AND run_id = ?",
                (artifact_id, run_id),
            ).fetchone()
            return dict(row) if row else None

    # ------------------------------------------------------------------
    # Messages
    # ------------------------------------------------------------------
    def _hydrate_messages_batch(
        self,
        conn: sqlite3.Connection,
        rows: list[sqlite3.Row],
    ) -> list[dict[str, Any]]:
        if not rows:
            return []

        parsed_metas = [_parse_metadata(r["metadata"]) for r in rows]
        topic_map = self._hydrate_topics_by_ids(conn, [r["topic_id"] for r in rows])

        explicit_run_ids = list(
            dict.fromkeys(
                str(m["session_run_id"])
                for m in parsed_metas
                if isinstance(m.get("session_run_id"), str) and m.get("session_run_id")
            )
        )
        msg_ids = [r["id"] for r in rows]

        runs_by_id: dict[str, dict[str, Any]] = {}
        runs_by_trigger: dict[str, dict[str, Any]] = {}

        if explicit_run_ids or msg_ids:
            clauses: list[str] = []
            params: list[Any] = []
            if explicit_run_ids:
                ph = ", ".join("?" for _ in explicit_run_ids)
                clauses.append(f"id IN ({ph})")
                params.extend(explicit_run_ids)
            if msg_ids:
                ph = ", ".join("?" for _ in msg_ids)
                clauses.append(f"trigger_message_id IN ({ph})")
                params.extend(msg_ids)

            run_rows = conn.execute(
                f"SELECT * FROM session_runs WHERE {' OR '.join(clauses)} ORDER BY created_at DESC",
                params,
            ).fetchall()

            if run_rows:
                found_run_ids = [r["id"] for r in run_rows]
                rph = ", ".join("?" for _ in found_run_ids)
                steps_by_run: dict[str, list[dict[str, Any]]] = {}
                for srow in conn.execute(
                    f"SELECT * FROM step_logs WHERE run_id IN ({rph}) ORDER BY step_number ASC, id ASC",
                    found_run_ids,
                ).fetchall():
                    steps_by_run.setdefault(srow["run_id"], []).append(self._step_log_dict(srow))

                arts_by_run: dict[str, list[dict[str, Any]]] = {}
                for arow in conn.execute(
                    f"SELECT * FROM artifacts WHERE run_id IN ({rph}) ORDER BY created_at ASC",
                    found_run_ids,
                ).fetchall():
                    arts_by_run.setdefault(arow["run_id"], []).append(dict(arow))

                for rrow in run_rows:
                    rid = rrow["id"]
                    run_dict = {
                        "id": rid,
                        "topic_id": rrow["topic_id"],
                        "trigger_message_id": rrow["trigger_message_id"],
                        "agent_type": rrow["agent_type"],
                        "status": rrow["status"],
                        "current_step": rrow["current_step"],
                        "error_message": rrow["error_message"],
                        "artifact_requirement": rrow["artifact_requirement"],
                        "verification_status": rrow["verification_status"],
                        "created_at": rrow["created_at"],
                        "updated_at": rrow["updated_at"],
                        "step_logs": steps_by_run.get(rid, []),
                        "artifacts": arts_by_run.get(rid, []),
                        "raw_logs": [],
                        "hitl_request": None,
                    }
                    runs_by_id[rid] = run_dict
                    # ORDER BY created_at DESC ensures first seen is the latest run per trigger message
                    runs_by_trigger.setdefault(rrow["trigger_message_id"], run_dict)

        result: list[dict[str, Any]] = []
        for row, meta in zip(rows, parsed_metas):
            tid = row["topic_id"]
            explicit_rid = meta.get("session_run_id")
            run_dict = (
                runs_by_id.get(explicit_rid)
                if isinstance(explicit_rid, str) and explicit_rid
                else runs_by_trigger.get(row["id"])
            )
            result.append(
                {
                    "id": row["id"],
                    "topic_id": tid,
                    "role": row["role"],
                    "content": row["content"],
                    "metadata": meta,
                    "created_at": row["created_at"],
                    "streaming": bool(meta.get("streaming", False)),
                    "topic": topic_map.get(tid),
                    "session_run": run_dict,
                }
            )
        return result

    def _hydrate_message_row(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        topic_cache: Optional[dict[str, Optional[dict[str, Any]]]] = None,
    ) -> dict[str, Any]:
        metadata = _parse_metadata(row["metadata"])
        tid = row["topic_id"]
        if topic_cache is not None and tid in topic_cache:
            topic = topic_cache[tid]
        else:
            topic_row = conn.execute(
                "SELECT * FROM topics WHERE id = ?",
                (tid,),
            ).fetchone()
            topic = self._hydrate_topic_row(conn, topic_row) if topic_row else None
            if topic_cache is not None:
                topic_cache[tid] = topic

        run_dict: Optional[dict[str, Any]] = None
        run_id = metadata.get("session_run_id")
        if run_id:
            run_row = conn.execute("SELECT * FROM session_runs WHERE id = ?", (run_id,)).fetchone()
            if run_row:
                run_dict = self._hydrate_run_row(conn, run_row)
        else:
            run_row = conn.execute(
                "SELECT * FROM session_runs WHERE trigger_message_id = ? ORDER BY created_at DESC LIMIT 1",
                (row["id"],),
            ).fetchone()
            if run_row:
                run_dict = self._hydrate_run_row(conn, run_row)

        return {
            "id": row["id"],
            "topic_id": tid,
            "role": row["role"],
            "content": row["content"],
            "metadata": metadata,
            "created_at": row["created_at"],
            "streaming": bool(metadata.get("streaming", False)),
            "topic": topic,
            "session_run": run_dict,
        }

    def create_message(
        self,
        topic_id: str,
        role: str,
        content: str,
        metadata: Optional[dict[str, Any]] = None,
        message_id: Optional[str] = None,
    ) -> dict[str, Any]:
        mid = message_id or _new_id("msg")
        now = utc_now_iso()
        meta_json = json.dumps(metadata or {}, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO messages (id, topic_id, role, content, metadata, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (mid, topic_id, role, content, meta_json, now),
            )
            if self._fts_enabled and (content or "").strip():
                conn.execute(
                    "INSERT INTO messages_fts (message_id, topic_id, content) VALUES (?, ?, ?)",
                    (mid, topic_id, content),
                )
            conn.execute("UPDATE topics SET updated_at = ? WHERE id = ?", (now, topic_id))
            conn.commit()
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (mid,)).fetchone()
            return self._hydrate_message_row(conn, row)

    def update_message(
        self,
        message_id: str,
        *,
        content: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            existing = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            if not existing:
                return None

            new_content = content if content is not None else existing["content"]
            if metadata is not None:
                merged = _parse_metadata(existing["metadata"])
                merged.update(metadata)
                new_meta = json.dumps(merged, ensure_ascii=False)
            else:
                new_meta = existing["metadata"]

            conn.execute(
                "UPDATE messages SET content = ?, metadata = ? WHERE id = ?",
                (new_content, new_meta, message_id),
            )
            if self._fts_enabled and content is not None:
                conn.execute("DELETE FROM messages_fts WHERE message_id = ?", (message_id,))
                if (new_content or "").strip():
                    conn.execute(
                        "INSERT INTO messages_fts (message_id, topic_id, content) VALUES (?, ?, ?)",
                        (message_id, existing["topic_id"], new_content),
                    )
            conn.execute(
                "UPDATE topics SET updated_at = ? WHERE id = ?",
                (utc_now_iso(), existing["topic_id"]),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            return self._hydrate_message_row(conn, row)

    def get_message(self, message_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            if not row:
                return None
            return self._hydrate_message_row(conn, row)

    # ------------------------------------------------------------------
    # Uploads / Attachments
    # ------------------------------------------------------------------
    @staticmethod
    def _hydrate_upload_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "filename": row["filename"],
            "mime_type": row["mime_type"],
            "file_type": row["file_type"],
            "size_bytes": int(row["size_bytes"] or 0),
            "storage_path": row["storage_path"],
            "topic_id": row["topic_id"],
            "message_id": row["message_id"],
            "created_at": row["created_at"],
        }

    def create_upload(
        self,
        *,
        filename: str,
        mime_type: str,
        file_type: str,
        size_bytes: int,
        storage_path: str,
        upload_id: Optional[str] = None,
        topic_id: Optional[str] = None,
        message_id: Optional[str] = None,
    ) -> dict[str, Any]:
        uid = upload_id or _new_id("att")
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO uploads (
                    id, filename, mime_type, file_type, size_bytes,
                    storage_path, topic_id, message_id, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uid,
                    filename,
                    mime_type,
                    file_type,
                    int(size_bytes),
                    storage_path,
                    topic_id,
                    message_id,
                    now,
                ),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM uploads WHERE id = ?", (uid,)).fetchone()
            return self._hydrate_upload_row(row)

    def get_upload(self, upload_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM uploads WHERE id = ?", (upload_id,)).fetchone()
            return self._hydrate_upload_row(row) if row else None

    def list_uploads_by_ids(self, upload_ids: list[str]) -> list[dict[str, Any]]:
        cleaned = [uid.strip() for uid in upload_ids if isinstance(uid, str) and uid.strip()]
        if not cleaned:
            return []
        placeholders = ",".join("?" for _ in cleaned)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM uploads WHERE id IN ({placeholders})",
                tuple(cleaned),
            ).fetchall()
            by_id = {row["id"]: self._hydrate_upload_row(row) for row in rows}
            return [by_id[uid] for uid in cleaned if uid in by_id]

    def update_upload(
        self,
        upload_id: str,
        *,
        storage_path: Optional[str] = None,
        topic_id: Optional[str] = None,
        message_id: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            existing = conn.execute("SELECT * FROM uploads WHERE id = ?", (upload_id,)).fetchone()
            if not existing:
                return None
            new_path = storage_path if storage_path is not None else existing["storage_path"]
            new_topic = topic_id if topic_id is not None else existing["topic_id"]
            new_msg = message_id if message_id is not None else existing["message_id"]
            conn.execute(
                """
                UPDATE uploads
                SET storage_path = ?, topic_id = ?, message_id = ?
                WHERE id = ?
                """,
                (new_path, new_topic, new_msg, upload_id),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM uploads WHERE id = ?", (upload_id,)).fetchone()
            return self._hydrate_upload_row(row) if row else None

    def list_messages_page(
        self,
        topic_id: Optional[str] = None,
        *,
        before_id: Optional[str] = None,
        limit: int = 40,
    ) -> dict[str, Any]:
        """Return a chronological page of the latest messages (or older than before_id)."""
        fetch_limit = max(1, int(limit)) + 1
        with self._connect() as conn:
            before_rowid: Optional[int] = None
            if before_id:
                cursor_row = conn.execute(
                    "SELECT rowid AS _rowid FROM messages WHERE id = ?",
                    (before_id,),
                ).fetchone()
                if not cursor_row:
                    return {"messages": [], "has_more": False, "next_cursor": None}
                before_rowid = int(cursor_row["_rowid"])

            if topic_id and before_rowid is not None:
                rows = conn.execute(
                    """
                    SELECT * FROM messages
                    WHERE topic_id = ? AND rowid < ?
                    ORDER BY rowid DESC
                    LIMIT ?
                    """,
                    (topic_id, before_rowid, fetch_limit),
                ).fetchall()
            elif topic_id:
                rows = conn.execute(
                    """
                    SELECT * FROM messages
                    WHERE topic_id = ?
                    ORDER BY rowid DESC
                    LIMIT ?
                    """,
                    (topic_id, fetch_limit),
                ).fetchall()
            elif before_rowid is not None:
                rows = conn.execute(
                    """
                    SELECT * FROM messages
                    WHERE rowid < ?
                    ORDER BY rowid DESC
                    LIMIT ?
                    """,
                    (before_rowid, fetch_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM messages
                    ORDER BY rowid DESC
                    LIMIT ?
                    """,
                    (fetch_limit,),
                ).fetchall()

            has_more = len(rows) > limit
            page_rows = list(reversed(rows[:limit]))
            messages = self._hydrate_messages_batch(conn, page_rows)
            next_cursor = page_rows[0]["id"] if (has_more and page_rows) else None
            return {
                "messages": messages,
                "has_more": has_more,
                "next_cursor": next_cursor,
            }

    def list_messages(
        self,
        topic_id: Optional[str] = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        return self.list_messages_page(topic_id=topic_id, limit=limit)["messages"]

    def get_topic_history(self, topic_id: str, limit: int = 20) -> list[dict[str, str]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT role, content FROM messages
                WHERE topic_id = ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (topic_id, limit),
            ).fetchall()
            return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]

    def get_recent_messages_with_topic(
        self,
        limit: int = 10,
        topic_id: Optional[str] = None,
        exclude_interim: bool = False,
    ) -> list[dict[str, Any]]:
        interim_clause = (
            " AND COALESCE(json_extract(metadata, '$.source'), '') NOT IN ('heavy_agent_interim', 'heavy_ack')"
            if exclude_interim
            else ""
        )
        with self._connect() as conn:
            if topic_id:
                rows = conn.execute(
                    f"""
                    SELECT * FROM messages
                    WHERE topic_id = ?{interim_clause}
                    ORDER BY rowid DESC
                    LIMIT ?
                    """,
                    (topic_id, limit),
                ).fetchall()
            else:
                where_clause = (
                    "WHERE COALESCE(json_extract(metadata, '$.source'), '') NOT IN ('heavy_agent_interim', 'heavy_ack')"
                    if exclude_interim
                    else ""
                )
                rows = conn.execute(
                    f"""
                    SELECT * FROM messages
                    {where_clause}
                    ORDER BY rowid DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            result = self._hydrate_messages_batch(conn, list(reversed(rows)))
            for hydrated in result:
                topic = hydrated.get("topic")
                hydrated["topic_title"] = (
                    topic["title"]
                    if isinstance(topic, dict) and topic.get("title")
                    else GENERAL_TOPIC_TITLE
                )
            return result

    def get_latest_message(self) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM messages ORDER BY rowid DESC LIMIT 1").fetchone()
            if not row:
                return None
            return self._hydrate_message_row(conn, row)

    def list_topic_messages_page_before(
        self,
        topic_id: str,
        *,
        before_rowid: Optional[int] = None,
        limit: int = 6,
    ) -> tuple[list[dict[str, Any]], Optional[int]]:
        """Return (chronological_messages, min_rowid) for a topic page older than before_rowid."""
        with self._connect() as conn:
            if before_rowid is None:
                rows = conn.execute(
                    """
                    SELECT rowid AS _rowid, * FROM messages
                    WHERE topic_id = ?
                    ORDER BY rowid DESC
                    LIMIT ?
                    """,
                    (topic_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT rowid AS _rowid, * FROM messages
                    WHERE topic_id = ? AND rowid < ?
                    ORDER BY rowid DESC
                    LIMIT ?
                    """,
                    (topic_id, before_rowid, limit),
                ).fetchall()
            if not rows:
                return [], None
            chronological = list(reversed(rows))
            min_rowid = min(int(r["_rowid"]) for r in chronological)
            return [self._hydrate_message_row(conn, r) for r in chronological], min_rowid

    def expand_paired_topic_messages(
        self,
        topic_id: str,
        message_ids: list[str],
    ) -> tuple[list[str], Optional[int]]:
        """Expand selected message IDs within topic_id to include paired user/assistant turns."""
        if not message_ids:
            return [], None
        seed_set = set(message_ids)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT rowid AS _rowid, id, metadata
                FROM messages
                WHERE topic_id = ?
                ORDER BY rowid ASC
                """,
                (topic_id,),
            ).fetchall()
            if not rows:
                return [], None

            parsed_meta: dict[str, dict[str, Any]] = {
                r["id"]: _parse_metadata(r["metadata"]) for r in rows
            }
            expanded = set(seed_set)
            # If an assistant message is selected, pull in its reply_to user message
            for mid in list(expanded):
                reply_to = parsed_meta.get(mid, {}).get("reply_to")
                if isinstance(reply_to, str) and reply_to in parsed_meta:
                    expanded.add(reply_to)
            # If a user message is selected, pull in any assistant replies referencing it
            for r in rows:
                reply_to = parsed_meta.get(r["id"], {}).get("reply_to")
                if isinstance(reply_to, str) and reply_to in expanded:
                    expanded.add(r["id"])
            # Also pair messages linked by the same session_run_id (Heavy-Path turns)
            linked_run_ids = {
                parsed_meta[mid]["session_run_id"]
                for mid in expanded
                if isinstance(parsed_meta.get(mid, {}).get("session_run_id"), str)
            }
            if linked_run_ids:
                for r in rows:
                    srid = parsed_meta.get(r["id"], {}).get("session_run_id")
                    if isinstance(srid, str) and srid in linked_run_ids:
                        expanded.add(r["id"])

            ordered_ids: list[str] = []
            min_rowid: Optional[int] = None
            for r in rows:
                if r["id"] in expanded:
                    ordered_ids.append(r["id"])
                    rid = int(r["_rowid"])
                    if min_rowid is None or rid < min_rowid:
                        min_rowid = rid
            return ordered_ids, min_rowid

    def reassign_messages_topic(
        self,
        message_ids: list[str],
        target_topic_id: str,
        *,
        backtracked: bool = False,
        extra_metadata: Optional[dict[str, Any]] = None,
    ) -> list[dict[str, Any]]:
        """Reassign multiple messages atomically to target_topic_id in chronological order."""
        if not message_ids:
            return []
        now = utc_now_iso()
        unique_ids = list(dict.fromkeys(message_ids))
        placeholders = ", ".join("?" for _ in unique_ids)
        with self._connect() as conn:
            target_row = conn.execute(
                "SELECT * FROM topics WHERE id = ?", (target_topic_id,)
            ).fetchone()
            if not target_row:
                return []

            msg_rows = conn.execute(
                f"SELECT * FROM messages WHERE id IN ({placeholders}) ORDER BY rowid ASC",
                unique_ids,
            ).fetchall()
            if not msg_rows:
                return []

            updated_ids: list[str] = []
            for msg_row in msg_rows:
                meta = _parse_metadata(msg_row["metadata"])
                old_topic_id = msg_row["topic_id"]
                meta["reassigned"] = True
                meta["confidence"] = 1.0
                if backtracked:
                    meta["backtracked"] = True
                    if old_topic_id != target_topic_id:
                        meta["reassigned_from"] = old_topic_id
                if extra_metadata:
                    meta.update(extra_metadata)

                conn.execute(
                    "UPDATE messages SET topic_id = ?, metadata = ? WHERE id = ?",
                    (target_topic_id, json.dumps(meta, ensure_ascii=False), msg_row["id"]),
                )
                if self._fts_enabled:
                    conn.execute(
                        "UPDATE messages_fts SET topic_id = ? WHERE message_id = ?",
                        (target_topic_id, msg_row["id"]),
                    )
                conn.execute(
                    "UPDATE session_runs SET topic_id = ?, updated_at = ? WHERE trigger_message_id = ?",
                    (target_topic_id, now, msg_row["id"]),
                )
                updated_ids.append(msg_row["id"])

            conn.execute(
                "UPDATE topics SET updated_at = ? WHERE id = ?", (now, target_topic_id)
            )
            conn.commit()
            out_placeholders = ", ".join("?" for _ in updated_ids)
            updated_rows = conn.execute(
                f"SELECT * FROM messages WHERE id IN ({out_placeholders}) ORDER BY rowid ASC",
                updated_ids,
            ).fetchall()
            return [self._hydrate_message_row(conn, r) for r in updated_rows]

    def reassign_message_topic(
        self,
        message_id: str,
        target_topic_id: str,
    ) -> Optional[dict[str, Any]]:
        updated = self.reassign_messages_topic([message_id], target_topic_id)
        return updated[0] if updated else None

    def get_messages_by_ids(self, message_ids: list[str]) -> list[dict[str, Any]]:
        if not message_ids:
            return []
        unique_ids = list(dict.fromkeys(message_ids))
        placeholders = ", ".join("?" for _ in unique_ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM messages WHERE id IN ({placeholders}) ORDER BY rowid ASC",
                unique_ids,
            ).fetchall()
            return [self._hydrate_message_row(conn, r) for r in rows]

    def list_general_messages_for_dream(
        self,
        *,
        limit: int = 24,
        include_checked: bool = False,
    ) -> list[dict[str, Any]]:
        """Return chronological 日常闲聊 messages eligible for background dream consolidation."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM messages
                WHERE topic_id = ?
                ORDER BY rowid DESC
                LIMIT ?
                """,
                (GENERAL_TOPIC_ID, max(limit * 3, limit)),
            ).fetchall()
            candidates: list[dict[str, Any]] = []
            for row in rows:
                meta = _parse_metadata(row["metadata"])
                if meta.get("streaming"):
                    continue
                if not include_checked and meta.get("dream_checked_at"):
                    continue
                candidates.append(self._hydrate_message_row(conn, row))
                if len(candidates) >= limit:
                    break
            candidates.reverse()
            return candidates

    def mark_messages_dream_checked(self, message_ids: list[str], checked_at: str) -> None:
        if not message_ids:
            return
        unique_ids = list(dict.fromkeys(message_ids))
        placeholders = ", ".join("?" for _ in unique_ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT id, metadata FROM messages WHERE id IN ({placeholders})",
                unique_ids,
            ).fetchall()
            for row in rows:
                meta = _parse_metadata(row["metadata"])
                meta["dream_checked_at"] = checked_at
                conn.execute(
                    "UPDATE messages SET metadata = ? WHERE id = ?",
                    (json.dumps(meta, ensure_ascii=False), row["id"]),
                )
            conn.commit()

    # ------------------------------------------------------------------
    # Workspace Mounts (Main Stream / Topic Custom Directories)
    # ------------------------------------------------------------------
    @staticmethod
    def _mount_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "scope": row["scope"],
            "topic_id": row["topic_id"],
            "path": row["path"],
            "label": row["label"],
            "is_primary": bool(row["is_primary"]),
            "created_at": row["created_at"],
        }

    def list_workspace_mounts(
        self,
        *,
        scope: Optional[str] = None,
        topic_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if scope is not None:
            clauses.append("scope = ?")
            params.append(scope)
        if topic_id is not None:
            clauses.append("topic_id = ?")
            params.append(topic_id)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM workspace_mounts
                {where_sql}
                ORDER BY is_primary DESC, created_at ASC, rowid ASC
                """,
                params,
            ).fetchall()
            return [self._mount_row_to_dict(r) for r in rows]

    def get_workspace_mount(self, mount_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM workspace_mounts WHERE id = ?",
                (mount_id,),
            ).fetchone()
            return self._mount_row_to_dict(row) if row else None

    def add_workspace_mount(
        self,
        scope: str,
        path: str,
        *,
        topic_id: Optional[str] = None,
        label: Optional[str] = None,
        is_primary: bool = False,
        mount_id: Optional[str] = None,
    ) -> dict[str, Any]:
        if scope not in ("global", "topic"):
            raise ValueError(f"Invalid mount scope: {scope}")
        if scope == "global":
            topic_id = None
        elif not topic_id:
            raise ValueError("topic_id is required when scope='topic'")

        cleaned_label = (label or "").strip() or None
        now = utc_now_iso()

        with self._connect() as conn:
            if scope == "global":
                existing = conn.execute(
                    "SELECT * FROM workspace_mounts WHERE scope = 'global' AND path = ?",
                    (path,),
                ).fetchone()
            else:
                existing = conn.execute(
                    "SELECT * FROM workspace_mounts WHERE scope = 'topic' AND topic_id = ? AND path = ?",
                    (topic_id, path),
                ).fetchone()

            if is_primary:
                if scope == "global":
                    conn.execute(
                        "UPDATE workspace_mounts SET is_primary = 0 WHERE scope = 'global'"
                    )
                else:
                    conn.execute(
                        "UPDATE workspace_mounts SET is_primary = 0 WHERE scope = 'topic' AND topic_id = ?",
                        (topic_id,),
                    )

            if existing:
                mid = existing["id"]
                new_label = cleaned_label if cleaned_label is not None else existing["label"]
                new_primary = 1 if (is_primary or bool(existing["is_primary"])) else 0
                conn.execute(
                    "UPDATE workspace_mounts SET label = ?, is_primary = ? WHERE id = ?",
                    (new_label, new_primary, mid),
                )
            else:
                mid = mount_id or _new_id("mnt")
                conn.execute(
                    """
                    INSERT INTO workspace_mounts (id, scope, topic_id, path, label, is_primary, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (mid, scope, topic_id, path, cleaned_label, 1 if is_primary else 0, now),
                )
            conn.commit()
            row = conn.execute("SELECT * FROM workspace_mounts WHERE id = ?", (mid,)).fetchone()
            return self._mount_row_to_dict(row)

    def update_workspace_mount(
        self,
        mount_id: str,
        *,
        label: Optional[str] = None,
        is_primary: Optional[bool] = None,
    ) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM workspace_mounts WHERE id = ?",
                (mount_id,),
            ).fetchone()
            if not existing:
                return None

            if is_primary is True:
                if existing["scope"] == "global":
                    conn.execute(
                        "UPDATE workspace_mounts SET is_primary = 0 WHERE scope = 'global'"
                    )
                else:
                    conn.execute(
                        "UPDATE workspace_mounts SET is_primary = 0 WHERE scope = 'topic' AND topic_id = ?",
                        (existing["topic_id"],),
                    )

            fields: list[str] = []
            values: list[Any] = []
            if label is not None:
                fields.append("label = ?")
                values.append(label.strip() or None)
            if is_primary is not None:
                fields.append("is_primary = ?")
                values.append(1 if is_primary else 0)

            if fields:
                values.append(mount_id)
                conn.execute(
                    f"UPDATE workspace_mounts SET {', '.join(fields)} WHERE id = ?",
                    values,
                )
                conn.commit()

            row = conn.execute(
                "SELECT * FROM workspace_mounts WHERE id = ?",
                (mount_id,),
            ).fetchone()
            return self._mount_row_to_dict(row) if row else None

    def delete_workspace_mount(self, mount_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM workspace_mounts WHERE id = ?", (mount_id,))
            conn.commit()
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Long-Term Memories & FTS5 Search
    # ------------------------------------------------------------------
    @staticmethod
    def _memory_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "category": row["category"],
            "content": row["content"],
            "source_topic_id": row["source_topic_id"],
            "confidence": float(row["confidence"] if row["confidence"] is not None else 0.9),
            "pinned": bool(row["pinned"]),
            "status": row["status"],
            "access_count": int(row["access_count"] or 0),
            "last_used_at": row["last_used_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _sync_memory_markdown(self) -> None:
        ws_mgr = self._workspace_manager
        if ws_mgr is None or not hasattr(ws_mgr, "sync_memory_markdown"):
            return
        try:
            active_memories = self.list_memories(status="active", limit=200)
            ws_mgr.sync_memory_markdown(active_memories)
        except Exception:
            pass

    @staticmethod
    def _fts_phrase(query: str) -> str:
        escaped = query.replace('"', '""').strip()
        return f'"{escaped}"'

    def create_memory(
        self,
        *,
        content: str,
        category: str = "preference",
        source_topic_id: Optional[str] = None,
        confidence: float = 0.9,
        pinned: bool = False,
        memory_id: Optional[str] = None,
    ) -> dict[str, Any]:
        cleaned = " ".join((content or "").split()).strip()
        if not cleaned:
            raise ValueError("记忆内容不能为空")
        cat = category if category in MEMORY_CATEGORIES else "preference"
        conf = max(0.0, min(1.0, float(confidence)))
        now = utc_now_iso()

        with self._connect() as conn:
            # Deduplicate identical active memory content
            existing = conn.execute(
                """
                SELECT * FROM memories
                WHERE status = 'active' AND LOWER(TRIM(content)) = LOWER(?)
                LIMIT 1
                """,
                (cleaned,),
            ).fetchone()
            if existing:
                new_pinned = 1 if (pinned or bool(existing["pinned"])) else 0
                new_conf = max(conf, float(existing["confidence"] or 0.0))
                conn.execute(
                    """
                    UPDATE memories
                    SET category = ?, confidence = ?, pinned = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (cat, new_conf, new_pinned, now, existing["id"]),
                )
                conn.commit()
                row = conn.execute("SELECT * FROM memories WHERE id = ?", (existing["id"],)).fetchone()
                result = self._memory_row_to_dict(row)
            else:
                mid = memory_id or _new_id("mem")
                valid_topic_id = source_topic_id
                if valid_topic_id:
                    t_exists = conn.execute(
                        "SELECT 1 FROM topics WHERE id = ?", (valid_topic_id,)
                    ).fetchone()
                    if not t_exists:
                        valid_topic_id = None
                conn.execute(
                    """
                    INSERT INTO memories (
                        id, category, content, source_topic_id, confidence,
                        pinned, status, access_count, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, 'active', 0, ?, ?)
                    """,
                    (mid, cat, cleaned, valid_topic_id, conf, 1 if pinned else 0, now, now),
                )
                if self._fts_enabled:
                    conn.execute(
                        "INSERT INTO memories_fts (memory_id, content) VALUES (?, ?)",
                        (mid, cleaned),
                    )
                conn.commit()
                row = conn.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()
                result = self._memory_row_to_dict(row)

        self._sync_memory_markdown()
        return result

    def get_memory(self, memory_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
            return self._memory_row_to_dict(row) if row else None

    def list_memories(
        self,
        *,
        status: Optional[str] = "active",
        category: Optional[str] = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if category and category in MEMORY_CATEGORIES:
            clauses.append("category = ?")
            params.append(category)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM memories
                {where_sql}
                ORDER BY pinned DESC, confidence DESC, updated_at DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [self._memory_row_to_dict(r) for r in rows]

    def list_core_memories(self, limit: int = 20) -> list[dict[str, Any]]:
        """Return always-in-context core memories (pinned + profile/preference)."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM memories
                WHERE status = 'active'
                  AND (pinned = 1 OR category IN ('profile', 'preference'))
                ORDER BY pinned DESC, confidence DESC, updated_at DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
            return [self._memory_row_to_dict(r) for r in rows]

    def update_memory(
        self,
        memory_id: str,
        *,
        content: Optional[str] = None,
        category: Optional[str] = None,
        pinned: Optional[bool] = None,
        status: Optional[str] = None,
        confidence: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            existing = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
            if not existing:
                return None

            fields: list[str] = []
            values: list[Any] = []
            new_content = existing["content"]
            new_status = existing["status"]

            if content is not None:
                cleaned = " ".join(content.split()).strip()
                if not cleaned:
                    raise ValueError("记忆内容不能为空")
                fields.append("content = ?")
                values.append(cleaned)
                new_content = cleaned
            if category is not None and category in MEMORY_CATEGORIES:
                fields.append("category = ?")
                values.append(category)
            if pinned is not None:
                fields.append("pinned = ?")
                values.append(1 if pinned else 0)
            if status is not None and status in ("active", "superseded", "deleted"):
                fields.append("status = ?")
                values.append(status)
                new_status = status
            if confidence is not None:
                fields.append("confidence = ?")
                values.append(max(0.0, min(1.0, float(confidence))))

            if not fields:
                return self._memory_row_to_dict(existing)

            fields.append("updated_at = ?")
            values.append(utc_now_iso())
            values.append(memory_id)
            conn.execute(
                f"UPDATE memories SET {', '.join(fields)} WHERE id = ?",
                values,
            )
            if self._fts_enabled:
                conn.execute("DELETE FROM memories_fts WHERE memory_id = ?", (memory_id,))
                if new_status == "active" and (new_content or "").strip():
                    conn.execute(
                        "INSERT INTO memories_fts (memory_id, content) VALUES (?, ?)",
                        (memory_id, new_content),
                    )
            conn.commit()
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
            result = self._memory_row_to_dict(row) if row else None

        self._sync_memory_markdown()
        return result

    def delete_memory(self, memory_id: str) -> bool:
        updated = self.update_memory(memory_id, status="deleted")
        return updated is not None

    def touch_memories(self, memory_ids: list[str]) -> None:
        unique_ids = [mid for mid in dict.fromkeys(memory_ids) if mid]
        if not unique_ids:
            return
        now = utc_now_iso()
        placeholders = ", ".join("?" for _ in unique_ids)
        with self._connect() as conn:
            conn.execute(
                f"""
                UPDATE memories
                SET access_count = COALESCE(access_count, 0) + 1,
                    last_used_at = ?
                WHERE id IN ({placeholders})
                """,
                [now, *unique_ids],
            )
            conn.commit()

    def search_memories(
        self,
        query: str,
        *,
        category: Optional[str] = None,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        clean_q = (query or "").strip()
        if not clean_q:
            return self.list_memories(status="active", category=category, limit=limit)

        capped = max(1, min(int(limit), 50))
        cat_clause = " AND m.category = ?" if (category and category in MEMORY_CATEGORIES) else ""
        cat_params = [category] if cat_clause else []

        with self._connect() as conn:
            rows: list[sqlite3.Row] = []
            # FTS5 trigram works best for >=3-char terms; fallback to LIKE for short or unmatched queries
            if self._fts_enabled and len(clean_q) >= 3:
                try:
                    rows = conn.execute(
                        f"""
                        SELECT m.*
                        FROM memories_fts f
                        JOIN memories m ON m.id = f.memory_id
                        WHERE f.content MATCH ?
                          AND m.status = 'active'{cat_clause}
                        ORDER BY m.pinned DESC, bm25(memories_fts), m.confidence DESC
                        LIMIT ?
                        """,
                        [self._fts_phrase(clean_q), *cat_params, capped],
                    ).fetchall()
                except sqlite3.OperationalError:
                    rows = []

            if not rows:
                tokens = [t for t in clean_q.split() if t]
                if len(tokens) > 1:
                    like_clauses = " AND ".join("m.content LIKE ?" for _ in tokens)
                    like_params = [f"%{t}%" for t in tokens]
                else:
                    like_clauses = "m.content LIKE ?"
                    like_params = [f"%{clean_q}%"]
                rows = conn.execute(
                    f"""
                    SELECT m.*
                    FROM memories m
                    WHERE m.status = 'active'
                      AND ({like_clauses}){cat_clause}
                    ORDER BY m.pinned DESC, m.confidence DESC, m.updated_at DESC
                    LIMIT ?
                    """,
                    [*like_params, *cat_params, capped],
                ).fetchall()

            return [self._memory_row_to_dict(r) for r in rows]

    def search_history(
        self,
        query: str,
        *,
        topic_id: Optional[str] = None,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        """Search cross-topic conversation messages using FTS5 with LIKE fallback."""
        clean_q = (query or "").strip()
        if not clean_q:
            return []

        capped = max(1, min(int(limit), 30))
        topic_clause = " AND m.topic_id = ?" if topic_id else ""
        topic_params = [topic_id] if topic_id else []

        with self._connect() as conn:
            rows: list[sqlite3.Row] = []
            if self._fts_enabled and len(clean_q) >= 3:
                try:
                    rows = conn.execute(
                        f"""
                        SELECT m.id, m.topic_id, m.role, m.content, m.created_at, t.title AS topic_title
                        FROM messages_fts f
                        JOIN messages m ON m.id = f.message_id
                        LEFT JOIN topics t ON t.id = m.topic_id
                        WHERE f.content MATCH ?
                          AND COALESCE(t.status, 'active') != 'deleted'{topic_clause}
                        ORDER BY bm25(messages_fts), m.rowid DESC
                        LIMIT ?
                        """,
                        [self._fts_phrase(clean_q), *topic_params, capped],
                    ).fetchall()
                except sqlite3.OperationalError:
                    rows = []

            if not rows:
                tokens = [t for t in clean_q.split() if t]
                if len(tokens) > 1:
                    like_clauses = " AND ".join("m.content LIKE ?" for _ in tokens)
                    like_params = [f"%{t}%" for t in tokens]
                else:
                    like_clauses = "m.content LIKE ?"
                    like_params = [f"%{clean_q}%"]
                rows = conn.execute(
                    f"""
                    SELECT m.id, m.topic_id, m.role, m.content, m.created_at, t.title AS topic_title
                    FROM messages m
                    LEFT JOIN topics t ON t.id = m.topic_id
                    WHERE ({like_clauses})
                      AND COALESCE(t.status, 'active') != 'deleted'{topic_clause}
                    ORDER BY m.rowid DESC
                    LIMIT ?
                    """,
                    [*like_params, *topic_params, capped],
                ).fetchall()

            return [
                {
                    "id": r["id"],
                    "topic_id": r["topic_id"],
                    "topic_title": r["topic_title"] or GENERAL_TOPIC_TITLE,
                    "role": r["role"],
                    "content": r["content"],
                    "created_at": r["created_at"],
                }
                for r in rows
            ]

    def list_messages_for_memory_extraction(self, *, limit: int = 24) -> list[dict[str, Any]]:
        """Return chronological recent messages across active topics not yet distilled for memories."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT m.*
                FROM messages m
                JOIN topics t ON t.id = m.topic_id
                WHERE t.status = 'active'
                  AND LENGTH(TRIM(m.content)) >= 4
                ORDER BY m.rowid DESC
                LIMIT ?
                """,
                (max(limit * 4, limit),),
            ).fetchall()
            candidates: list[dict[str, Any]] = []
            for row in rows:
                meta = _parse_metadata(row["metadata"])
                if meta.get("streaming") or meta.get("source") in ("heavy_agent_interim", "heavy_ack"):
                    continue
                if meta.get("memory_extracted_at"):
                    continue
                hydrated = self._hydrate_message_row(conn, row)
                topic = hydrated.get("topic")
                hydrated["topic_title"] = (
                    topic["title"]
                    if isinstance(topic, dict) and topic.get("title")
                    else GENERAL_TOPIC_TITLE
                )
                candidates.append(hydrated)
                if len(candidates) >= limit:
                    break
            candidates.reverse()
            return candidates

    def mark_messages_memory_extracted(self, message_ids: list[str], extracted_at: str) -> None:
        if not message_ids:
            return
        unique_ids = list(dict.fromkeys(message_ids))
        placeholders = ", ".join("?" for _ in unique_ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT id, metadata FROM messages WHERE id IN ({placeholders})",
                unique_ids,
            ).fetchall()
            for row in rows:
                meta = _parse_metadata(row["metadata"])
                meta["memory_extracted_at"] = extracted_at
                conn.execute(
                    "UPDATE messages SET metadata = ? WHERE id = ?",
                    (json.dumps(meta, ensure_ascii=False), row["id"]),
                )
            conn.commit()

    # ------------------------------------------------------------------
    # App Settings (Key-Value Preferences)
    # ------------------------------------------------------------------
    def get_setting(self, key: str, default: Optional[str] = None) -> Optional[str]:
        cleaned_key = (key or "").strip()
        if not cleaned_key:
            return default
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key = ?",
                (cleaned_key,),
            ).fetchone()
            if row is None:
                return default
            return str(row["value"])

    def set_setting(self, key: str, value: str) -> None:
        cleaned_key = (key or "").strip()
        if not cleaned_key:
            raise ValueError("Setting key cannot be empty")
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO app_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (cleaned_key, str(value), now),
            )
            conn.commit()

    def delete_setting(self, key: str) -> bool:
        cleaned_key = (key or "").strip()
        if not cleaned_key:
            return False
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM app_settings WHERE key = ?", (cleaned_key,))
            conn.commit()
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Scheduled Tasks
    # ------------------------------------------------------------------
    @staticmethod
    def _scheduled_task_dict(row: sqlite3.Row) -> dict[str, Any]:
        keys = row.keys()
        return {
            "id": row["id"],
            "name": row["name"],
            "prompt": row["prompt"],
            "topic_id": row["topic_id"],
            "topic_title": row["topic_title"] if "topic_title" in keys else None,
            "agent_type": row["agent_type"],
            "schedule_type": row["schedule_type"],
            "cron_expr": row["cron_expr"],
            "interval_seconds": int(row["interval_seconds"]) if row["interval_seconds"] is not None else None,
            "run_at": row["run_at"],
            "timezone": row["timezone"] or "Asia/Shanghai",
            "status": row["status"],
            "max_runs": int(row["max_runs"]) if row["max_runs"] is not None else None,
            "run_count": int(row["run_count"] or 0),
            "last_run_at": row["last_run_at"],
            "last_run_id": row["last_run_id"],
            "last_run_status": row["last_run_status"],
            "last_error": row["last_error"],
            "next_run_at": row["next_run_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def create_scheduled_task(
        self,
        *,
        name: str,
        prompt: str,
        schedule_type: str,
        cron_expr: Optional[str] = None,
        interval_seconds: Optional[int] = None,
        run_at: Optional[str] = None,
        timezone_name: str = "Asia/Shanghai",
        topic_id: Optional[str] = None,
        agent_type: Optional[str] = None,
        max_runs: Optional[int] = None,
        next_run_at: Optional[str] = None,
        status: str = "active",
        task_id: Optional[str] = None,
    ) -> dict[str, Any]:
        clean_name = (name or "").strip()
        clean_prompt = (prompt or "").strip()
        if not clean_name:
            raise ValueError("Scheduled task name cannot be empty")
        if not clean_prompt:
            raise ValueError("Scheduled task prompt cannot be empty")
        if schedule_type not in ("cron", "interval", "once"):
            raise ValueError(f"Invalid schedule_type: {schedule_type}")
        if status not in ("active", "paused", "completed", "deleted"):
            raise ValueError(f"Invalid scheduled task status: {status}")

        sid = task_id or _new_id("sched")
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO scheduled_tasks (
                    id, name, prompt, topic_id, agent_type,
                    schedule_type, cron_expr, interval_seconds, run_at, timezone,
                    status, max_runs, run_count, next_run_at, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                """,
                (
                    sid,
                    clean_name[:120],
                    clean_prompt,
                    topic_id,
                    agent_type,
                    schedule_type,
                    cron_expr,
                    interval_seconds,
                    run_at,
                    timezone_name or "Asia/Shanghai",
                    status,
                    max_runs,
                    next_run_at,
                    now,
                    now,
                ),
            )
            conn.commit()
            row = conn.execute(
                """
                SELECT s.*, t.title AS topic_title
                FROM scheduled_tasks s
                LEFT JOIN topics t ON t.id = s.topic_id
                WHERE s.id = ?
                """,
                (sid,),
            ).fetchone()
            return self._scheduled_task_dict(row)

    def get_scheduled_task(self, task_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT s.*, t.title AS topic_title
                FROM scheduled_tasks s
                LEFT JOIN topics t ON t.id = s.topic_id
                WHERE s.id = ? AND s.status != 'deleted'
                """,
                (task_id,),
            ).fetchone()
            return self._scheduled_task_dict(row) if row else None

    def list_scheduled_tasks(
        self,
        *,
        status: Optional[str] = None,
        include_completed: bool = True,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses = ["s.status != 'deleted'"]
        params: list[Any] = []
        if status is not None:
            clauses.append("s.status = ?")
            params.append(status)
        elif not include_completed:
            clauses.append("s.status IN ('active', 'paused')")
        params.append(max(1, min(int(limit or 100), 200)))
        where_sql = " AND ".join(clauses)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT s.*, t.title AS topic_title
                FROM scheduled_tasks s
                LEFT JOIN topics t ON t.id = s.topic_id
                WHERE {where_sql}
                ORDER BY
                    CASE s.status
                        WHEN 'active' THEN 0
                        WHEN 'paused' THEN 1
                        ELSE 2
                    END ASC,
                    COALESCE(s.next_run_at, '9999-12-31T23:59:59Z') ASC,
                    s.created_at DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [self._scheduled_task_dict(r) for r in rows]

    def list_due_scheduled_tasks(self, now_iso: Optional[str] = None, limit: int = 20) -> list[dict[str, Any]]:
        cutoff = now_iso or utc_now_iso()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT s.*, t.title AS topic_title
                FROM scheduled_tasks s
                LEFT JOIN topics t ON t.id = s.topic_id
                WHERE s.status = 'active'
                  AND s.next_run_at IS NOT NULL
                  AND s.next_run_at <= ?
                ORDER BY s.next_run_at ASC
                LIMIT ?
                """,
                (cutoff, max(1, min(int(limit or 20), 100))),
            ).fetchall()
            return [self._scheduled_task_dict(r) for r in rows]

    def update_scheduled_task(
        self,
        task_id: str,
        *,
        name: Optional[str] = None,
        prompt: Optional[str] = None,
        topic_id: Any = ...,
        agent_type: Any = ...,
        schedule_type: Optional[str] = None,
        cron_expr: Any = ...,
        interval_seconds: Any = ...,
        run_at: Any = ...,
        timezone_name: Optional[str] = None,
        status: Optional[str] = None,
        max_runs: Any = ...,
        next_run_at: Any = ...,
        last_run_at: Any = ...,
        last_run_id: Any = ...,
        last_run_status: Any = ...,
        last_error: Any = ...,
        run_count: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        fields: list[str] = []
        values: list[Any] = []
        if name is not None:
            clean_name = name.strip()
            if not clean_name:
                raise ValueError("Scheduled task name cannot be empty")
            fields.append("name = ?")
            values.append(clean_name[:120])
        if prompt is not None:
            clean_prompt = prompt.strip()
            if not clean_prompt:
                raise ValueError("Scheduled task prompt cannot be empty")
            fields.append("prompt = ?")
            values.append(clean_prompt)
        if topic_id is not ...:
            fields.append("topic_id = ?")
            values.append(topic_id)
        if agent_type is not ...:
            fields.append("agent_type = ?")
            values.append(agent_type)
        if schedule_type is not None:
            if schedule_type not in ("cron", "interval", "once"):
                raise ValueError(f"Invalid schedule_type: {schedule_type}")
            fields.append("schedule_type = ?")
            values.append(schedule_type)
        if cron_expr is not ...:
            fields.append("cron_expr = ?")
            values.append(cron_expr)
        if interval_seconds is not ...:
            fields.append("interval_seconds = ?")
            values.append(interval_seconds)
        if run_at is not ...:
            fields.append("run_at = ?")
            values.append(run_at)
        if timezone_name is not None:
            fields.append("timezone = ?")
            values.append(timezone_name)
        if status is not None:
            if status not in ("active", "paused", "completed", "deleted"):
                raise ValueError(f"Invalid scheduled task status: {status}")
            fields.append("status = ?")
            values.append(status)
        if max_runs is not ...:
            fields.append("max_runs = ?")
            values.append(max_runs)
        if next_run_at is not ...:
            fields.append("next_run_at = ?")
            values.append(next_run_at)
        if last_run_at is not ...:
            fields.append("last_run_at = ?")
            values.append(last_run_at)
        if last_run_id is not ...:
            fields.append("last_run_id = ?")
            values.append(last_run_id)
        if last_run_status is not ...:
            fields.append("last_run_status = ?")
            values.append(last_run_status)
        if last_error is not ...:
            fields.append("last_error = ?")
            values.append(last_error)
        if run_count is not None:
            fields.append("run_count = ?")
            values.append(max(0, int(run_count)))

        if not fields:
            return self.get_scheduled_task(task_id)

        fields.append("updated_at = ?")
        values.append(utc_now_iso())
        values.append(task_id)
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE scheduled_tasks SET {', '.join(fields)} WHERE id = ? AND status != 'deleted'",
                values,
            )
            conn.commit()
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                """
                SELECT s.*, t.title AS topic_title
                FROM scheduled_tasks s
                LEFT JOIN topics t ON t.id = s.topic_id
                WHERE s.id = ?
                """,
                (task_id,),
            ).fetchone()
            return self._scheduled_task_dict(row) if row else None

    def sync_scheduled_task_run_status(
        self,
        run_id: str,
        *,
        run_status: str,
        error_message: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Sync completion/failure status from a finished SessionRun back onto its scheduled task."""
        now = utc_now_iso()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id FROM scheduled_tasks WHERE last_run_id = ? AND status != 'deleted'",
                (run_id,),
            ).fetchone()
            if not row:
                return None
            tid = row["id"]
            conn.execute(
                """
                UPDATE scheduled_tasks
                SET last_run_status = ?, last_error = ?, updated_at = ?
                WHERE id = ?
                """,
                (run_status, error_message, now, tid),
            )
            conn.commit()
            updated = conn.execute(
                """
                SELECT s.*, t.title AS topic_title
                FROM scheduled_tasks s
                LEFT JOIN topics t ON t.id = s.topic_id
                WHERE s.id = ?
                """,
                (tid,),
            ).fetchone()
            return self._scheduled_task_dict(updated) if updated else None

    def delete_scheduled_task(self, task_id: str) -> bool:
        now = utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE scheduled_tasks SET status = 'deleted', next_run_at = NULL, updated_at = ? WHERE id = ? AND status != 'deleted'",
                (now, task_id),
            )
            conn.commit()
            return cur.rowcount > 0
