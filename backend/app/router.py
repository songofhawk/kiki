"""Decision Router and Fast-Path streaming reply service for Kiki V1."""

from __future__ import annotations

import asyncio
import inspect
import logging
from typing import Any, Callable, Literal, Optional

from .adapters import AdapterRegistry
from .db import GENERAL_TOPIC_ID, Database
from .llm import KikiLLMClient, default_heavy_ack_text
from .schemas import RouteDecision
from .sse import EventBus

logger = logging.getLogger(__name__)


class DecisionRouter:
    """Routes incoming messages to Fast-Path or Heavy-Path and resolves Topic assignment."""

    def __init__(
        self,
        db: Database,
        llm: KikiLLMClient,
        event_bus: EventBus,
        *,
        adapter_registry: Optional[AdapterRegistry] = None,
        status_provider: Optional[Callable[[], str]] = None,
        active_runs_provider: Optional[Callable[[], list[dict[str, Any]]]] = None,
        backtrack_batch_size: int = 6,
        max_backtrack_batches: int = 6,
        recent_context_limit: int = 10,
    ) -> None:
        self.db = db
        self.llm = llm
        self.event_bus = event_bus
        self.adapter_registry = adapter_registry
        self._status_provider = status_provider
        self._active_runs_provider = active_runs_provider
        self.backtrack_batch_size = backtrack_batch_size
        self.max_backtrack_batches = max_backtrack_batches
        self.recent_context_limit = recent_context_limit
        self._active_routes: int = 0

    @property
    def is_busy(self) -> bool:
        return self._active_routes > 0

    def set_status_provider(self, provider: Optional[Callable[[], str]]) -> None:
        self._status_provider = provider

    def _available_adapters_payload(self) -> list[dict[str, Any]]:
        if self.adapter_registry is None:
            return []
        return [info.to_dict() for info in self.adapter_registry.list_infos()]

    def _active_runs_payload(self, *, topic_id: Optional[str] = None) -> list[dict[str, Any]]:
        if self._active_runs_provider is None:
            return []
        runs = self._active_runs_provider() or []
        if topic_id:
            return [r for r in runs if r.get("topic_id") == topic_id]
        return runs

    async def _call_route_message(
        self,
        content: str,
        active_topics: list[dict[str, Any]],
        recent_messages: list[dict[str, Any]],
        *,
        forced_agent_type: Optional[str] = None,
        default_agent_type: Optional[str] = None,
        active_runs: Optional[list[dict[str, Any]]] = None,
        attachments: Optional[list[dict[str, Any]]] = None,
    ) -> RouteDecision:
        sig = inspect.signature(self.llm.route_message)
        has_varkw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        kwargs: dict[str, Any] = {}
        if has_varkw or "recent_messages" in sig.parameters:
            kwargs["recent_messages"] = recent_messages
        if has_varkw or "available_adapters" in sig.parameters:
            kwargs["available_adapters"] = self._available_adapters_payload()
        if has_varkw or "forced_agent_type" in sig.parameters:
            kwargs["forced_agent_type"] = forced_agent_type
        if has_varkw or "default_agent_type" in sig.parameters:
            kwargs["default_agent_type"] = default_agent_type
        if has_varkw or "active_runs" in sig.parameters:
            kwargs["active_runs"] = active_runs or []
        if attachments and (has_varkw or "attachments" in sig.parameters):
            kwargs["attachments"] = attachments
        return await self.llm.route_message(content, active_topics, **kwargs)

    async def _backtrack_general_messages(
        self,
        *,
        target_topic: dict[str, Any],
        trigger_content: str,
    ) -> list[dict[str, Any]]:
        """Iteratively scan 日常闲聊 upwards and pull older messages belonging to target_topic."""
        if not hasattr(self.llm, "select_backtrack_messages"):
            return []

        cursor_rowid: Optional[int] = None
        reassigned_all: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        for _batch_idx in range(self.max_backtrack_batches):
            candidates, min_candidate_rowid = self.db.list_topic_messages_page_before(
                GENERAL_TOPIC_ID,
                before_rowid=cursor_rowid,
                limit=self.backtrack_batch_size,
            )
            if not candidates or min_candidate_rowid is None:
                break

            decision = await self.llm.select_backtrack_messages(
                target_topic=target_topic,
                trigger_content=trigger_content,
                candidate_messages=candidates,
                already_matched_messages=reassigned_all,
            )
            candidate_ids = {m["id"] for m in candidates}
            matched_ids = [
                mid
                for mid in dict.fromkeys(decision.matched_message_ids)
                if mid in candidate_ids and mid not in seen_ids
            ]
            if not matched_ids:
                break

            expanded_ids, min_expanded_rowid = self.db.expand_paired_topic_messages(
                GENERAL_TOPIC_ID, matched_ids
            )
            to_reassign = [mid for mid in expanded_ids if mid not in seen_ids]
            if not to_reassign:
                break

            updated_batch = self.db.reassign_messages_topic(
                to_reassign, target_topic["id"], backtracked=True
            )
            if not updated_batch:
                break

            for msg in updated_batch:
                seen_ids.add(msg["id"])
            # Prepend older batch before newer batches to maintain chronological order
            reassigned_all = updated_batch + reassigned_all

            # Continue backtracking upwards strictly older than this batch (and any expanded pair)
            next_cursor = min_candidate_rowid
            if min_expanded_rowid is not None and min_expanded_rowid < next_cursor:
                next_cursor = min_expanded_rowid
            cursor_rowid = next_cursor

        if reassigned_all:
            enriched_out: list[dict[str, Any]] = []
            for msg in reassigned_all:
                if msg.get("session_run"):
                    msg = dict(msg)
                    msg["session_run"] = self.event_bus.enrich_run(msg["session_run"])
                enriched_out.append(msg)
                self.event_bus.publish("message_updated", {"message": msg})

            general_topic = self.db.get_topic(GENERAL_TOPIC_ID)
            if general_topic:
                self.event_bus.publish("topic_updated", {"topic": general_topic})
            refreshed_target = self.db.get_topic(target_topic["id"])
            if refreshed_target:
                self.event_bus.publish("topic_updated", {"topic": refreshed_target})
            return enriched_out

        return []

    async def route(
        self,
        content: str,
        focus_topic_id: Optional[str] = None,
        quoted_topic_id: Optional[str] = None,
        force_path: Optional[Literal["fast", "heavy"]] = None,
        force_agent_type: Optional[str] = None,
        default_agent_type: Optional[str] = None,
        attachments: Optional[list[dict[str, Any]]] = None,
    ) -> tuple[RouteDecision, dict[str, Any], bool, list[dict[str, Any]]]:
        """Return (RouteDecision, resolved_topic_dict, topic_created, reassigned_messages)."""
        self._active_routes += 1
        published_thinking = False
        had_error = False
        explicit_agent = (
            self.adapter_registry.try_resolve_type(force_agent_type)
            if self.adapter_registry is not None
            else (force_agent_type.strip() if force_agent_type else None)
        )
        preferred_default_agent = (
            self.adapter_registry.try_resolve_type(default_agent_type)
            if self.adapter_registry is not None
            else (default_agent_type.strip() if default_agent_type else None)
        )
        if preferred_default_agent and preferred_default_agent.lower() == "auto":
            preferred_default_agent = None
        try:
            # 1. Quoted message or Topic Focus Mode locks topic assignment,
            # while still classifying path when force_path is auto (None).
            locked_topic_id = quoted_topic_id or focus_topic_id
            if locked_topic_id:
                is_quoted_lock = bool(quoted_topic_id)
                topic = self.db.get_topic(locked_topic_id)
                if topic is None:
                    raise KeyError(f"Topic not found: {locked_topic_id}")
                if force_path is not None:
                    decision = RouteDecision(
                        path=force_path,
                        topic_action="reuse",
                        topic_id=topic["id"],
                        new_topic_title=None,
                        agent_type=explicit_agent if force_path == "heavy" else None,
                        confidence=1.0,
                        reasoning=(
                            "引用消息自动归属原话题（手动指定路径）"
                            if is_quoted_lock
                            else "Topic Focus Mode 锁定当前话题（手动指定路径）"
                        ),
                    )
                    return decision, topic, False, []

                published_thinking = True
                self.event_bus.publish_kiki_status(
                    "thinking",
                    reason=(
                        "Kiki 正在结合引用消息判断任务意图..."
                        if is_quoted_lock
                        else "Kiki 正在判断当前话题内的任务意图..."
                    ),
                )
                topic_recent_messages = self.db.get_recent_messages_with_topic(
                    limit=self.recent_context_limit,
                    topic_id=topic["id"],
                    exclude_interim=True,
                )
                topic_active_runs = self._active_runs_payload(topic_id=topic["id"])
                raw_decision = await self._call_route_message(
                    content,
                    [topic],
                    topic_recent_messages,
                    forced_agent_type=explicit_agent,
                    default_agent_type=preferred_default_agent,
                    active_runs=topic_active_runs,
                    attachments=attachments,
                )
                resolved_agent = explicit_agent or (
                    self.adapter_registry.try_resolve_type(raw_decision.agent_type)
                    if self.adapter_registry is not None
                    else raw_decision.agent_type
                )
                promoted_path = (
                    "heavy"
                    if raw_decision.path == "fast" and raw_decision.agent_type and not explicit_agent
                    else raw_decision.path
                )
                decision = raw_decision.model_copy(
                    update={
                        "path": promoted_path,
                        "topic_action": "reuse",
                        "topic_id": topic["id"],
                        "new_topic_title": None,
                        "agent_type": resolved_agent if promoted_path == "heavy" else None,
                        "confidence": 1.0,
                    }
                )
                return decision, topic, False, []

            # 2. All Stream mode: invoke Decision Model with recent context
            published_thinking = True
            self.event_bus.publish_kiki_status("thinking", reason="Kiki 正在判断意图与话题...")
            active_topics = self.db.list_topics(include_archived=False)
            recent_messages = self.db.get_recent_messages_with_topic(
                limit=self.recent_context_limit,
                exclude_interim=True,
            )
            latest_msg = self.db.get_latest_message()
            active_runs = self._active_runs_payload()
            decision = await self._call_route_message(
                content,
                active_topics,
                recent_messages,
                forced_agent_type=explicit_agent,
                default_agent_type=preferred_default_agent,
                active_runs=active_runs,
                attachments=attachments,
            )

            # If router decided to steer/cancel an active run, align topic to that run's topic
            if decision.run_action in ("steer", "cancel") and decision.target_run_id:
                matched_active = next(
                    (r for r in active_runs if r.get("id") == decision.target_run_id),
                    None,
                )
                if matched_active and matched_active.get("topic_id"):
                    decision = decision.model_copy(
                        update={
                            "topic_action": "reuse",
                            "topic_id": matched_active["topic_id"],
                            "new_topic_title": None,
                        }
                    )

            if force_path is not None:
                decision = decision.model_copy(update={"path": force_path})
            elif decision.path == "fast" and decision.agent_type and not explicit_agent:
                decision = decision.model_copy(update={"path": "heavy"})

            resolved_agent = explicit_agent or (
                self.adapter_registry.try_resolve_type(decision.agent_type)
                if self.adapter_registry is not None
                else decision.agent_type
            )
            decision = decision.model_copy(
                update={"agent_type": resolved_agent if decision.path == "heavy" else None}
            )

            # 3. Resolve topic_action
            topic_created = False
            topic: Optional[dict[str, Any]] = None

            if decision.topic_action == "reuse" and decision.topic_id:
                topic = self.db.get_topic(decision.topic_id)
                if topic is None:
                    # Model hallucinated a non-existent topic ID; fallback gracefully
                    title = decision.new_topic_title or self._fallback_title(content)
                    topic = self.db.create_topic(title=title)
                    topic_created = True
                    decision = decision.model_copy(
                        update={"topic_action": "create", "topic_id": topic["id"], "new_topic_title": title}
                    )
            elif decision.topic_action == "create":
                title = (decision.new_topic_title or "").strip() or self._fallback_title(content)
                topic = self.db.create_topic(title=title)
                topic_created = True
                decision = decision.model_copy(update={"topic_id": topic["id"], "new_topic_title": title})
            else:
                # topic_action == "none": bind to default general lounge topic to satisfy FK
                topic = self.db.ensure_general_topic()
                decision = decision.model_copy(update={"topic_id": topic["id"]})

            if topic_created:
                self.event_bus.publish("topic_created", {"topic": topic})

            # 4. Backtrack 日常闲聊 upwards if a real topic was created or resumed right after casual chat
            reassigned_messages: list[dict[str, Any]] = []
            should_backtrack = topic["id"] != GENERAL_TOPIC_ID and (
                topic_created
                or (
                    decision.topic_action == "reuse"
                    and latest_msg is not None
                    and latest_msg["topic_id"] == GENERAL_TOPIC_ID
                )
            )
            if should_backtrack:
                self.event_bus.publish_kiki_status("thinking", reason="Kiki 正在整理话题上下文...")
                reassigned_messages = await self._backtrack_general_messages(
                    target_topic=topic,
                    trigger_content=content,
                )
                if reassigned_messages:
                    topic = self.db.get_topic(topic["id"]) or topic

            return decision, topic, topic_created, reassigned_messages
        except Exception:
            had_error = True
            raise
        finally:
            self._active_routes = max(0, self._active_routes - 1)
            if had_error and published_thinking:
                next_status = self._status_provider() if self._status_provider else (
                    "thinking" if self._active_routes > 0 else "idle"
                )
                self.event_bus.publish_kiki_status(next_status)  # type: ignore[arg-type]

    @staticmethod
    def _fallback_title(content: str) -> str:
        clean = " ".join(content.strip().split())
        if len(clean) <= 18:
            return clean or "新话题"
        return clean[:18] + "…"


class FastPathService:
    """Streams lightweight foreground replies via SSE and persists final content."""

    def __init__(
        self,
        db: Database,
        llm: KikiLLMClient,
        event_bus: EventBus,
        idle_status_provider: Optional[Callable[[], str]] = None,
    ) -> None:
        self.db = db
        self.llm = llm
        self.event_bus = event_bus
        self._idle_status_provider = idle_status_provider
        self._tasks: set[asyncio.Task[Any]] = set()
        self._active_message_ids: set[str] = set()

    @property
    def is_busy(self) -> bool:
        return bool(self._active_message_ids)

    def set_idle_status_provider(self, provider: Optional[Callable[[], str]]) -> None:
        self._idle_status_provider = provider

    def start_reply(
        self,
        topic: dict[str, Any],
        user_content: str,
        user_message_id: str,
        attachments: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        """Create placeholder assistant message and spawn background streaming task."""
        topic_id = topic["id"]
        # Capture history (including session_run status) before creating the empty placeholder
        history = self.db.get_recent_messages_with_topic(limit=12, topic_id=topic_id)
        # Remove the current user message from history so it isn't duplicated (safe under concurrency)
        history = [m for m in history if m.get("id") != user_message_id]
        core_memories = (
            self.db.list_core_memories(limit=20)
            if hasattr(self.db, "list_core_memories")
            else []
        )

        placeholder = self.db.create_message(
            topic_id=topic_id,
            role="assistant",
            content="",
            metadata={"streaming": True, "reply_to": user_message_id, "path": "fast"},
        )
        self._active_message_ids.add(placeholder["id"])
        self.event_bus.publish("message_created", {"message": placeholder})

        task = asyncio.create_task(
            self._stream_reply_task(
                message_id=placeholder["id"],
                topic_id=topic_id,
                topic_title=topic["title"],
                topic_summary=topic.get("summary"),
                core_memories=core_memories,
                user_content=user_content,
                history=history,
                attachments=list(attachments or []),
            )
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return placeholder

    async def _stream_reply_task(
        self,
        message_id: str,
        topic_id: str,
        topic_title: str,
        user_content: str,
        history: list[dict[str, str]],
        topic_summary: Optional[str] = None,
        core_memories: Optional[list[dict[str, Any]]] = None,
        attachments: Optional[list[dict[str, Any]]] = None,
    ) -> None:
        self.event_bus.publish_kiki_status("thinking", reason="Kiki 正在回复...")
        chunks: list[str] = []
        cancelled = False
        try:
            sig = inspect.signature(self.llm.stream_fast_reply)
            has_varkw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            extra_kwargs: dict[str, Any] = {}
            if has_varkw or "topic_summary" in sig.parameters:
                extra_kwargs["topic_summary"] = topic_summary
            if has_varkw or "core_memories" in sig.parameters:
                extra_kwargs["core_memories"] = core_memories
            if attachments and (has_varkw or "attachments" in sig.parameters):
                extra_kwargs["attachments"] = attachments
            async for delta in self.llm.stream_fast_reply(
                content=user_content,
                history=history,
                topic_title=topic_title,
                **extra_kwargs,
            ):
                chunks.append(delta)
                self.event_bus.publish(
                    "message_delta",
                    {
                        "message_id": message_id,
                        "topic_id": topic_id,
                        "delta": delta,
                    },
                )
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception as exc:
            logger.exception("Unexpected error during fast reply stream: %s", exc)
            err_msg = "喵呜，回复时遇到了一点小问题，请再试一次。"
            chunks.append(err_msg)
            self.event_bus.publish(
                "message_delta",
                {"message_id": message_id, "topic_id": topic_id, "delta": err_msg},
            )
        finally:
            self._active_message_ids.discard(message_id)
            fallback_empty = "（回复已中断）" if cancelled else "喵？我刚刚没听清，能再说一遍吗？"
            final_text = "".join(chunks).strip() or fallback_empty
            complete_meta: dict[str, Any] = {"streaming": False}
            used_model = getattr(self.llm, "last_used_model", None)
            used_provider = getattr(self.llm, "last_used_provider", None)
            if isinstance(used_model, str) and used_model.strip():
                complete_meta["model_used"] = used_model.strip()
            if isinstance(used_provider, str) and used_provider.strip():
                complete_meta["provider_used"] = used_provider.strip()
            completed = self.db.update_message(
                message_id,
                content=final_text,
                metadata=complete_meta,
            )
            if completed:
                self.event_bus.publish("message_completed", {"message": completed})
            if self._idle_status_provider:
                next_status = self._idle_status_provider()
            else:
                next_status = "thinking" if self.is_busy else "idle"
            self.event_bus.publish_kiki_status(next_status)  # type: ignore[arg-type]

    def start_heavy_ack(
        self,
        topic: dict[str, Any],
        user_content: str,
        user_message_id: str,
        *,
        run_id: str,
        agent_type: Optional[str] = None,
        ack_kind: Literal["new_run", "steer", "hitl_resume"] = "new_run",
        run_context: Optional[str] = None,
        attachments: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        """Create placeholder assistant ack message and stream quick Heavy-Path feedback."""
        topic_id = topic["id"]
        history = self.db.get_recent_messages_with_topic(
            limit=8, topic_id=topic_id, exclude_interim=True
        )
        history = [m for m in history if m.get("id") != user_message_id]

        ack_metadata: dict[str, Any] = {
            "streaming": True,
            "reply_to": user_message_id,
            "path": "heavy",
            "source": "heavy_ack",
            "ack_kind": ack_kind,
            "ack_run_id": run_id,
        }
        if agent_type:
            ack_metadata["agent_type"] = agent_type

        placeholder = self.db.create_message(
            topic_id=topic_id,
            role="assistant",
            content="",
            metadata=ack_metadata,
        )
        self._active_message_ids.add(placeholder["id"])
        self.event_bus.publish("message_created", {"message": placeholder})

        task = asyncio.create_task(
            self._stream_heavy_ack_task(
                message_id=placeholder["id"],
                topic_id=topic_id,
                topic_title=topic["title"],
                user_content=user_content,
                history=history,
                ack_kind=ack_kind,
                run_context=run_context,
                attachments=list(attachments or []),
            )
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return placeholder

    async def _stream_heavy_ack_task(
        self,
        message_id: str,
        topic_id: str,
        topic_title: str,
        user_content: str,
        history: list[dict[str, Any]],
        ack_kind: Literal["new_run", "steer", "hitl_resume"] = "new_run",
        run_context: Optional[str] = None,
        attachments: Optional[list[dict[str, Any]]] = None,
    ) -> None:
        self.event_bus.publish_kiki_status("thinking", reason="Kiki 正在回应...")
        chunks: list[str] = []
        fallback_text = default_heavy_ack_text(ack_kind)
        try:
            stream_fn = getattr(self.llm, "stream_heavy_ack", None)
            if callable(stream_fn):
                sig = inspect.signature(stream_fn)
                has_varkw = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                )
                extra_kwargs: dict[str, Any] = {}
                if attachments and (has_varkw or "attachments" in sig.parameters):
                    extra_kwargs["attachments"] = attachments
                async for delta in stream_fn(
                    content=user_content,
                    history=history,
                    topic_title=topic_title,
                    ack_kind=ack_kind,
                    run_context=run_context,
                    **extra_kwargs,
                ):
                    if not delta:
                        continue
                    chunks.append(delta)
                    self.event_bus.publish(
                        "message_delta",
                        {
                            "message_id": message_id,
                            "topic_id": topic_id,
                            "delta": delta,
                        },
                    )
            else:
                chunks.append(fallback_text)
                self.event_bus.publish(
                    "message_delta",
                    {
                        "message_id": message_id,
                        "topic_id": topic_id,
                        "delta": fallback_text,
                    },
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Heavy-Ack stream failed, using fallback text: %s", exc)
            if not chunks:
                chunks.append(fallback_text)
                self.event_bus.publish(
                    "message_delta",
                    {
                        "message_id": message_id,
                        "topic_id": topic_id,
                        "delta": fallback_text,
                    },
                )
        finally:
            self._active_message_ids.discard(message_id)
            final_text = "".join(chunks).strip() or fallback_text
            completed = self.db.update_message(
                message_id,
                content=final_text,
                metadata={"streaming": False},
            )
            if completed:
                self.event_bus.publish("message_completed", {"message": completed})
            if self._idle_status_provider:
                next_status = self._idle_status_provider()
            else:
                next_status = "thinking" if self.is_busy else "idle"
            self.event_bus.publish_kiki_status(next_status)  # type: ignore[arg-type]

    async def shutdown(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
