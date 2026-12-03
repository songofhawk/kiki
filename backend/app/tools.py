"""Workspace-scoped safe tools and tool declarations for internal_agent."""

from __future__ import annotations

import asyncio
from datetime import datetime
import os
import re
import shlex
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from .artifact_verification import is_deliverable
from .config import load_settings
from .db import Database
from .schemas import ArtifactRequirement
from .search import WebSearchService
from .sse import EventBus
from .workspace import ResolvedWorkspace

if TYPE_CHECKING:
    from .scheduler import TaskScheduler

IGNORED_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", "dist", "build"}

_SAFE_ENV_TEMPLATES = {".env.example", ".env.sample", ".env.template"}
_SENSITIVE_EXTENSIONS = {".pem", ".key", ".p12", ".pfx", ".jks"}
_SENSITIVE_BASENAMES = {"id_rsa", "id_ed25519", "id_ecdsa", ".netrc", ".npmrc", ".pypirc"}
_SECRET_ENV_SUFFIXES = ("_API_KEY", "_KEY", "_SECRET", "_TOKEN", "_PASSWORD", "_CREDENTIAL", "_CREDENTIALS")

BLOCKED_SHELL_PATTERNS = [
    r"(?:^|(?:&&|\|\||[;&|])\s*)(?:/\S*/)?rm\s+[^\n]*(?:-r\b|-rf\b|-fr\b|--recursive\b)",
    r"\bfind\b[^\n]*-delete\b",
    r"\bshutil\.rmtree\b",
    r"\bsudo\b",
    r"\bmkfs\b",
    r"\bdd\s+if=",
    r"\bshutdown\b",
    r"\breboot\b",
    r":\(\)\s*\{",
    r">\s*/dev/sd",
    r"\bgit\s+push\s+--force\b",
    r"\bgit\s+reset\s+--hard\b",
    r"(?:^|[;&|]\s*)(?:cat|head|tail|less|more|sed|awk|grep)\b[^\n]*\.env(?:\b|\.(?!example|sample|template))",
]


def _is_sensitive_path(target: Path, allowed_roots: list[Path] | Path) -> bool:
    name = target.name.lower()
    if name == ".env" or (name.startswith(".env.") and name not in _SAFE_ENV_TEMPLATES):
        return True
    if name in _SENSITIVE_BASENAMES or target.suffix.lower() in _SENSITIVE_EXTENSIONS:
        return True
    roots = [allowed_roots] if isinstance(allowed_roots, Path) else allowed_roots
    for root in roots:
        try:
            rel_parts = [p.lower() for p in target.relative_to(root).parts]
            if ".git" in rel_parts and name in {"config", "credentials"}:
                return True
            return False
        except ValueError:
            continue
    return True


_SEARCH_NO_MATCH_COMMANDS = {"grep", "egrep", "fgrep", "rg"}
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _extract_last_shell_command(cmd: str) -> Optional[str]:
    """Return the executable basename of the final command segment in a shell pipeline/list."""
    try:
        lexer = shlex.shlex(cmd, posix=True, punctuation_chars="|;&")
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        tokens = cmd.split()

    segment: list[str] = []
    for tok in tokens:
        if tok in {"|", ";", "&&", "||", "&"}:
            segment = []
        else:
            segment.append(tok)

    for tok in segment:
        if _ENV_ASSIGN_RE.match(tok):
            continue
        return Path(tok).name
    return None


def _is_search_no_match(cmd: str, exit_code: Optional[int], stderr_lines: list[str]) -> bool:
    """POSIX grep/rg return exit code 1 when no matches are found (exit code 2+ indicates real error)."""
    if exit_code != 1 or stderr_lines:
        return False
    return _extract_last_shell_command(cmd) in _SEARCH_NO_MATCH_COMMANDS


def image_tool_failure(output: str) -> str | None:
    match = re.search(r"image generation failed:\s*http\s+([45]\d\d)\b", output, re.IGNORECASE)
    if not match:
        return None
    detail = f"生图服务返回 HTTP {match[1]}"
    if "your ip is not authorized" in output.lower():
        detail += "（当前 IP 未获授权）"
    return detail


def _output_excerpt(lines: list[str], limit: int) -> str:
    text = "\n".join(lines)
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n... (output truncated) ...\n{text[-half:]}"


def _sanitized_shell_env() -> dict[str, str]:
    clean: dict[str, str] = {}
    for k, v in os.environ.items():
        upper = k.upper()
        if any(upper.endswith(suffix) for suffix in _SECRET_ENV_SUFFIXES):
            continue
        clean[k] = v
    return clean

AGENT_TOOL_DECLARATIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "list_files",
        "description": "List files and directories under a relative path inside the workspace.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Relative directory path inside workspace, defaults to '.'",
                }
            },
        },
    },
    {
        "type": "function",
        "name": "read_file",
        "description": "Read text content of a file inside the workspace.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Relative file path inside workspace.",
                },
                "max_lines": {
                    "type": "integer",
                    "description": "Maximum number of lines to read (default 120, max 300).",
                },
            },
            "required": ["path"],
        },
    },
    {
        "type": "function",
        "name": "write_artifact",
        "description": "Save a file as a run artifact. To execute a script you saved, pass the exact returned Shell path to run_shell.",
        "parameters": {
            "type": "object",
            "properties": {
                "filename": {
                    "type": "string",
                    "description": "Filename for the artifact, e.g. 'analysis.md' or 'report.txt'.",
                },
                "content": {
                    "type": "string",
                    "description": "Full text content to write into the artifact file.",
                },
                "file_type": {
                    "type": "string",
                    "description": "Artifact type: 'markdown', 'code', 'text', 'json', etc.",
                },
                "description": {
                    "type": "string",
                    "description": "Short Chinese description of what this artifact contains.",
                },
            },
            "required": ["filename", "content"],
        },
    },
    {
        "type": "function",
        "name": "run_shell",
        "description": "Execute a shell command in the workspace root. Use the Shell path returned by write_artifact for generated scripts.",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "Shell command to run inside the workspace.",
                }
            },
            "required": ["command"],
        },
    },
    {
        "type": "function",
        "name": "web_search",
        "description": "Search the public web for up-to-date facts, docs, news, or references across configured search engines (with automatic failover).",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search keywords or question.",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum number of results to return (1-10, default 5).",
                },
                "provider": {
                    "type": "string",
                    "description": "Optional engine override: 'auto' (default), 'tavily', 'serper', 'exa', 'brave', 'bocha', 'jina', or 'serpapi'.",
                },
                "search_depth": {
                    "type": "string",
                    "enum": ["basic", "advanced"],
                    "description": "Search depth ('basic' or 'advanced', default 'basic').",
                },
            },
            "required": ["query"],
        },
    },
    {
        "type": "function",
        "name": "fetch_webpage",
        "description": "Fetch and extract readable text content from a public http/https webpage URL.",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Public http:// or https:// URL to fetch.",
                },
                "max_chars": {
                    "type": "integer",
                    "description": "Maximum characters to return (500-20000, default 6000).",
                },
            },
            "required": ["url"],
        },
    },
    {
        "type": "function",
        "name": "recall_memory",
        "description": "Search Kiki's local long-term memories and cross-topic conversation history for past decisions, preferences, project context, or lessons learned.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Keywords or phrase to search in memories and past conversations.",
                },
                "include_history": {
                    "type": "boolean",
                    "description": "Whether to also search cross-topic message history (default true).",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of results per section (1-15, default 6).",
                },
            },
            "required": ["query"],
        },
    },
    {
        "type": "function",
        "name": "save_memory",
        "description": "Save a durable long-term memory about the user (profile, preference, project context, or lesson learned) when explicitly asked to remember something or when discovering a reusable long-term constraint.",
        "parameters": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "Concise, self-contained fact or preference to remember (under 100 chars).",
                },
                "category": {
                    "type": "string",
                    "enum": ["profile", "preference", "project", "lesson"],
                    "description": "Memory category (default 'preference').",
                },
                "pinned": {
                    "type": "boolean",
                    "description": "Pin so this memory is always included in core prompt context (default false).",
                },
            },
            "required": ["content"],
        },
    },
    {
        "type": "function",
        "name": "forget_memory",
        "description": "Delete/forget a previously saved long-term memory by memory_id or matching query when the user asks to forget or correct it.",
        "parameters": {
            "type": "object",
            "properties": {
                "memory_id": {
                    "type": "string",
                    "description": "Exact memory ID (e.g. 'mem-...') to delete.",
                },
                "query": {
                    "type": "string",
                    "description": "Keywords to locate and delete matching memory if memory_id is unknown.",
                },
            },
        },
    },
    {
        "type": "function",
        "name": "request_human_approval",
        "description": "Pause execution and ask the human user to approve or choose an option before proceeding with a risky, destructive, or ambiguous action.",
        "parameters": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "Clear Chinese question explaining what needs human approval.",
                },
                "options": {
                    "type": "array",
                    "description": "Quick action buttons for the user to click.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "label": {"type": "string"},
                            "value": {"type": "string"},
                            "approved": {"type": "boolean"},
                            "style": {
                                "type": "string",
                                "enum": ["primary", "danger", "secondary"],
                            },
                        },
                        "required": ["label", "value", "approved"],
                    },
                },
            },
            "required": ["prompt"],
        },
    },
    {
        "type": "function",
        "name": "request_desktop_takeover",
        "description": (
            "Pause execution and hand over the Kiki server desktop to the human user when manual GUI "
            "interaction is required (e.g. login/2FA, CAPTCHA, OAuth consent, macOS permission prompt, "
            "or visual verification in a desktop app/browser)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "description": "Clear Chinese summary explaining why the user needs to take over the desktop.",
                },
                "instructions": {
                    "type": "string",
                    "description": "Optional step-by-step Chinese guidance for what the user should do on the server desktop.",
                },
                "url": {
                    "type": "string",
                    "description": "Optional relevant http/https URL to display as context for the user.",
                },
            },
            "required": ["reason"],
        },
    },
    {
        "type": "function",
        "name": "create_scheduled_task",
        "description": (
            "Create a scheduled task (cron, fixed interval, or one-shot reminder/job) that Kiki will "
            "automatically execute at the specified future time(s) using Heavy-Path agent execution."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Short Chinese task name (e.g. '每日 AI 新闻早报', '检查构建结果').",
                },
                "prompt": {
                    "type": "string",
                    "description": "Self-contained instruction for Kiki to execute when the schedule triggers.",
                },
                "schedule_type": {
                    "type": "string",
                    "enum": ["cron", "interval", "once"],
                    "description": "'cron' for recurring calendar schedules, 'interval' for fixed intervals, 'once' for one-shot tasks.",
                },
                "cron_expr": {
                    "type": "string",
                    "description": "Standard 5-field cron expression 'minute hour dom month dow' (e.g. '0 9 * * *' for daily 09:00, '0 9 * * 1-5' for weekdays). Required when schedule_type='cron'.",
                },
                "interval_seconds": {
                    "type": "integer",
                    "description": "Repeat interval in seconds (minimum 60). Required when schedule_type='interval'.",
                },
                "run_at": {
                    "type": "string",
                    "description": "ISO-8601 datetime string (e.g. '2026-12-03T18:00:00+08:00') for schedule_type='once'.",
                },
                "delay_seconds": {
                    "type": "integer",
                    "description": "Relative delay in seconds from now (e.g. 600 for 10 minutes later) for schedule_type='once'. Prefer this for relative requests like '10分钟后'.",
                },
                "timezone": {
                    "type": "string",
                    "description": "Optional IANA timezone (e.g. 'Asia/Shanghai'). Defaults to server local timezone.",
                },
                "agent_type": {
                    "type": "string",
                    "description": "Optional Heavy-Path agent ID (e.g. 'internal_agent', 'codex', 'claude_code'). Leave empty for default.",
                },
                "max_runs": {
                    "type": "integer",
                    "description": "Optional maximum number of executions before auto-completing.",
                },
                "bind_current_topic": {
                    "type": "boolean",
                    "description": "Whether to bind results to the current topic (default true; set false to auto-create a dedicated topic).",
                },
            },
            "required": ["name", "prompt", "schedule_type"],
        },
    },
    {
        "type": "function",
        "name": "list_scheduled_tasks",
        "description": "List Kiki's configured scheduled tasks (active, paused, or completed) with their IDs, rules, and next run times.",
        "parameters": {
            "type": "object",
            "properties": {
                "include_completed": {
                    "type": "boolean",
                    "description": "Whether to include completed one-shot/finished tasks (default false).",
                }
            },
        },
    },
    {
        "type": "function",
        "name": "update_scheduled_task",
        "description": "Update an existing scheduled task by task_id (pause, resume, edit prompt, or change schedule).",
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Exact scheduled task ID (e.g. 'sched-...').",
                },
                "name": {"type": "string"},
                "prompt": {"type": "string"},
                "status": {
                    "type": "string",
                    "enum": ["active", "paused"],
                    "description": "Set 'paused' to pause or 'active' to resume.",
                },
                "schedule_type": {
                    "type": "string",
                    "enum": ["cron", "interval", "once"],
                },
                "cron_expr": {"type": "string"},
                "interval_seconds": {"type": "integer"},
                "run_at": {"type": "string"},
                "delay_seconds": {"type": "integer"},
                "timezone": {"type": "string"},
                "agent_type": {"type": "string"},
                "max_runs": {"type": "integer"},
            },
            "required": ["task_id"],
        },
    },
    {
        "type": "function",
        "name": "delete_scheduled_task",
        "description": "Permanently delete a scheduled task by task_id.",
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Exact scheduled task ID (e.g. 'sched-...').",
                }
            },
            "required": ["task_id"],
        },
    },
]


class WorkspaceToolExecutor:
    """Executes safe workspace-scoped tools for a specific SessionRun."""

    def __init__(
        self,
        workspace_root: Path,
        artifacts_dir: Path,
        db: Database,
        event_bus: EventBus,
        search_service: Optional[WebSearchService] = None,
        extra_roots: Optional[list[Path]] = None,
        scheduler: Optional[TaskScheduler] = None,
    ) -> None:
        self.workspace_root = workspace_root.resolve()
        self.artifacts_dir = artifacts_dir.resolve()
        self.db = db
        self.event_bus = event_bus
        self.search_service = search_service or WebSearchService(load_settings())
        self.scheduler = scheduler
        roots: list[Path] = [self.workspace_root]
        if extra_roots:
            for r in extra_roots:
                resolved = Path(r).resolve()
                if resolved not in roots:
                    roots.append(resolved)
        self.allowed_roots: list[Path] = roots

    def set_scheduler(self, scheduler: Optional[TaskScheduler]) -> None:
        self.scheduler = scheduler

    def for_workspace(self, resolved: ResolvedWorkspace) -> "WorkspaceToolExecutor":
        """Create a run-scoped executor bound to a resolved topic workspace."""
        return WorkspaceToolExecutor(
            workspace_root=resolved.primary_dir,
            artifacts_dir=resolved.topic_artifacts_dir,
            db=self.db,
            event_bus=self.event_bus,
            search_service=self.search_service,
            extra_roots=resolved.allowed_roots,
            scheduler=self.scheduler,
        )

    def _resolve_safe_path(self, rel_path: str) -> Path:
        raw = (rel_path or ".").strip() or "."
        expanded = Path(os.path.expanduser(raw))
        candidate = expanded.resolve() if expanded.is_absolute() else (self.workspace_root / expanded).resolve()
        for root in self.allowed_roots:
            try:
                candidate.relative_to(root)
                return candidate
            except ValueError:
                continue
        raise PermissionError(f"Access denied outside workspace: {rel_path}")

    def _display_path(self, target: Path) -> str:
        try:
            return str(target.relative_to(self.workspace_root))
        except ValueError:
            return str(target)

    def list_files(self, path: str = ".") -> str:
        target = self._resolve_safe_path(path)
        if not target.exists():
            return f"Error: path '{path}' does not exist."
        if target.is_file():
            return self._display_path(target)

        entries: list[str] = []
        for item in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name)):
            if item.name in IGNORED_DIRS or _is_sensitive_path(item, self.allowed_roots):
                continue
            rel = self._display_path(item)
            entries.append(f"{rel}/" if item.is_dir() else rel)
            if len(entries) >= 200:
                entries.append("... (truncated at 200 entries)")
                break
        return "\n".join(entries) if entries else "(empty directory)"

    def read_file(self, path: str, max_lines: int = 120) -> str:
        target = self._resolve_safe_path(path)
        if _is_sensitive_path(target, self.allowed_roots):
            raise PermissionError(f"Access denied to sensitive file: {path}")
        if not target.exists() or not target.is_file():
            return f"Error: file '{path}' not found."
        capped_lines = max(1, min(int(max_lines or 120), 300))
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:
            return f"Error reading '{path}': {exc}"
        lines = text.splitlines()
        if len(lines) > capped_lines:
            shown = "\n".join(lines[:capped_lines])
            return f"{shown}\n... (truncated: showing {capped_lines}/{len(lines)} lines)"
        return text

    def write_artifact(
        self,
        run_id: str,
        filename: str,
        content: str,
        file_type: str = "markdown",
        description: str = "",
    ) -> str:
        safe_name = Path(filename).name
        if not safe_name or safe_name in {".", ".."}:
            safe_name = "artifact.md"

        run_dir = self.artifacts_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        out_path = (run_dir / safe_name).resolve()
        out_path.write_text(content, encoding="utf-8")

        artifact = self._register_artifact_file(
            run_id, out_path, file_type or "markdown", description,
        )
        return (
            f"Artifact saved at {artifact['file_path']} (id={artifact['id']})\n"
            f"Shell path: {shlex.quote(str(out_path))}"
        )

    def write_binary_artifact(
        self,
        run_id: str,
        filename: str,
        data: bytes,
        file_type: str = "image",
        description: str = "",
    ) -> dict[str, Any]:
        safe_name = Path(filename).name
        if not safe_name or safe_name in {".", ".."}:
            safe_name = "artifact.bin"

        run_dir = self.artifacts_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        out_path = (run_dir / safe_name).resolve()
        out_path.write_bytes(data)

        return self._register_artifact_file(run_id, out_path, file_type or "image", description)

    def _register_artifact_file(
        self, run_id: str, path: Path, file_type: str, description: str = "",
    ) -> dict[str, Any]:
        artifact = self.db.add_artifact(
            run_id=run_id,
            file_path=self._display_path(path),
            file_type=file_type,
            description=description or f"产出文件 {path.name}",
        )
        self.event_bus.publish("artifact_created", {"run_id": run_id, "artifact": artifact})
        return artifact

    async def verify_run_artifacts(self, run_id: str, requirement: ArtifactRequirement) -> bool:
        run_dir = (self.artifacts_dir / run_id).resolve()
        if run_dir.parent != self.artifacts_dir or not run_dir.is_dir():
            return False
        registered = {
            (self.workspace_root / item["file_path"]).resolve(): item
            for item in self.db.list_run_artifacts(run_id)
        }
        verified = False
        for path in sorted(run_dir.rglob("*")):
            if path.is_symlink() or not path.resolve().is_relative_to(run_dir):
                continue
            item = registered.get(path)
            if item and item["file_type"] == "image/screenshot":
                continue
            if _is_sensitive_path(path, run_dir):
                continue
            if not await asyncio.to_thread(is_deliverable, path, requirement):
                continue
            verified = True
            if not item:
                self._register_artifact_file(run_id, path, requirement)
        return verified

    def _ambiguous_script_path(self, run_id: str, command: str) -> Path | None:
        try:
            tokens = shlex.split(command)
        except ValueError:
            return None
        if not tokens:
            return None
        interpreter = Path(tokens[0]).name
        if re.fullmatch(r"python(?:\d+(?:\.\d+)?)?|bash|sh|zsh|node|ruby|perl", interpreter):
            if len(tokens) < 2 or tokens[1].startswith("-"):
                return None
            requested = Path(tokens[1])
        elif tokens[0].startswith("./"):
            requested = Path(tokens[0])
        else:
            return None
        if requested.parent != Path("."):
            return None
        for item in reversed(self.db.list_run_artifacts(run_id)):
            artifact = self.workspace_root / item["file_path"]
            if artifact.name == requested.name:
                return artifact
        return None

    async def run_shell(
        self, run_id: str, command: str, timeout_sec: float = 300.0, *, step_id: int | None = None,
    ) -> tuple[str, bool]:
        cmd = (command or "").strip()
        if not cmd:
            return "Error: empty command.", True
        for pattern in BLOCKED_SHELL_PATTERNS:
            if re.search(pattern, cmd):
                return f"Blocked unsafe command matching safety rule: {cmd}", True
        artifact = self._ambiguous_script_path(run_id, cmd)
        if artifact:
            return f"同名脚本已保存为本轮产物。请使用工具返回的绝对路径：{shlex.quote(str(artifact))}", True

        self.event_bus.append_raw_log(run_id, f"$ {cmd}", stream="stdout")
        env = _sanitized_shell_env()
        env["KIKI_RUN_ARTIFACTS_DIR"] = str(self.artifacts_dir / run_id)
        proc = await asyncio.create_subprocess_shell(
            cmd,
            cwd=str(self.workspace_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )

        stdout_lines: list[str] = []
        stderr_lines: list[str] = []

        async def _drain(stream: asyncio.StreamReader | None, target: list[str], stream_name: str) -> None:
            if stream is None:
                return
            while True:
                raw = await stream.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                target.append(line)
                self.event_bus.append_raw_log(run_id, line, stream=stream_name)  # type: ignore[arg-type]

        try:
            await asyncio.wait_for(
                asyncio.gather(
                    _drain(proc.stdout, stdout_lines, "stdout"),
                    _drain(proc.stderr, stderr_lines, "stderr"),
                    proc.wait(),
                ),
                timeout=timeout_sec,
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            msg = f"Command timed out after {timeout_sec}s"
            self.event_bus.append_raw_log(run_id, msg, stream="stderr")
            if step_id is not None:
                self.db.record_step_evidence(run_id, step_id, {
                    "cwd": str(self.workspace_root), "exit_code": proc.returncode, "timed_out": True,
                })
            return msg, True

        exit_code = proc.returncode
        no_match = _is_search_no_match(cmd, exit_code, stderr_lines)
        child_error = image_tool_failure("\n".join(stdout_lines + stderr_lines))
        evidence: dict[str, Any] = {"cwd": str(self.workspace_root), "exit_code": exit_code}
        if child_error:
            evidence["child_error"] = child_error
        if step_id is not None:
            self.db.record_step_evidence(run_id, step_id, evidence)

        if no_match and not stdout_lines:
            return "(no matches, exit code 1)", False
        stdout = _output_excerpt(stdout_lines, 2500 if stderr_lines else 4000)
        stderr = _output_excerpt(stderr_lines, 1500)
        parts = [f"[exit code {exit_code}]"]
        if child_error:
            parts.append(f"[子任务失败] {child_error}")
        if stdout:
            parts.append(stdout)
        if stderr:
            parts.append(f"[stderr]\n{stderr}")
        if not stdout and not stderr:
            parts.append("(no output)")
        return "\n".join(parts), bool(child_error) or (exit_code != 0 and not no_match)

    def recall_memory(
        self,
        query: str,
        *,
        include_history: bool = True,
        limit: int = 6,
    ) -> str:
        clean_q = (query or "").strip()
        if not clean_q:
            raise ValueError("recall_memory 需要提供非空的查询词 query。")
        capped = max(1, min(int(limit or 6), 15))
        memories = self.db.search_memories(clean_q, limit=capped)
        if memories:
            self.db.touch_memories([m["id"] for m in memories])

        lines: list[str] = [f"记忆检索结果（关键词：{clean_q}）："]
        if memories:
            lines.append("\n### 长期记忆")
            for m in memories:
                pin = " [置顶]" if m.get("pinned") else ""
                lines.append(f"- ({m['id']}) [{m['category']}]{pin} {m['content']}")
        else:
            lines.append("\n### 长期记忆\n（未找到匹配的长期记忆）")

        if include_history:
            history_hits = self.db.search_history(clean_q, limit=capped)
            if history_hits:
                lines.append("\n### 跨话题历史消息")
                for h in history_hits:
                    snippet = " ".join(str(h.get("content") or "").split())
                    if len(snippet) > 180:
                        snippet = snippet[:180] + "…"
                    role_label = "用户" if h.get("role") == "user" else "Kiki"
                    lines.append(f"- [#{h.get('topic_title')}] {role_label}: {snippet}")
            else:
                lines.append("\n### 跨话题历史消息\n（未找到匹配的历史消息）")
        return "\n".join(lines)

    def save_memory(
        self,
        *,
        run_id: str,
        content: str,
        category: str = "preference",
        pinned: bool = False,
    ) -> str:
        run = self.db.get_session_run(run_id) if run_id else None
        source_topic_id = run["topic_id"] if run else None
        mem = self.db.create_memory(
            content=content,
            category=category,
            source_topic_id=source_topic_id,
            confidence=1.0,
            pinned=pinned,
        )
        self.event_bus.publish("memory_updated", {"action": "created", "memory": mem})
        return f"已记住长期记忆 ({mem['id']}, category={mem['category']}): {mem['content']}"

    def forget_memory(
        self,
        *,
        memory_id: Optional[str] = None,
        query: Optional[str] = None,
    ) -> str:
        mid = (memory_id or "").strip() if isinstance(memory_id, str) else ""
        if mid:
            ok = self.db.delete_memory(mid)
            if not ok:
                return f"未找到记忆 ID: {mid}"
            self.event_bus.publish("memory_updated", {"action": "deleted", "memory_id": mid})
            return f"已删除记忆 ({mid})。"

        q = (query or "").strip() if isinstance(query, str) else ""
        if not q:
            raise ValueError("forget_memory 需要提供 memory_id 或 query。")
        matches = self.db.search_memories(q, limit=3)
        if not matches:
            return f"未找到与「{q}」匹配的长期记忆。"
        target = matches[0]
        self.db.delete_memory(target["id"])
        self.event_bus.publish("memory_updated", {"action": "deleted", "memory_id": target["id"]})
        return f"已删除匹配记忆 ({target['id']}): {target['content']}"

    @staticmethod
    def _format_schedule_summary(task: dict[str, Any]) -> str:
        from .scheduler import parse_iso_datetime, resolve_timezone

        tz_name = task.get("timezone") or "Asia/Shanghai"
        stype = task.get("schedule_type")
        if stype == "cron":
            rule = f"cron `{task.get('cron_expr')}` ({tz_name})"
        elif stype == "interval":
            sec = int(task.get("interval_seconds") or 0)
            if sec % 3600 == 0:
                rule = f"每 {sec // 3600} 小时"
            elif sec % 60 == 0:
                rule = f"每 {sec // 60} 分钟"
            else:
                rule = f"每 {sec} 秒"
        else:
            rule = f"一次性 ({tz_name})"

        next_str = "无"
        if task.get("next_run_at"):
            try:
                _, tz = resolve_timezone(tz_name)
                dt_local = parse_iso_datetime(task["next_run_at"]).astimezone(tz)
                next_str = dt_local.strftime("%Y-%m-%d %H:%M:%S %Z")
            except Exception:
                next_str = str(task["next_run_at"])

        status_map = {"active": "启用中", "paused": "已暂停", "completed": "已完成"}
        status_label = status_map.get(task.get("status", ""), str(task.get("status")))
        topic_part = f"，话题: #{task['topic_title']}" if task.get("topic_title") else ""
        return (
            f"({task['id']}) {task['name']} [{status_label}] | 规则: {rule} | "
            f"下次执行: {next_str} | 已执行 {task.get('run_count', 0)} 次{topic_part}"
        )

    def _require_scheduler(self) -> TaskScheduler:
        if self.scheduler is None:
            raise RuntimeError("定时任务调度器未初始化。")
        return self.scheduler

    def create_scheduled_task(
        self,
        *,
        run_id: str,
        name: str,
        prompt: str,
        schedule_type: str,
        cron_expr: Optional[str] = None,
        interval_seconds: Optional[int] = None,
        run_at: Optional[str] = None,
        delay_seconds: Optional[int] = None,
        timezone_name: Optional[str] = None,
        agent_type: Optional[str] = None,
        max_runs: Optional[int] = None,
        bind_current_topic: bool = True,
    ) -> str:
        scheduler = self._require_scheduler()
        topic_id: Optional[str] = None
        if bind_current_topic and run_id:
            run = self.db.get_session_run(run_id)
            if run and run.get("topic_id") and run["topic_id"] != "topic-general":
                topic_id = run["topic_id"]
        task = scheduler.create_task(
            name=name,
            prompt=prompt,
            schedule_type=schedule_type,
            cron_expr=cron_expr,
            interval_seconds=int(interval_seconds) if interval_seconds is not None else None,
            run_at=run_at,
            delay_seconds=int(delay_seconds) if delay_seconds is not None else None,
            timezone_name=timezone_name,
            topic_id=topic_id,
            agent_type=agent_type,
            max_runs=int(max_runs) if max_runs is not None else None,
        )
        return f"已创建定时任务：{self._format_schedule_summary(task)}"

    def list_scheduled_tasks(self, *, include_completed: bool = False) -> str:
        scheduler = self._require_scheduler()
        tasks = scheduler.list_tasks(include_completed=include_completed)
        if not tasks:
            return "当前没有配置任何定时任务。"
        lines = [f"当前共有 {len(tasks)} 个定时任务："]
        for t in tasks:
            lines.append(f"- {self._format_schedule_summary(t)}")
            lines.append(f"  指令: {t['prompt']}")
        return "\n".join(lines)

    def update_scheduled_task(self, *, task_id: str, arguments: dict[str, Any]) -> str:
        scheduler = self._require_scheduler()
        tid = (task_id or "").strip()
        if not tid:
            raise ValueError("update_scheduled_task 需要提供 task_id。")
        kwargs: dict[str, Any] = {}
        if "name" in arguments and arguments["name"] is not None:
            kwargs["name"] = str(arguments["name"])
        if "prompt" in arguments and arguments["prompt"] is not None:
            kwargs["prompt"] = str(arguments["prompt"])
        if "status" in arguments and arguments["status"] is not None:
            kwargs["status"] = str(arguments["status"])
        if "schedule_type" in arguments and arguments["schedule_type"] is not None:
            kwargs["schedule_type"] = str(arguments["schedule_type"])
        if "cron_expr" in arguments:
            kwargs["cron_expr"] = arguments["cron_expr"]
        if "interval_seconds" in arguments:
            val = arguments["interval_seconds"]
            kwargs["interval_seconds"] = int(val) if val is not None else None
        if "run_at" in arguments:
            kwargs["run_at"] = arguments["run_at"]
        if "delay_seconds" in arguments and arguments["delay_seconds"] is not None:
            kwargs["delay_seconds"] = int(arguments["delay_seconds"])
        if "timezone" in arguments and arguments["timezone"] is not None:
            kwargs["timezone_name"] = str(arguments["timezone"])
        if "agent_type" in arguments:
            kwargs["agent_type"] = arguments["agent_type"]
        if "max_runs" in arguments:
            val = arguments["max_runs"]
            kwargs["max_runs"] = int(val) if val is not None else None

        updated = scheduler.update_task(tid, **kwargs)
        if updated is None:
            return f"未找到定时任务 ID: {tid}"
        return f"已更新定时任务：{self._format_schedule_summary(updated)}"

    def delete_scheduled_task(self, *, task_id: str) -> str:
        scheduler = self._require_scheduler()
        tid = (task_id or "").strip()
        if not tid:
            raise ValueError("delete_scheduled_task 需要提供 task_id。")
        ok = scheduler.delete_task(tid)
        if not ok:
            return f"未找到定时任务 ID: {tid}"
        return f"已删除定时任务 ({tid})。"

    async def execute(
        self, run_id: str, name: str, arguments: dict[str, Any], *, step_id: int | None = None,
    ) -> tuple[str, bool]:
        """Execute a non-HITL workspace tool. Returns (result_text, is_error)."""
        try:
            if name == "list_files":
                return self.list_files(path=str(arguments.get("path", "."))), False
            if name == "read_file":
                return (
                    self.read_file(
                        path=str(arguments.get("path", "")),
                        max_lines=int(arguments.get("max_lines", 120)),
                    ),
                    False,
                )
            if name == "write_artifact":
                return (
                    self.write_artifact(
                        run_id=run_id,
                        filename=str(arguments.get("filename", "artifact.md")),
                        content=str(arguments.get("content", "")),
                        file_type=str(arguments.get("file_type", "markdown")),
                        description=str(arguments.get("description", "")),
                    ),
                    False,
                )
            if name == "run_shell":
                out, is_error = await self.run_shell(
                    run_id=run_id,
                    command=str(arguments.get("command", "")),
                    step_id=step_id,
                )
                return out, is_error
            if name == "web_search":
                resp = await self.search_service.search(
                    query=str(arguments.get("query", "")),
                    max_results=int(arguments.get("max_results", 5) or 5),
                    provider=str(arguments.get("provider", "auto") or "auto"),
                    search_depth=str(arguments.get("search_depth", "basic") or "basic"),
                )
                return resp.format_markdown(), False
            if name == "fetch_webpage":
                content = await self.search_service.fetch_webpage(
                    url=str(arguments.get("url", "")),
                    max_chars=int(arguments.get("max_chars", 6000) or 6000),
                )
                return content, False
            if name == "recall_memory":
                return self.recall_memory(
                    query=str(arguments.get("query", "")),
                    include_history=bool(arguments.get("include_history", True)),
                    limit=int(arguments.get("limit", 6) or 6),
                ), False
            if name == "save_memory":
                return self.save_memory(
                    run_id=run_id,
                    content=str(arguments.get("content", "")),
                    category=str(arguments.get("category", "preference") or "preference"),
                    pinned=bool(arguments.get("pinned", False)),
                ), False
            if name == "forget_memory":
                return self.forget_memory(
                    memory_id=arguments.get("memory_id"),
                    query=arguments.get("query"),
                ), False
            if name == "create_scheduled_task":
                return self.create_scheduled_task(
                    run_id=run_id,
                    name=str(arguments.get("name", "")),
                    prompt=str(arguments.get("prompt", "")),
                    schedule_type=str(arguments.get("schedule_type", "")),
                    cron_expr=arguments.get("cron_expr"),
                    interval_seconds=arguments.get("interval_seconds"),
                    run_at=arguments.get("run_at"),
                    delay_seconds=arguments.get("delay_seconds"),
                    timezone_name=arguments.get("timezone"),
                    agent_type=arguments.get("agent_type"),
                    max_runs=arguments.get("max_runs"),
                    bind_current_topic=bool(arguments.get("bind_current_topic", True)),
                ), False
            if name == "list_scheduled_tasks":
                return self.list_scheduled_tasks(
                    include_completed=bool(arguments.get("include_completed", False)),
                ), False
            if name == "update_scheduled_task":
                return self.update_scheduled_task(
                    task_id=str(arguments.get("task_id", "")),
                    arguments=arguments,
                ), False
            if name == "delete_scheduled_task":
                return self.delete_scheduled_task(
                    task_id=str(arguments.get("task_id", "")),
                ), False
            return f"Unknown tool: {name}", True
        except Exception as exc:
            return f"Tool '{name}' failed: {exc}", True
