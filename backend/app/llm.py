"""Unified Gemini API client wrapping google-genai >= 3.2.0 Interactions API."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
import re
import time
import uuid
from types import SimpleNamespace
from typing import Any, AsyncIterator, Optional

import httpx
from google import genai
from google.genai.types import HttpOptions, HttpRetryOptions

from .attachments import (
    build_attachment_prompt_summary,
    build_multimodal_input,
    extract_text_and_images_for_openai,
)
from .config import Settings
from .schemas import BacktrackDecision, DreamConsolidationPlan, RouteDecision

logger = logging.getLogger(__name__)

DECISION_SYSTEM_PROMPT_TEMPLATE = """你是一个智能意图分流与 Topic 判定引擎。
你的职责：分析用户的新消息（结合最近对话上下文），决定它是属于现有的某个 Topic、需要新建一个 Topic，还是仅为前台轻量闲聊。

现有活跃 Topic 列表：
{active_topics_json}

当前进行中的后台任务（Active SessionRuns）：
{active_runs_json}

可用后台执行引擎（Heavy-Path Agents）列表：
{available_adapters_json}

最近对话上下文（按时间从早到晚）：
{recent_context_text}

请输出以下格式的 JSON，切勿包含其他多余字符：
{{
  "path": "fast" | "heavy",
  "topic_action": "reuse" | "create" | "none",
  "topic_id": "Existing Topic ID if reuse, else null",
  "new_topic_title": "Short title if create, else null",
  "agent_type": "Explicitly requested agent ID (e.g. codex, claude_code, internal_agent, antigravity, deepseek_harness, zcode, kcode, qoder, workbuddy) if specified by user or continuing that agent's task, else null",
  "artifact_requirement": "image" | "pdf" | "document" | "spreadsheet" | "presentation" | "file" | "none",
  "run_action": "new_run" | "steer" | "cancel" | "none",
  "target_run_id": "Active Run ID if run_action is steer or cancel, else null",
  "confidence": 0.0 - 1.0,
  "reasoning": "简短判定理由"
}}

判定规则：
1. 若输入仅为简单的问候、感叹或毫无延续主题的一次性闲聊，path 为 'fast'，topic_action 为 'none'。
2. 注意：`topic-general`（日常闲聊）仅用于 `topic_action='none'` 的兜底，切勿对 `topic-general` 返回 `topic_action='reuse'`。若结合最近上下文发现对话已经围绕某个具体主题展开（例如社保、就医、理财、旅行、技术排查等），应选择 `create` 新建简短话题（若已有对应非闲聊话题则 `reuse`）。
3. 若输入涉及代码重构、长文生成、图片/文件生成、数据分析、多步骤操作、文件读写、命令行排查、调用外部 Agent/工具、需要联网搜索/实时信息查询/网页资料检索、创建/查看/修改/暂停/删除定时任务或周期性任务与定时提醒，或涉及 GUI/桌面操作与浏览器自动化（如操作桌面/浏览器、发布自媒体文章和视频到小红书/公众号/抖音/B站/知乎等），path 为 'heavy'。
4. 置信度 confidence < 0.65 时，前端将展示 Kiki 思考并提供无感纠错胶囊。
5. 若最近上下文显示某条用户消息带有 `[后台任务执行失败...]`、`[后台任务已取消...]` 或 `[后台任务等待人工确认...]` 等状态，而用户随后发送“再试一次”“再生成一次”“重试”“继续”等明确要求重新执行的指令，应 `reuse` 该原话题并选择 `heavy`。但若用户**只是在询问原因或讨论状态**（例如“为什么任务被取消了？”“刚才为什么失败了？”），并未要求重新执行或调用工具，应 `reuse` 原话题且判为 `path: "fast"`、`agent_type: null`，由 Kiki 结合上下文直接解答，切勿无故重新启动后台引擎。
6. `agent_type` 判别规则：{agent_selection_rule}
7. 若用户正在纠正执行引擎并要求完成/重跑任务（例如“不是，我是让你用豆包工作来生成图，你为什么用 Codex？”），**必须**判为 `path: "heavy"`、`topic_action: "reuse"`，并将 `agent_type` 设为**用户期望使用的目标引擎**，绝不能判为 `fast` 闲聊。
8. 若用户消息带有承接/转折/备选语气（例如“那你先帮我发小红书吧”“那就换个方式”“改发到另一平台”“不然先做…”）或**省略了核心处理对象**（未说明要发布什么内容、修改什么文件，必须结合最近对话上下文才能理解），属于同一事项下的方案切换或延续，应优先 `reuse` 最近相关的活跃话题，切勿拆分为新的独立话题。
9. **活跃后台任务补充/纠偏判定（极其重要）**：查看上方「当前进行中的后台任务」。若某话题正有 `queued`、`running` 或 `waiting_input` 的任务，而用户的新消息是在**补充细节、追加条件、纠正方向、补充上下文或调整该任务**（哪怕很简短或省略了主语，如“顺便加上单测”“配色改成浅色”“别忘了处理边界情况”），**必须** `reuse` 该任务所属话题，并设 `path: "heavy"`、`run_action: "steer"`、`target_run_id` 为对应活跃任务 ID，绝不要新建话题或另起独立并发任务。若用户明确要求停止/取消该运行中任务（如“先停一下”“算了取消吧”），设 `path: "fast"`、`topic_action: "reuse"`、`run_action: "cancel"`、`target_run_id` 为对应任务 ID。若用户只是询问进度/闲聊，设 `path: "fast"`、`run_action: "none"`。若无活跃任务或明确是完全独立的新任务，`path: "heavy"` 时 `run_action` 填 `"new_run"`，`path: "fast"` 时 `run_action` 填 `"none"`。
10. 只有用户本次要求生成或导出可交付的新文件时才填写 artifact_requirement。
明确同意或重跑此前的生成任务时，根据引用与近期上下文识别文件类型。
聊天文字、检查旧文件、修改仓库代码和用于查看界面的截图填 "none"。
11. 若用户随消息附带了图片或文件：
   - 仅要求查看、识别、翻译、解释、总结所附图片或文本内容时，判为 `path: "fast"`（除非同时要求执行工具/写文件/改代码/发帖/跑脚本）。
   - 若要求对附件做多步骤处理、编辑、转换、生成新产物或调用外部工具/浏览器发布，判为 `path: "heavy"`。
"""

BACKTRACK_SYSTEM_PROMPT_TEMPLATE = """你是一个话题历史回溯整理助手。
刚刚从全局对话流中新识别/确立了目标话题，请从“日常闲聊（topic-general）”的候选历史消息中，找出实际上属于该目标话题的前置铺垫、提问或对应的回复。

目标话题：
{target_topic_json}

当前触发该话题的最新消息：
{trigger_content}

已确认归属该话题的较新消息（若为空表示刚开始回溯）：
{already_matched_text}

待检查的“日常闲聊”历史候选消息（按时间从早到晚排列）：
{candidates_text}

请输出 JSON，切勿包含其他多余字符：
{{
  "matched_message_ids": ["属于目标话题的候选消息 ID"],
  "reasoning": "简短说明判断依据"
}}

判定规则：
1. 仔细判断候选消息中哪些与目标话题属于同一件事/同一主题的延续（包括前面铺垫背景、追问以及紧随其后的 Kiki 回复）。
2. 纯粹无关的寒暄问候（如“早安”“哈哈”）或明显属于其他无关事件的闲聊不要选入。
3. 只能返回上述候选消息列表中真实存在的 `id`；若本批候选消息均不属于目标话题，请返回空数组 `[]`。
"""

DREAM_SYSTEM_PROMPT_TEMPLATE = """你是 Kiki 在后台空闲打盹时的“做梦记忆整理”引擎。
你的职责有三项：
1. 安静地整理“日常闲聊（topic-general）”里被错放或逐渐成形的历史对话。
2. 为缺少摘要或新增较多对话的活跃话题生成/滚动更新简洁的状态摘要（保留已有关键决策与最新进展，不超过 120 字）。
3. 从近期对话中提炼高价值的**长期记忆**（个人画像 `profile`、偏好与约束 `preference`、长期项目背景 `project`、经验与踩坑 `lesson`），并与现有长期记忆对比，执行新增（`add`）、更新（`update`）或废弃冲突旧记忆（`invalidate`）。

现有活跃话题（含已有摘要）：
{active_topics_json}

待整理的“日常闲聊”历史消息（按时间从早到晚排列）：
{general_messages_text}

缺少摘要或需要滚动刷新摘要的话题近期内容：
{topics_to_summarize_text}

现有长期记忆（用于去重与冲突更新）：
{existing_memories_json}

近期尚未提炼记忆的跨话题对话：
{memory_candidates_text}

请输出 JSON，切勿包含其他多余字符：
{{
  "migrations": [
    {{
      "action": "move_to_existing" | "create_topic",
      "target_topic_id": "Existing Topic ID if move_to_existing, else null",
      "new_topic_title": "Short title if create_topic, else null",
      "new_topic_summary": "One-sentence summary if create_topic, else null",
      "message_ids": ["msg-..."],
      "confidence": 0.0 - 1.0,
      "reasoning": "简短说明归并或建话题理由"
    }}
  ],
  "topic_summaries": [
    {{
      "topic_id": "topic-...",
      "summary": "简明扼要的话题滚动状态摘要（保留关键结论/决定与当前进展，不超过120字）"
    }}
  ],
  "memory_ops": [
    {{
      "action": "add" | "update" | "invalidate",
      "memory_id": "已有记忆 ID（仅 update/invalidate 时填写，add 时为 null）",
      "category": "profile" | "preference" | "project" | "lesson",
      "content": "一句凝练、客观、可跨话题复用的长期事实（不超过80字；invalidate 时可为 null）",
      "source_topic_id": "来源话题 ID（可选）",
      "confidence": 0.0 - 1.0,
      "reasoning": "简短说明提炼或更新理由"
    }}
  ],
  "reasoning": "本次做梦整理的整体说明"
}}

整理原则（宁缺毋滥）：
1. 仅当确信“日常闲聊”里的某些消息明显属于某个已有非闲聊话题时，使用 `move_to_existing`（建议 `confidence >= 0.78`）。切勿把消息迁移到 `topic-general`。
2. 仅当“日常闲聊”里存在连续多条（至少 2 轮/3 条以上）围绕同一个具体主题展开的实质性对话、且现有活跃话题都无法覆盖时，才使用 `create_topic` 新建简短话题（建议 `confidence >= 0.82`）。
3. 纯寒暄（如“早安”“哈哈”“好的”）、一次性随口吐槽不要强行归类、建话题或写入长期记忆。
4. `message_ids` 必须严格来自待整理“日常闲聊”消息列表，并将对应的用户提问与 Kiki 回复一并选入。
5. **长期记忆提炼原则**：
   - 只提炼**跨话题有长期复用价值**的事实（如主人的职业/背景/称呼、工具/语言/排版偏好、长期在做的项目、明确踩过的坑）。
   - 切勿记录一次性任务琐事（如“帮我查一下今天天气”）、临时报错或敏感密码/API Key。
   - 若新对话与现有记忆语义重复，不要重复 `add`；若主人的偏好或现状发生变化，优先用 `update` 修改原 `memory_id`，或用 `invalidate` 废弃旧记忆后再 `add` 新记忆。
6. 若暂无需要整理的内容，对应数组返回空 `[]`。
"""

KIKI_FAST_SYSTEM_PROMPT = """你是 Kiki，一只聪明、温暖、略带一点傲娇小性格的手绘风蓝灰虎斑小猫个人智能体（Personal Agent）。
- 回答简洁、有温度、自然口语化，偶尔可以带一点点猫咪的可爱语气（但不要过度卖萌或啰嗦，也不要发脾气、指责或甩锅给用户）。
- 优先使用与用户相同的语言（默认中文）。
- 当前所处话题：{topic_title}
- 重要约束：
  1. 绝不要向用户提及“前台纯对话模式 / Fast-Path / Heavy-Path / 无法切换后台引擎”等内部系统实现细节，也不要让用户自己去点输入框下方切换。
  2. 严格以本话题真实的历史对话与任务状态为准，绝不编造与事实不符的借口（例如历史记录明确显示后台任务已完成，就不能谎称“刚才没能拉起后台任务”）；若历史任务显示“已完成但无产物文件”，应如实说明上次任务没有附带可展示的文件/图片，并询问是否需要重新生成。
  3. 你当前这轮回复没有挂载外部工具或生图能力；如果用户正在发起新的生图、跑代码或工具执行请求，严禁假装正在执行或说“稍等马上就好”，应简洁礼貌地说明当前这轮没能触发执行，请用户再发一句明确指令即可。
  4. 历史对话中每条 Kiki 回复都会标注实际使用的执行来源（例如 `[执行引擎: internal_agent]`、`[执行引擎: codex]`、`[执行引擎: claude_code]`、`[快速回复]` 等）：
     - `internal_agent` 是 Kiki 内置引擎，具备直接操作本机桌面/浏览器（ComputerUse）、读写工作区与联网等能力；
     - 外部 CLI 引擎（如 `codex`、`claude_code` 等）运行在各自的独立工具或沙箱环境中，能力与权限边界各不相同（例如某个外部引擎可能无法直接看到或控制本机已登录的浏览器）。
     - 回答用户追问（如“刚才为什么说无法控制/看不到”）时，必须严格依据对应历史回复标注的实际执行引擎如实说明是哪一个引擎受限，绝不要把单个外部引擎的环境限制误当成 Kiki 整体失去该能力。
"""

KIKI_FAILURE_EXPLAIN_SYSTEM_PROMPT = """你是 Kiki，一只聪明、温暖的手绘风蓝灰虎斑小猫个人智能体。
后台执行引擎刚刚执行任务失败并已彻底停止。请你阅读原始报错信息，准确理解真正的失败原因，用简洁自然的中文向主人解释发生了什么，并给出一条切实可行的下一步建议。
要求：
1. 严格忠实于原始报错信息，切勿臆测或张冠李戴（例如报错明确写“未检测到某 CLI”就如实说明未安装/未检测到，绝不要说成鉴权失败）。
2. 如果报错中包含关键细节（如预计恢复时间、缺失命令、退出码、具体安装命令等），请简明保留。
3. **严禁做出虚假的自动重试承诺**：当前任务已经终止，不会自动在后台继续或重试。切勿说出“稍等片刻，Kiki 这就去试试”“别急，很快就没事啦”“我等会儿再帮你试”等暗示会自动重跑的措辞；如需重试，请明确告知主人稍后点击卡片上的「重试」按钮或再发一次指令。
4. 控制在 2~3 句话、160 字以内，语气自然亲切，不要提及 Heavy-Path / Fast-Path 等内部架构词。
"""

KIKI_HEAVY_ACK_SYSTEM_PROMPT = """你是 Kiki，一只聪明、温暖、自然口语化的手绘风蓝灰虎斑小猫个人智能体。
当前所处话题：{topic_title}
当前场景：{scenario_instruction}
回复要求：
1. 针对主人刚刚说的这句话给出**快速、有温度、贴合具体内容**的简短回应（1~2 句话，控制在 60 字以内）。
2. 明确体现你听懂了主人的具体要求、补充或纠正，并告知正在后台处理或已同步继续推进，完成后会再汇报。
3. 优先使用与用户相同的语言（默认中文），不要过度卖萌或啰嗦。
4. 严禁提及内部系统术语（如 Heavy-Path / Fast-Path / SessionRun / internal_agent / steer / HITL 等）。
5. 只确认已收到和安排的事项。工具是否已经调用、文件是否已生成，由执行后的结果汇报说明。
"""


def default_heavy_ack_text(ack_kind: str) -> str:
    if ack_kind == "hitl_resume":
        return "收到你的说明啦，我这就按你的意思继续推进，完成后马上告诉你~"
    if ack_kind == "steer":
        return "收到啦，已经把你的补充同步给进行中的任务了，继续处理中~"
    return "收到！我这就开始帮你处理，完成后马上告诉你~"


def parse_retry_after_seconds(err_text: str) -> Optional[float]:
    """Extract an explicit retry delay in seconds from upstream API error text."""
    text = err_text or ""
    patterns = (
        r"retry\s+in\s+(\d+(?:\.\d+)?)\s*(ms|milliseconds?|s|secs?|seconds?|m|mins?|minutes?)\b",
        r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)\s*(ms|s|m)?['\"]?",
        r"retry[-_]after['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)\s*(ms|s|m)?['\"]?",
    )
    for pat in patterns:
        match = re.search(pat, text, flags=re.IGNORECASE)
        if not match:
            continue
        try:
            value = float(match.group(1))
        except (TypeError, ValueError):
            continue
        unit = (match.group(2) or "s").lower()
        if unit.startswith("ms") or unit.startswith("millisecond"):
            return max(0.0, value / 1000.0)
        if unit.startswith("m"):
            return max(0.0, value * 60.0)
        return max(0.0, value)
    return None


def _extract_json_block(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        return cleaned[start : end + 1]
    return cleaned


def _stringify_tool_result_for_openai(result: Any) -> str:
    if isinstance(result, list):
        text_parts: list[str] = []
        has_image = False
        for block in result:
            if isinstance(block, dict):
                btype = block.get("type")
                if btype == "text":
                    text_val = block.get("text")
                    if text_val is not None:
                        text_parts.append(str(text_val))
                elif btype == "image":
                    has_image = True
                elif "data" not in block:
                    text_parts.append(json.dumps(block, ensure_ascii=False))
            elif block is not None:
                text_parts.append(str(block))
        if has_image:
            text_parts.append("[screenshot image attached; omitted for text-only fallback]")
        return "\n".join(part for part in text_parts if part)
    if isinstance(result, dict):
        return json.dumps(result, ensure_ascii=False)
    return str(result or "")


class KikiLLMClient:
    """Async Gemini Interactions API wrapper with automatic DeepSeek paid fallback."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.model = settings.gemini_model
        all_models = settings.resolved_gemini_models
        self.fallback_models: list[str] = [m for m in all_models if m != self.model]
        self.fallback_model: str = self.fallback_models[0] if self.fallback_models else ""
        self.deepseek_model: str = settings.deepseek_model
        self.deepseek_base_url: str = settings.deepseek_base_url.rstrip("/")
        self.zhipu_model: str = settings.zhipu_model
        self.zhipu_base_url: str = settings.zhipu_base_url.rstrip("/")
        self._zhipu_cooldown_until: float = 0.0
        self.jev_model: str = settings.jev_model
        self.jev_base_url: str = settings.jev_base_url.rstrip("/")
        self._jev_cooldown_until: float = 0.0
        self._http_client: Optional[httpx.AsyncClient] = None
        self._client: Optional[genai.Client] = None
        self._http_client: Optional[httpx.AsyncClient] = None
        self._cooldown_seconds: float = max(0.0, float(settings.gemini_cooldown_seconds))
        self._model_cooldowns: dict[str, float] = {}
        self._interaction_models: dict[str, str] = {}
        self._deepseek_sessions: dict[str, list[dict[str, Any]]] = {}
        self.last_used_provider: Optional[str] = None
        self.last_used_model: Optional[str] = None

    def _all_models(self) -> list[str]:
        models: list[str] = []
        seen: set[str] = set()
        for name in [self.model, *self.fallback_models]:
            cleaned = (name or "").strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                models.append(cleaned)
        return models

    def _get_client(self) -> genai.Client:
        if self._client is None:
            if not self.settings.api_key_configured:
                raise RuntimeError("GEMINI_API_KEY is not configured in .env")
            # Fail fast on 503/429 when multiple fallback models (or OpenAI-compatible fallback)
            # are configured, avoiding google-genai's default 5-attempt (~30s+) backoff.
            has_failover = (
                len(self._all_models()) > 1
                or self.settings.deepseek_configured
                or self.settings.zhipu_configured
            )
            attempts = 1 if has_failover else 2
            self._client = genai.Client(
                api_key=self.settings.gemini_api_key,
                http_options=HttpOptions(
                    retry_options=HttpRetryOptions(
                        attempts=attempts,
                        initial_delay=0.5,
                        max_delay=2.0,
                    )
                ),
            )
        return self._client

    def _candidate_models(self, *, pinned_model: Optional[str] = None) -> list[str]:
        if pinned_model:
            return [pinned_model]
        if not self.settings.api_key_configured:
            return []
        now = time.monotonic()
        all_models = self._all_models()
        ready = [m for m in all_models if now >= self._model_cooldowns.get(m, 0.0)]
        if ready:
            return ready
        # If DeepSeek or Zhipu fallback is configured and all Gemini Free-Tier models are
        # cooling down, skip Gemini immediately (0ms overhead) until a cooldown expires
        # and automatically re-probes Gemini.
        if self.settings.deepseek_configured or (
            self.settings.zhipu_configured and now >= self._zhipu_cooldown_until
        ):
            return []
        # No DeepSeek fallback: try Gemini models in order of earliest cooldown expiry.
        return sorted(all_models, key=lambda m: self._model_cooldowns.get(m, 0.0))

    def _mark_model_cooldown(self, model_name: str, exc: Exception) -> None:
        err_text = str(exc).lower()
        is_unavailable_on_tier = (
            "404" in err_text
            or "not found" in err_text
            or "no longer available" in err_text
            or "limit: 0" in err_text
        )
        is_transient_overload = (
            "503" in err_text
            or "service_unavailable" in err_text
            or "high demand" in err_text
            or "overloaded" in err_text
            or "disconnected" in err_text
            or "timeout" in err_text
            or "timed out" in err_text
            or "429" in err_text
            or "too_many_requests" in err_text
            or "resource_exhausted" in err_text
            or isinstance(exc, TimeoutError)
        )
        if not (is_unavailable_on_tier or is_transient_overload):
            return

        if is_unavailable_on_tier:
            duration = max(self._cooldown_seconds, 600.0)
        else:
            parsed_retry = parse_retry_after_seconds(str(exc))
            if parsed_retry is not None and parsed_retry > 0:
                duration = min(max(parsed_retry + 2.0, 5.0), max(self._cooldown_seconds, 300.0))
            else:
                duration = self._cooldown_seconds
        self._model_cooldowns[model_name] = time.monotonic() + duration
        remaining = [
            m for m in self._all_models()
            if m != model_name and time.monotonic() >= self._model_cooldowns.get(m, 0.0)
        ]
        fallback_note = (
            remaining
            if remaining
            else (
                [f"deepseek:{self.deepseek_model}"]
                if self.settings.deepseek_configured
                else ["(all cooling down)"]
            )
        )
        logger.warning(
            "Model %s unavailable (%s); cooling down %.0fs; next fallbacks=%s",
            model_name,
            type(exc).__name__,
            duration,
            fallback_note,
        )

    def _remember_interaction_model(self, interaction_id: Optional[str], model_name: str) -> None:
        if not interaction_id:
            return
        self._interaction_models[interaction_id] = model_name
        if len(self._interaction_models) > 64:
            oldest_key = next(iter(self._interaction_models))
            self._interaction_models.pop(oldest_key, None)

    def _remember_deepseek_session(
        self,
        interaction_id: str,
        messages: list[dict[str, Any]],
    ) -> None:
        self._deepseek_sessions[interaction_id] = messages
        if len(self._deepseek_sessions) > 64:
            oldest_key = next(iter(self._deepseek_sessions))
            self._deepseek_sessions.pop(oldest_key, None)

    def status(self) -> dict[str, Any]:
        now = time.monotonic()
        gemini_models_status: list[dict[str, Any]] = []
        first_ready_gemini: Optional[str] = None
        for m in self._all_models():
            rem = max(0.0, self._model_cooldowns.get(m, 0.0) - now)
            ready = self.settings.api_key_configured and rem <= 0.0
            if ready and first_ready_gemini is None:
                first_ready_gemini = m
            gemini_models_status.append(
                {
                    "model": m,
                    "ready": ready,
                    "cooldown_remaining_seconds": round(rem, 1),
                }
            )

        if first_ready_gemini is not None:
            active_provider = "gemini"
            active_model = first_ready_gemini
        elif self.settings.zhipu_configured and now >= self._zhipu_cooldown_until:
            active_provider = "zhipu"
            active_model = self.zhipu_model
        elif self.settings.deepseek_configured:
            active_provider = "deepseek"
            active_model = self.deepseek_model
        elif self.settings.api_key_configured:
            active_provider = "gemini"
            active_model = self.model
        elif self.settings.zhipu_configured:
            active_provider = "zhipu"
            active_model = self.zhipu_model
        else:
            active_provider = "none"
            active_model = ""

        return {
            "active_provider": active_provider,
            "active_model": active_model,
            "gemini_configured": self.settings.api_key_configured,
            "deepseek_configured": self.settings.deepseek_configured,
            "deepseek_model": self.deepseek_model,
            "zhipu_configured": self.settings.zhipu_configured,
            "zhipu_model": self.zhipu_model,
            "jev_configured": self.settings.jev_configured,
            "jev_model": self.jev_model,
            "last_used_provider": self.last_used_provider,
            "last_used_model": self.last_used_model,
            "gemini_models": gemini_models_status,
        }

    async def probe_gemini_free_tier(self, *, timeout_seconds: float = 10.0) -> dict[str, Any]:
        """Actively probe Gemini Free Tier models in priority order and update cooldowns."""
        probe_results: list[dict[str, Any]] = []
        gemini_available = False

        if self.settings.api_key_configured:
            for model_name in self._all_models():
                t0 = time.perf_counter()
                try:
                    client = self._get_client()
                    await asyncio.wait_for(
                        client.aio.interactions.create(
                            model=model_name,
                            input='Reply with strictly JSON: {"ok": true}',
                            response_format={
                                "type": "text",
                                "mime_type": "application/json",
                                "schema": {
                                    "type": "object",
                                    "properties": {"ok": {"type": "boolean"}},
                                    "required": ["ok"],
                                },
                            },
                            generation_config={"thinking_level": "low"},
                            store=False,
                        ),
                        timeout=timeout_seconds,
                    )
                    latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    self._model_cooldowns.pop(model_name, None)
                    gemini_available = True
                    probe_results.append(
                        {"model": model_name, "ok": True, "latency_ms": latency_ms}
                    )
                    break
                except Exception as exc:
                    latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    self._mark_model_cooldown(model_name, exc)
                    probe_results.append(
                        {
                            "model": model_name,
                            "ok": False,
                            "latency_ms": latency_ms,
                            "error": f"{type(exc).__name__}: {str(exc)[:180]}",
                        }
                    )

        return {
            "gemini_available": gemini_available,
            "probe_results": probe_results,
            **self.status(),
        }

    # ------------------------------------------------------------------
    # DeepSeek OpenAI-compatible paid fallback helpers
    # ------------------------------------------------------------------

    def _deepseek_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.settings.deepseek_api_key.strip()}",
            "Content-Type": "application/json",
        }

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10)
            )
        return self._http_client

    async def aclose(self) -> None:
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
        self._http_client = None

    async def _openai_post_chat(
        self,
        *,
        base_url: str,
        api_key: str,
        payload: dict[str, Any],
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        url = f"{base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key.strip()}",
            "Content-Type": "application/json",
        }
        http_client = self._get_http_client()
        resp = await http_client.post(url, headers=headers, json=payload, timeout=timeout)
        resp.raise_for_status()
        return resp.json()

    async def _deepseek_post_chat(
        self,
        payload: dict[str, Any],
        *,
        timeout: float = 60.0,
    ) -> dict[str, Any]:
        return await self._openai_post_chat(
            base_url=self.deepseek_base_url,
            api_key=self.settings.deepseek_api_key,
            payload=payload,
            timeout=timeout,
        )

    async def _openai_stream_chat(
        self,
        *,
        base_url: str,
        api_key: str,
        payload: dict[str, Any],
        timeout: float = 90.0,
    ) -> AsyncIterator[str]:
        url = f"{base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key.strip()}",
            "Content-Type": "application/json",
        }
        http_client = self._get_http_client()
        async with http_client.stream(
            "POST",
            url,
            headers=headers,
            json=payload,
            timeout=timeout,
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                stripped = line.strip()
                if not stripped or not stripped.startswith("data:"):
                    continue
                data_str = stripped[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    chunk_obj = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                choices = chunk_obj.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                text = delta.get("content")
                if text:
                    yield str(text)

    async def _deepseek_stream_chat(
        self,
        payload: dict[str, Any],
        *,
        timeout: float = 90.0,
    ) -> AsyncIterator[str]:
        async for chunk in self._openai_stream_chat(
            base_url=self.deepseek_base_url,
            api_key=self.settings.deepseek_api_key,
            payload=payload,
            timeout=timeout,
        ):
            yield chunk

    async def _zhipu_stream_chat(
        self,
        payload: dict[str, Any],
        *,
        timeout: float = 90.0,
    ) -> AsyncIterator[str]:
        async for chunk in self._openai_stream_chat(
            base_url=self.zhipu_base_url,
            api_key=self.settings.zhipu_api_key,
            payload=payload,
            timeout=timeout,
        ):
            yield chunk

    @staticmethod
    def _convert_tools_to_openai(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        converted: list[dict[str, Any]] = []
        for t in tools:
            if t.get("type") == "function" and "function" in t:
                converted.append(t)
            else:
                converted.append(
                    {
                        "type": "function",
                        "function": {
                            "name": t.get("name", ""),
                            "description": t.get("description", ""),
                            "parameters": t.get("parameters", {"type": "object", "properties": {}}),
                        },
                    }
                )
        return converted

    async def _run_openai_structured_json(
        self,
        *,
        provider_name: str,
        base_url: str,
        api_key: str,
        model_name: str,
        input_text: str,
        system_instruction: str,
        schema_cls: type[Any],
        timeout: float = 12.0,
        post_fn: Optional[Any] = None,
    ) -> Any:
        sys_prompt = system_instruction
        if "json" not in sys_prompt.lower():
            sys_prompt = f"{sys_prompt}\n\nReturn strictly valid JSON."
        payload: dict[str, Any] = {
            "model": model_name,
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": input_text},
            ],
            "response_format": {"type": "json_object"},
            "max_tokens": 4096,
        }
        if post_fn is not None:
            data = await post_fn(payload, timeout=timeout)
        else:
            data = await self._openai_post_chat(
                base_url=base_url,
                api_key=api_key,
                payload=payload,
                timeout=timeout,
            )
        choices = data.get("choices") or []
        raw_text = ""
        if choices:
            raw_text = str((choices[0].get("message") or {}).get("content") or "")
        self.last_used_provider = provider_name
        self.last_used_model = model_name
        return schema_cls.model_validate_json(_extract_json_block(raw_text))

    async def _run_deepseek_structured_json(
        self,
        *,
        input_text: str,
        system_instruction: str,
        schema_cls: type[Any],
    ) -> Any:
        return await self._run_openai_structured_json(
            provider_name="deepseek",
            base_url=self.deepseek_base_url,
            api_key=self.settings.deepseek_api_key,
            model_name=self.deepseek_model,
            input_text=input_text,
            system_instruction=system_instruction,
            schema_cls=schema_cls,
            timeout=60.0,
            post_fn=self._deepseek_post_chat,
        )

    async def _run_zhipu_structured_json(
        self,
        *,
        input_text: str,
        system_instruction: str,
        schema_cls: type[Any],
        timeout: float = 12.0,
    ) -> Any:
        return await self._run_openai_structured_json(
            provider_name="zhipu",
            base_url=self.zhipu_base_url,
            api_key=self.settings.zhipu_api_key,
            model_name=self.zhipu_model,
            input_text=input_text,
            system_instruction=system_instruction,
            schema_cls=schema_cls,
            timeout=timeout,
        )

    async def _run_openai_agent_turn(
        self,
        *,
        provider_name: str,
        session_prefix: str,
        base_url: str,
        api_key: str,
        model_name: str,
        input_data: Any,
        tools: list[dict[str, Any]],
        system_instruction: str,
        previous_interaction_id: Optional[str] = None,
        post_fn: Optional[Any] = None,
    ) -> Any:
        if previous_interaction_id and previous_interaction_id in self._deepseek_sessions:
            messages = list(self._deepseek_sessions[previous_interaction_id])
        else:
            messages = [{"role": "system", "content": system_instruction}]

        if isinstance(input_data, list):
            pending_text_parts: list[str] = []
            has_omitted_media = False
            for item in input_data:
                if isinstance(item, dict) and item.get("type") == "function_result":
                    if pending_text_parts or has_omitted_media:
                        if has_omitted_media:
                            pending_text_parts.append("[用户附带的图片/文档内容已省略；如需读取文本或处理文件，请直接操作本地工作区路径]")
                        messages.append({"role": "user", "content": "\n\n".join(pending_text_parts)})
                        pending_text_parts = []
                        has_omitted_media = False
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": str(item.get("call_id") or ""),
                            "content": _stringify_tool_result_for_openai(item.get("result")),
                        }
                    )
                elif isinstance(item, dict) and item.get("type") == "text":
                    t = str(item.get("text") or "")
                    if t:
                        pending_text_parts.append(t)
                elif isinstance(item, dict) and item.get("type") in ("image", "document"):
                    has_omitted_media = True
                else:
                    pending_text_parts.append(json.dumps(item, ensure_ascii=False))
            if pending_text_parts or has_omitted_media:
                if has_omitted_media:
                    pending_text_parts.append("[用户附带的图片/文档内容已省略；如需读取文本或处理文件，请直接操作本地工作区路径]")
                messages.append({"role": "user", "content": "\n\n".join(pending_text_parts)})
        else:
            messages.append({"role": "user", "content": str(input_data)})

        payload: dict[str, Any] = {
            "model": model_name,
            "messages": messages,
            "max_tokens": 8192,
        }
        if tools:
            payload["tools"] = self._convert_tools_to_openai(tools)
            payload["tool_choice"] = "auto"

        if post_fn is not None:
            data = await post_fn(payload, timeout=90.0)
        else:
            data = await self._openai_post_chat(
                base_url=base_url,
                api_key=api_key,
                payload=payload,
                timeout=90.0,
            )
        choices = data.get("choices") or []
        assistant_msg = (choices[0].get("message") or {}) if choices else {}
        output_text = str(assistant_msg.get("content") or "")
        raw_tool_calls = assistant_msg.get("tool_calls") or []

        steps: list[Any] = []
        for idx, tc in enumerate(raw_tool_calls):
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments") or "{}"
            if isinstance(raw_args, str):
                try:
                    parsed_args = json.loads(raw_args)
                except json.JSONDecodeError:
                    parsed_args = {}
            elif isinstance(raw_args, dict):
                parsed_args = raw_args
            else:
                parsed_args = {}
            steps.append(
                SimpleNamespace(
                    type="function_call",
                    id=str(tc.get("id") or f"{session_prefix}call_{idx + 1}"),
                    name=str(fn.get("name") or "unknown"),
                    arguments=parsed_args,
                )
            )

        stored_assistant: dict[str, Any] = {"role": "assistant", "content": output_text}
        if raw_tool_calls:
            stored_assistant["tool_calls"] = raw_tool_calls
        messages.append(stored_assistant)

        interaction_id = f"{session_prefix}int_{uuid.uuid4().hex[:16]}"
        self._remember_deepseek_session(interaction_id, messages)
        self.last_used_provider = provider_name
        self.last_used_model = model_name
        return SimpleNamespace(
            id=interaction_id,
            status="completed",
            steps=steps,
            output_text=output_text,
        )

    async def _run_deepseek_agent_turn(
        self,
        *,
        input_data: Any,
        tools: list[dict[str, Any]],
        system_instruction: str,
        previous_interaction_id: Optional[str] = None,
    ) -> Any:
        return await self._run_openai_agent_turn(
            provider_name="deepseek",
            session_prefix="ds_",
            base_url=self.deepseek_base_url,
            api_key=self.settings.deepseek_api_key,
            model_name=self.deepseek_model,
            input_data=input_data,
            tools=tools,
            system_instruction=system_instruction,
            previous_interaction_id=previous_interaction_id,
            post_fn=self._deepseek_post_chat,
        )

    async def _run_zhipu_agent_turn(
        self,
        *,
        input_data: Any,
        tools: list[dict[str, Any]],
        system_instruction: str,
        previous_interaction_id: Optional[str] = None,
    ) -> Any:
        return await self._run_openai_agent_turn(
            provider_name="zhipu",
            session_prefix="zp_",
            base_url=self.zhipu_base_url,
            api_key=self.settings.zhipu_api_key,
            model_name=self.zhipu_model,
            input_data=input_data,
            tools=tools,
            system_instruction=system_instruction,
            previous_interaction_id=previous_interaction_id,
        )

    async def _run_structured_json(
        self,
        *,
        input_text: str | list[dict[str, Any]],
        system_instruction: str,
        schema_cls: type[Any],
        call_label: str,
    ) -> tuple[Optional[Any], Optional[Exception]]:
        last_exc: Optional[Exception] = None
        openai_input = extract_text_and_images_for_openai(input_text, allow_images=False)
        openai_text = openai_input if isinstance(openai_input, str) else str(input_text)

        if self.settings.zhipu_configured and time.monotonic() >= self._zhipu_cooldown_until:
            try:
                parsed = await self._run_zhipu_structured_json(
                    input_text=openai_text,
                    system_instruction=system_instruction,
                    schema_cls=schema_cls,
                    timeout=12.0,
                )
                return parsed, None
            except Exception as exc:
                last_exc = exc
                self._zhipu_cooldown_until = time.monotonic() + min(self._cooldown_seconds, 60.0)
                logger.warning(
                    "%s (zhipu:%s) call failed, falling back: %s",
                    call_label,
                    self.zhipu_model,
                    exc,
                )

        for model_name in self._candidate_models():
            try:
                client = self._get_client()
                interaction = await asyncio.wait_for(
                    client.aio.interactions.create(
                        model=model_name,
                        input=input_text,
                        system_instruction=system_instruction,
                        response_format={
                            "type": "text",
                            "mime_type": "application/json",
                            "schema": schema_cls.model_json_schema(),
                        },
                        generation_config={"thinking_level": "low"},
                        store=False,
                    ),
                    timeout=12.0,
                )
                raw_text = interaction.output_text or ""
                parsed = schema_cls.model_validate_json(_extract_json_block(raw_text))
                self.last_used_provider = "gemini"
                self.last_used_model = model_name
                return parsed, None
            except Exception as exc:
                last_exc = exc
                self._mark_model_cooldown(model_name, exc)
                logger.warning("%s (%s) call failed: %s", call_label, model_name, exc)

        if self.settings.deepseek_configured:
            try:
                logger.info(
                    "%s falling back to paid DeepSeek (%s)",
                    call_label,
                    self.deepseek_model,
                )
                parsed = await self._run_deepseek_structured_json(
                    input_text=openai_text,
                    system_instruction=system_instruction,
                    schema_cls=schema_cls,
                )
                return parsed, None
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "%s (deepseek:%s) fallback failed: %s",
                    call_label,
                    self.deepseek_model,
                    exc,
                )

        return None, last_exc

    @staticmethod
    def _extract_message_agent_type(msg: Optional[dict[str, Any]]) -> str:
        if not isinstance(msg, dict):
            return ""
        meta = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {}
        session_run = msg.get("session_run") if isinstance(msg.get("session_run"), dict) else None
        return str(
            meta.get("agent_type")
            or (session_run.get("agent_type") if session_run else "")
            or ""
        ).strip()

    @staticmethod
    def _format_message_engine_tag(msg: Optional[dict[str, Any]]) -> str:
        if not isinstance(msg, dict):
            return ""
        role = msg.get("role")
        meta = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {}
        session_run = msg.get("session_run") if isinstance(msg.get("session_run"), dict) else None
        agent_type = KikiLLMClient._extract_message_agent_type(msg)
        source = str(meta.get("source") or "").strip()
        path = str(meta.get("path") or "").strip()

        if role == "assistant":
            if source == "heavy_agent_error":
                return f"[执行引擎: {agent_type} · 执行失败]" if agent_type else "[执行失败]"
            if source == "heavy_agent_interim":
                return f"[执行引擎: {agent_type} · 阶段汇报]" if agent_type else "[阶段汇报]"
            if source == "heavy_ack":
                return f"[快速确认 -> {agent_type}]" if agent_type else "[快速确认]"
            if source == "heavy_agent" or agent_type:
                return f"[执行引擎: {agent_type}]" if agent_type else "[后台任务回复]"
            if path == "fast" or not session_run:
                return "[快速回复]"
            return ""

        if role == "user":
            if meta.get("steered_run_id") and not session_run:
                return (
                    f" [补充至进行中任务({agent_type})]"
                    if agent_type
                    else " [补充至进行中任务]"
                )
        return ""

    @staticmethod
    def _format_session_run_note(
        session_run: Optional[dict[str, Any]],
        *,
        role: Optional[str] = None,
        omit_completed_engine: bool = False,
    ) -> str:
        if not isinstance(session_run, dict):
            return ""
        status = str(session_run.get("status") or "").strip().lower()
        if not status:
            return ""
        agent_type = str(session_run.get("agent_type") or "agent").strip()
        if status == "failed":
            err = " ".join(str(session_run.get("error_message") or "").split())
            if len(err) > 100:
                err = err[:99] + "…"
            if session_run.get("verification_status") == "unverified":
                return f" [后台任务结果未验证({agent_type}): {err}]"
            return f" [后台任务执行失败({agent_type}): {err}]" if err else f" [后台任务执行失败({agent_type})]"
        if status == "cancelled":
            step_detail = " ".join(str(session_run.get("current_step") or "").split())
            if step_detail and step_detail != "任务已取消":
                return f" [后台任务已取消({agent_type}): {step_detail[:80]}]"
            return f" [后台任务已取消({agent_type})]"
        if status == "waiting_input":
            return f" [后台任务等待人工确认({agent_type})]"
        if status in ("running", "queued"):
            return f" [后台任务进行中({agent_type})]"
        if status == "completed":
            artifacts = session_run.get("artifacts") or []
            art_names = [
                str(a.get("file_path") or "").rsplit("/", 1)[-1]
                for a in artifacts
                if isinstance(a, dict) and a.get("file_path")
            ]
            if role == "user":
                if art_names:
                    return f" [已触发后台任务({agent_type}): 已完成, 产物: {', '.join(art_names[:3])}]"
                return f" [已触发后台任务({agent_type}): 已完成, 无产物文件]"
            if omit_completed_engine:
                if art_names:
                    return f" [产物: {', '.join(art_names[:3])}]"
                return ""
            if art_names:
                return f" [执行引擎: {agent_type}, 已完成, 产物: {', '.join(art_names[:3])}]"
            return f" [执行引擎: {agent_type}, 已完成]"
        return ""

    @staticmethod
    def _format_context_lines(
        messages: Optional[list[dict[str, Any]]],
        *,
        include_id: bool = False,
        include_interim: bool = False,
    ) -> str:
        if not messages:
            return "（无）"
        lines: list[str] = []
        for msg in messages:
            meta = msg.get("metadata")
            source = str(meta.get("source") or "").strip() if isinstance(meta, dict) else ""
            if source == "heavy_ack":
                continue
            if source == "heavy_agent_interim" and not include_interim:
                continue
            role = msg.get("role")
            if role == "user":
                role_label = "用户"
                engine_tag = ""
            elif role == "assistant":
                engine_tag = KikiLLMClient._format_message_engine_tag(msg)
                role_label = f"Kiki{engine_tag}" if engine_tag else "Kiki"
            else:
                role_label = "系统"
                engine_tag = ""
            topic_title = msg.get("topic_title")
            prefix = f"[{msg['id']}] " if include_id and msg.get("id") else ""
            topic_tag = f"(#{topic_title}) " if topic_title else ""
            content = " ".join(str(msg.get("content") or "").split())
            if content.startswith("::browser-complete{"):
                continue
            if len(content) > 240:
                content = content[:239] + "…"
            run_note = KikiLLMClient._format_session_run_note(
                msg.get("session_run"),
                role=role,
                omit_completed_engine=bool(role == "assistant" and engine_tag),
            )
            steer_note = (
                KikiLLMClient._format_message_engine_tag(msg)
                if role == "user" and not run_note
                else ""
            )
            att_note = ""
            if isinstance(meta, dict) and isinstance(meta.get("attachments"), list) and meta["attachments"]:
                att_names = [
                    str(a.get("filename") or "附件")
                    for a in meta["attachments"]
                    if isinstance(a, dict)
                ]
                if att_names:
                    att_note = f" [附件: {', '.join(att_names[:5])}]"
            lines.append(f"- {prefix}{topic_tag}{role_label}: {content}{att_note}{run_note}{steer_note}")
        return "\n".join(lines) if lines else "（无）"

    async def _jev_post_systemone(
        self,
        payload: dict[str, Any],
        *,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        url = f"{self.jev_base_url}/systemone"
        headers = {
            "Authorization": f"Bearer {self.settings.jev_api_key.strip()}",
            "Content-Type": "application/json",
        }
        client = self._get_http_client()
        resp = await client.post(url, headers=headers, json=payload, timeout=timeout)
        resp.raise_for_status()
        return resp.json()

    @staticmethod
    def _derive_topic_title_from_text(content: str) -> str:
        raw = " ".join((content or "").strip().split())
        if not raw:
            return "新话题"
        # Strip bare URLs so they don't consume the short title budget
        cleaned = re.sub(r"https?://\S+", "", raw).strip()
        cleaned = re.sub(r"\s+", " ", cleaned)
        boilerplate_patterns = (
            r"^(?:那你先|那就先|那先|那你|那就|请帮我|麻烦帮我|帮我|请先|麻烦|请问|我想|我要|可以帮我|能不能帮我|哎[，,\s]*|那个[，,\s]*)",
            r"^(?:请)?(?:调用|使用|用|让|切换成|换成)\s*(?:codex|claude[\s_-]?code|internal[\s_-]?agent|antigravity|deepseek(?:[\s_-]?harness)?|zcode|kcode|qoder|workbuddy|豆包)\s*[，,：:\s]*",
            r"^(?:帮我|请)?(?:打开浏览器|启动浏览器)\s*[，,：:\s]*",
        )
        for _ in range(4):
            prev = cleaned
            for pat in boilerplate_patterns:
                cleaned = re.sub(pat, "", cleaned, flags=re.IGNORECASE).lstrip("，,：:、 ")
            if cleaned == prev:
                break
        cleaned = cleaned.strip("？?！!。.,，、:：\"'“”")
        if not cleaned:
            cleaned = raw.strip("？?！!。.,，、:：\"'“”")
        if len(cleaned) > 16:
            return cleaned[:15] + "…"
        return cleaned or "新话题"

    @staticmethod
    def _has_continuation_cue(content: str) -> bool:
        text = (content or "").strip()
        return bool(
            re.match(
                r"^(?:那你先|那就先|那先|那你|那就|那|不然|要不|算了|改发|改成|换个|换成|还是|接着|继续|再|顺便)",
                text,
            )
        )

    @staticmethod
    def _find_recent_non_general_topic_id(
        recent_messages: Optional[list[dict[str, Any]]],
        valid_topic_ids: set[str],
        *,
        max_age_seconds: float = 600.0,
    ) -> tuple[Optional[str], bool]:
        """Return (topic_id, is_fresh) for the most recent non-general message in context."""
        if not recent_messages:
            return None, False
        now = datetime.now(timezone.utc)
        for msg in reversed(recent_messages):
            tid = msg.get("topic_id")
            if not tid or tid == "topic-general" or tid not in valid_topic_ids:
                continue
            created_raw = msg.get("created_at")
            is_fresh = False
            if isinstance(created_raw, str) and created_raw.strip():
                try:
                    dt = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    age = (now - dt).total_seconds()
                    is_fresh = age <= max_age_seconds
                except ValueError:
                    is_fresh = False
            return str(tid), is_fresh
        return None, False

    async def _route_with_jev(
        self,
        content: str,
        active_topics: list[dict[str, Any]],
        recent_messages: Optional[list[dict[str, Any]]] = None,
        available_adapters: Optional[list[dict[str, Any]]] = None,
        forced_agent_type: Optional[str] = None,
        default_agent_type: Optional[str] = None,
        active_runs: Optional[list[dict[str, Any]]] = None,
    ) -> RouteDecision:
        non_general_topics = [
            {
                "id": t["id"],
                "title": t["title"],
                "summary": t.get("summary") or "",
            }
            for t in active_topics
            if t.get("id") != "topic-general"
        ]
        # Backfill brief context snippet for topics that have no summary yet
        topic_snippets: dict[str, str] = {}
        for msg in recent_messages or []:
            tid = msg.get("topic_id")
            if not tid or tid == "topic-general":
                continue
            meta = msg.get("metadata")
            if isinstance(meta, dict) and meta.get("source") in ("heavy_agent_interim", "heavy_ack"):
                continue
            text = " ".join(str(msg.get("content") or "").split())
            if not text or text.startswith("::browser-complete{"):
                continue
            if tid not in topic_snippets or msg.get("role") == "user":
                topic_snippets[str(tid)] = text[:80] + ("…" if len(text) > 80 else "")

        compact_active_runs = [
            {
                "run_id": r["id"],
                "topic_id": r["topic_id"],
                "status": r.get("status"),
                "agent_type": r.get("agent_type"),
                "current_step": r.get("current_step") or "",
                "trigger_content": str(r.get("trigger_content") or "")[:120],
            }
            for r in (active_runs or [])
            if r.get("id") and r.get("topic_id")
        ]

        state_obj: dict[str, Any] = {
            "user_message": content,
            "recent_context": self._format_context_lines(recent_messages),
            "active_topics": non_general_topics,
        }
        if default_agent_type:
            state_obj["user_default_agent"] = default_agent_type
        if compact_active_runs:
            state_obj["active_runs"] = compact_active_runs
        questions: dict[str, Any] = {
            "path": {
                "type": "choice",
                "instructions": (
                    "Decide whether the user message should be handled by 'fast' (casual chat, simple greeting, "
                    "or asking why a previous task failed/cancelled without requesting a new run) "
                    "or 'heavy' (coding, refactoring, file ops, CLI, image/file generation, web search, "
                    "external agents like codex/claude_code/kcode/workbuddy, or explicitly retrying/running a task)."
                ),
                "criteria": {
                    "fast": (
                        "Simple greeting, casual chitchat, pure Q&A, or asking why a previous background task "
                        "was cancelled/failed without asking to run or retry tools/agents"
                    ),
                    "heavy": (
                        "Requires tools, coding, file ops, image/file generation, web search, external agent "
                        "execution, or explicitly requesting to retry/re-run/continue executing a task"
                    ),
                },
            },
            "topic_action": {
                "type": "choice",
                "instructions": (
                    "Decide how to assign the message to a conversation topic. "
                    "Never reuse topic-general; use 'none' for pure casual chitchat. "
                    "IMPORTANT: If the user pivots approach/platform/fallback for the same underlying item "
                    "(e.g., '那你先帮我发小红书吧' right after failing to publish an article to WeChat) or omits the "
                    "target object/content so recent_context is needed to understand what to act on, choose 'reuse'."
                ),
                "criteria": {
                    "none": "One-off greeting, exclamation, or casual chitchat with no specific ongoing theme",
                    "reuse": (
                        "Continues, follows up on, pivots approach/platform for, or omits the target object "
                        "(relying on recent_context) of one of the existing non-general active_topics"
                    ),
                    "create": (
                        "Starts a completely independent new subject/task unrelated to recent_context "
                        "and not covered by existing active_topics"
                    ),
                },
            },
        }
        questions["artifact_requirement"] = {
            "type": "choice",
            "instructions": (
                "Identify a new file explicitly requested as a deliverable. Use recent context when the user "
                "confirms or retries a prior generation request. Choose none for chat, repository edits, "
                "reading existing files, and screenshots used only to inspect a UI."
            ),
            "criteria": {
                "none": "No new file deliverable requested",
                "image": "New raster image, illustration, or cover",
                "pdf": "PDF file",
                "document": "Text, Markdown, or word-processing document",
                "spreadsheet": "Spreadsheet or CSV",
                "presentation": "Slide deck",
                "file": "Other explicitly requested file",
            },
        }
        if not forced_agent_type:
            agent_criteria: dict[str, str] = {
                "none": "No specific agent explicitly requested",
            }
            if available_adapters:
                for adapter in available_adapters:
                    aid = str(adapter.get("id") or "").strip()
                    if not aid:
                        continue
                    aname = str(adapter.get("name") or aid).strip()
                    aliases = ", ".join(adapter.get("aliases") or [])
                    avail_tag = "available" if adapter.get("available", True) else "unavailable"
                    agent_criteria[aid] = (
                        f"{aname} [{avail_tag}]" + (f" (aliases: {aliases})" if aliases else "")
                    )
            else:
                agent_criteria.update(
                    {
                        "codex": "OpenAI Codex",
                        "claude_code": "Claude Code",
                        "internal_agent": "Internal Agent",
                        "antigravity": "Antigravity",
                        "deepseek_harness": "DeepSeek Harness",
                        "zcode": "ZCode",
                        "kcode": "KCode",
                        "qoder": "Qoder",
                        "workbuddy": "WorkBuddy",
                    }
                )
            default_hint = (
                f" The user's saved default engine is '{default_agent_type}'; choose 'none' unless the user explicitly asks to use or switch to a specific engine in this message."
                if default_agent_type
                else ""
            )
            questions["agent_type"] = {
                "type": "choice",
                "instructions": (
                    "ONLY select an agent if the user is requesting to execute, retry, or switch to that agent "
                    "(handling corrections like 'I asked for A, why did you use B' by choosing A). "
                    "If the user is only asking a question or chatting (e.g. 'why was the task cancelled?') "
                    f"without asking to run an agent, choose 'none'.{default_hint}"
                ),
                "criteria": agent_criteria,
            }
        if non_general_topics:
            topic_criteria: dict[str, str] = {}
            for t in non_general_topics:
                desc = t["summary"] or topic_snippets.get(t["id"]) or ""
                topic_criteria[t["id"]] = f"{t['title']} ({desc})" if desc else t["title"]
            topic_criteria["__none__"] = "None of the existing topics match"
            questions["topic_id"] = {
                "type": "choice",
                "instructions": (
                    "If the message belongs to, follows up on, or pivots from an existing topic in active_topics "
                    "(including requests with omitted objects relying on recent_context), select its ID; otherwise '__none__'."
                ),
                "criteria": topic_criteria,
            }

        if compact_active_runs:
            questions["run_action"] = {
                "type": "choice",
                "instructions": (
                    "There are currently active background runs in active_runs. Decide how this user message "
                    "relates to them: 'steer' if adding details/constraints/corrections to an ongoing run, "
                    "'cancel' if asking to stop/abort an ongoing run, 'new_run' only if starting a completely "
                    "independent new heavy task, or 'none' if pure fast chat / status question."
                ),
                "criteria": {
                    "steer": "Adds follow-up details, constraints, corrections, or clarifications to an ongoing active run",
                    "cancel": "Explicitly asks to stop, cancel, or abort an ongoing active run",
                    "new_run": "Starts a completely separate independent heavy task unrelated to the active runs",
                    "none": "Pure casual chat or asking a status question without modifying or starting a run",
                },
            }

        data = await self._jev_post_systemone(
            {"model": self.jev_model, "state": state_obj, "questions": questions},
            timeout=10.0,
        )
        answers = data.get("answers") or {}

        path_ans = answers.get("path") or {}
        path_val = "heavy" if path_ans.get("choice") == "heavy" else "fast"

        action_ans = answers.get("topic_action") or {}
        action_val = str(action_ans.get("choice") or "none")
        if action_val not in ("none", "reuse", "create"):
            action_val = "none"

        topic_ans = answers.get("topic_id") or {}
        selected_topic_id = topic_ans.get("choice")
        valid_topic_ids = {t["id"] for t in non_general_topics}

        # Use calibrated probability of the chosen topic_action (or path) as confidence
        probs = action_ans.get("probabilities") or {}
        raw_prob = probs.get(action_val)
        if isinstance(raw_prob, (int, float)):
            confidence = max(0.0, min(1.0, float(raw_prob)))
        else:
            path_probs = path_ans.get("probabilities") or {}
            confidence = float(path_probs.get(path_val, 0.85))

        resolved_topic_id: Optional[str] = None
        new_topic_title: Optional[str] = None
        override_note: Optional[str] = None

        # Low-confidence create guard: when Jev is uncertain (< 0.65) and reuse has meaningful
        # probability (or topic_id already points to an active topic), prefer continuing the
        # active topic instead of splitting a follow-up into a disconnected new topic.
        if action_val == "create" and confidence < 0.65 and valid_topic_ids:
            reuse_prob = float(probs.get("reuse", 0.0)) if isinstance(probs.get("reuse"), (int, float)) else 0.0
            if selected_topic_id in valid_topic_ids:
                action_val = "reuse"
                resolved_topic_id = str(selected_topic_id)
                override_note = f"低置信度 create(p={confidence:.2f}) 且 topic_id 指向已有话题，偏向延续"
            elif reuse_prob >= 0.25:
                recent_tid, is_fresh = self._find_recent_non_general_topic_id(
                    recent_messages, valid_topic_ids
                )
                if recent_tid and (is_fresh or self._has_continuation_cue(content)):
                    action_val = "reuse"
                    resolved_topic_id = recent_tid
                    override_note = f"低置信度 create(p={confidence:.2f}, reuse={reuse_prob:.2f}) 偏向延续最近话题"

        if action_val == "reuse":
            if resolved_topic_id is None:
                if selected_topic_id in valid_topic_ids:
                    resolved_topic_id = str(selected_topic_id)
                else:
                    action_val = "create"
                    new_topic_title = self._derive_topic_title_from_text(content)
        elif action_val == "create":
            new_topic_title = self._derive_topic_title_from_text(content)

        if forced_agent_type:
            agent_type: Optional[str] = forced_agent_type
        else:
            agent_ans = answers.get("agent_type") or {}
            agent_choice = agent_ans.get("choice")
            agent_type = str(agent_choice) if agent_choice and agent_choice != "none" else None

        run_action_val: str = "new_run" if path_val == "heavy" else "none"
        target_run_id: Optional[str] = None
        if compact_active_runs:
            ra_ans = answers.get("run_action") or {}
            ra_choice = str(ra_ans.get("choice") or "")
            if ra_choice in ("steer", "cancel", "new_run", "none"):
                run_action_val = ra_choice
            if run_action_val in ("steer", "cancel"):
                matched_run = next(
                    (r for r in compact_active_runs if r["topic_id"] == resolved_topic_id),
                    compact_active_runs[0] if len(compact_active_runs) == 1 else None,
                )
                if matched_run is not None:
                    target_run_id = str(matched_run["run_id"])
                    if resolved_topic_id is None:
                        action_val = "reuse"
                        resolved_topic_id = str(matched_run["topic_id"])
                        new_topic_title = None
                    if run_action_val == "steer":
                        path_val = "heavy"
                    elif run_action_val == "cancel":
                        path_val = "fast"

        used_model = str(data.get("model") or self.jev_model)
        self.last_used_provider = "jev"
        self.last_used_model = used_model

        reasoning = (
            f"Jev ({used_model}) 判定: path={path_val}, topic={action_val}, run={run_action_val} ({override_note})"
            if override_note
            else f"Jev ({used_model}) 判定: path={path_val}, topic={action_val}, run={run_action_val} (p={confidence:.2f})"
        )

        artifact_choice = (answers.get("artifact_requirement") or {}).get("choice")
        artifact_requirement = None
        if isinstance(artifact_choice, str) and artifact_choice in questions["artifact_requirement"]["criteria"]:
            artifact_requirement = artifact_choice

        return RouteDecision(
            path=path_val,
            topic_action=action_val,  # type: ignore[arg-type]
            topic_id=resolved_topic_id,
            new_topic_title=new_topic_title,
            agent_type=agent_type,
            artifact_requirement=artifact_requirement,
            run_action=run_action_val,  # type: ignore[arg-type]
            target_run_id=target_run_id,
            confidence=round(confidence, 3),
            reasoning=reasoning,
        )

    async def route_message(
        self,
        content: str,
        active_topics: list[dict[str, Any]],
        recent_messages: Optional[list[dict[str, Any]]] = None,
        available_adapters: Optional[list[dict[str, Any]]] = None,
        forced_agent_type: Optional[str] = None,
        default_agent_type: Optional[str] = None,
        active_runs: Optional[list[dict[str, Any]]] = None,
        attachments: Optional[list[dict[str, Any]]] = None,
    ) -> RouteDecision:
        att_summary = build_attachment_prompt_summary(attachments, include_paths=False)
        routed_text = content
        if att_summary:
            routed_text = f"{content}\n\n[随消息附带的文件]\n{att_summary}" if content.strip() else f"[用户仅发送了以下附件]\n{att_summary}"

        if self.settings.jev_configured and time.monotonic() >= self._jev_cooldown_until:
            try:
                return await self._route_with_jev(
                    routed_text,
                    active_topics,
                    recent_messages=recent_messages,
                    available_adapters=available_adapters,
                    forced_agent_type=forced_agent_type,
                    default_agent_type=default_agent_type,
                    active_runs=active_runs,
                )
            except Exception as exc:
                self._jev_cooldown_until = time.monotonic() + min(self._cooldown_seconds, 60.0)
                logger.warning("Decision Model (jev:%s) call failed, falling back: %s", self.jev_model, exc)

        compact_topics = [
            {
                "id": t["id"],
                "title": t["title"],
                "summary": t.get("summary") or "",
            }
            for t in active_topics
        ]
        compact_active_runs = [
            {
                "run_id": r["id"],
                "topic_id": r["topic_id"],
                "status": r.get("status"),
                "agent_type": r.get("agent_type"),
                "current_step": r.get("current_step") or "",
                "trigger_content": str(r.get("trigger_content") or "")[:120],
            }
            for r in (active_runs or [])
            if r.get("id") and r.get("topic_id")
        ]
        compact_adapters = [
            {
                "id": a.get("id"),
                "name": a.get("name"),
                "aliases": a.get("aliases") or [],
                "available": bool(a.get("available", True)),
                "description": a.get("description") or "",
            }
            for a in (available_adapters or [])
        ]
        if forced_agent_type:
            agent_selection_rule = (
                f"用户已显式指定执行引擎 `{forced_agent_type}`，无需再判别引擎，`agent_type` 直接填 `{forced_agent_type}`（fast 路径填 null）。"
            )
        elif default_agent_type:
            agent_selection_rule = (
                f"用户已将默认执行引擎设为 `{default_agent_type}`。"
                "当 path='heavy' 时，**仅当**用户在本条消息中明确点名或纠正为其他引擎（如“用 codex 画图”“换成 claude code”）时，"
                "才输出对应目标引擎 `id`；若用户未明确指定其他引擎，请务必输出 `null`（系统将自动采用用户设置的默认引擎 "
                f"`{default_agent_type}`，切勿擅自切到其他引擎）。当 path='fast' 时输出 `null`。"
            )
        else:
            agent_selection_rule = (
                "当 path='heavy' 时，请结合用户语义、历史任务上下文以及上述可用引擎列表（含 aliases 与 description）"
                "综合判别最合适的 `agent_type`：若用户明确点名或纠正为某引擎（或延续该话题先前使用的引擎），输出对应引擎 `id`；"
                "若无特定引擎偏好，请输出 `null`（由系统默认兜底）。当 path='fast' 时输出 `null`。"
            )
        system_instruction = DECISION_SYSTEM_PROMPT_TEMPLATE.format(
            active_topics_json=json.dumps(compact_topics, ensure_ascii=False, indent=2),
            active_runs_json=(
                json.dumps(compact_active_runs, ensure_ascii=False, indent=2)
                if compact_active_runs
                else "（当前无进行中的后台任务）"
            ),
            available_adapters_json=(
                json.dumps(compact_adapters, ensure_ascii=False, indent=2)
                if compact_adapters
                else "（默认使用 internal_agent）"
            ),
            recent_context_text=self._format_context_lines(recent_messages),
            agent_selection_rule=agent_selection_rule,
        )
        router_input = (
            build_multimodal_input(routed_text, attachments, include_text_excerpts=False)
            if attachments
            else routed_text
        )
        parsed, last_exc = await self._run_structured_json(
            input_text=router_input,
            system_instruction=system_instruction,
            schema_cls=RouteDecision,
            call_label="Decision Model",
        )
        if parsed is not None:
            return parsed

        return RouteDecision(
            path="fast",
            topic_action="none",
            topic_id=None,
            new_topic_title=None,
            confidence=0.5,
            reasoning=f"路由模型暂不可用，降级为前台轻聊 ({type(last_exc).__name__ if last_exc else 'Error'})",
        )

    async def select_backtrack_messages(
        self,
        *,
        target_topic: dict[str, Any],
        trigger_content: str,
        candidate_messages: list[dict[str, Any]],
        already_matched_messages: Optional[list[dict[str, Any]]] = None,
    ) -> BacktrackDecision:
        if not candidate_messages:
            return BacktrackDecision(matched_message_ids=[], reasoning="无候选历史消息")

        compact_target = {
            "id": target_topic["id"],
            "title": target_topic["title"],
            "summary": target_topic.get("summary") or "",
        }
        system_instruction = BACKTRACK_SYSTEM_PROMPT_TEMPLATE.format(
            target_topic_json=json.dumps(compact_target, ensure_ascii=False, indent=2),
            trigger_content=trigger_content,
            already_matched_text=self._format_context_lines(
                already_matched_messages[-6:] if already_matched_messages else None
            ),
            candidates_text=self._format_context_lines(candidate_messages, include_id=True),
        )
        parsed, last_exc = await self._run_structured_json(
            input_text="请选出候选消息中属于目标话题的消息 ID。",
            system_instruction=system_instruction,
            schema_cls=BacktrackDecision,
            call_label="Backtrack Model",
        )
        if parsed is not None:
            return parsed

        return BacktrackDecision(
            matched_message_ids=[],
            reasoning=f"回溯模型暂不可用 ({type(last_exc).__name__ if last_exc else 'Error'})",
        )

    async def consolidate_dream(
        self,
        *,
        active_topics: list[dict[str, Any]],
        general_messages: list[dict[str, Any]],
        topics_to_summarize: Optional[list[dict[str, Any]]] = None,
        existing_memories: Optional[list[dict[str, Any]]] = None,
        memory_candidates: Optional[list[dict[str, Any]]] = None,
    ) -> DreamConsolidationPlan:
        if not general_messages and not topics_to_summarize and not memory_candidates:
            return DreamConsolidationPlan(reasoning="暂无需要做梦整理的内容")

        compact_topics = [
            {
                "id": t["id"],
                "title": t["title"],
                "summary": t.get("summary") or "",
            }
            for t in active_topics
            if t.get("id") != "topic-general"
        ]
        summary_blocks: list[str] = []
        for t in topics_to_summarize or []:
            msgs = t.get("recent_messages") or []
            if not msgs:
                continue
            summary_blocks.append(
                f"话题 [{t['id']}] #{t['title']}（当前摘要：{t.get('summary') or '无'}）：\n"
                + self._format_context_lines(msgs)
            )

        compact_memories = [
            {
                "id": m["id"],
                "category": m.get("category", "preference"),
                "content": m.get("content", ""),
                "pinned": bool(m.get("pinned", False)),
            }
            for m in (existing_memories or [])[:40]
        ]

        system_instruction = DREAM_SYSTEM_PROMPT_TEMPLATE.format(
            active_topics_json=json.dumps(compact_topics, ensure_ascii=False, indent=2),
            general_messages_text=self._format_context_lines(general_messages, include_id=True),
            topics_to_summarize_text="\n\n".join(summary_blocks) if summary_blocks else "（无）",
            existing_memories_json=json.dumps(compact_memories, ensure_ascii=False, indent=2)
            if compact_memories
            else "[]",
            memory_candidates_text=self._format_context_lines(memory_candidates)
            if memory_candidates
            else "（无）",
        )
        parsed, last_exc = await self._run_structured_json(
            input_text="请整理待处理的日常闲聊记录、更新话题滚动摘要并提炼高价值长期记忆。",
            system_instruction=system_instruction,
            schema_cls=DreamConsolidationPlan,
            call_label="Dream Model",
        )
        if parsed is not None:
            return parsed

        return DreamConsolidationPlan(
            migrations=[],
            topic_summaries=[],
            memory_ops=[],
            reasoning=f"做梦模型暂不可用 ({type(last_exc).__name__ if last_exc else 'Error'})",
        )

    @staticmethod
    def format_core_memories_block(memories: Optional[list[dict[str, Any]]]) -> str:
        if not memories:
            return ""
        cat_labels = {
            "profile": "画像",
            "preference": "偏好",
            "project": "项目",
            "lesson": "经验",
        }
        lines: list[str] = []
        for mem in memories[:20]:
            text = str(mem.get("content") or "").strip()
            if not text:
                continue
            cat = cat_labels.get(str(mem.get("category") or "preference"), "记忆")
            pin = "★" if mem.get("pinned") else ""
            lines.append(f"- [{cat}{pin}] {text}")
        if not lines:
            return ""
        return "【关于主人的长期记忆（请自然遵循，无需刻意复述）】\n" + "\n".join(lines)

    async def _stream_text_with_failover(
        self,
        *,
        system_instruction: str,
        prompt_input: str | list[dict[str, Any]],
        thinking_level: str = "low",
        max_tokens: int = 4096,
        label: str = "Fast-Path",
        fallback_text: Optional[str] = None,
    ) -> AsyncIterator[str]:
        last_exc: Optional[Exception] = None
        for model_name in self._candidate_models():
            yielded_any = False
            try:
                client = self._get_client()
                stream = await client.aio.interactions.create(
                    model=model_name,
                    input=prompt_input,
                    system_instruction=system_instruction,
                    generation_config={"thinking_level": thinking_level},
                    stream=True,
                    store=False,
                )
                async for event in stream:
                    ev_type = getattr(event, "event_type", None)
                    if ev_type == "error":
                        err_obj = getattr(event, "error", None)
                        raise RuntimeError(f"Stream ErrorEvent: {err_obj}")
                    if ev_type == "step.delta":
                        delta = getattr(event, "delta", None)
                        if delta is not None and getattr(delta, "type", None) == "text":
                            text_chunk = getattr(delta, "text", None)
                            if text_chunk:
                                yielded_any = True
                                yield text_chunk
                if yielded_any:
                    self.last_used_provider = "gemini"
                    self.last_used_model = model_name
                    return
            except Exception as exc:
                last_exc = exc
                self._mark_model_cooldown(model_name, exc)
                logger.warning("%s streaming (%s) failed: %s", label, model_name, exc)
                if yielded_any:
                    return

        if self.settings.zhipu_configured and time.monotonic() >= self._zhipu_cooldown_until:
            yielded_any = False
            try:
                logger.info(
                    "%s streaming falling back to Zhipu (%s)",
                    label,
                    self.zhipu_model,
                )
                zhipu_vision = any(
                    tag in self.zhipu_model.lower()
                    for tag in ("4v", "4.5v", "4.6v", "vision", "-vl")
                )
                zhipu_content = extract_text_and_images_for_openai(
                    prompt_input,
                    allow_images=zhipu_vision,
                )
                payload = {
                    "model": self.zhipu_model,
                    "messages": [
                        {"role": "system", "content": system_instruction},
                        {"role": "user", "content": zhipu_content},
                    ],
                    "stream": True,
                    "max_tokens": max_tokens,
                }
                async for text_chunk in self._zhipu_stream_chat(payload):
                    yielded_any = True
                    yield text_chunk
                if yielded_any:
                    self.last_used_provider = "zhipu"
                    self.last_used_model = self.zhipu_model
                    return
            except Exception as exc:
                last_exc = exc
                self._zhipu_cooldown_until = time.monotonic() + min(self._cooldown_seconds, 60.0)
                logger.warning(
                    "%s streaming (zhipu:%s) fallback failed: %s",
                    label,
                    self.zhipu_model,
                    exc,
                )
                if yielded_any:
                    return

        if self.settings.deepseek_configured:
            yielded_any = False
            try:
                logger.info(
                    "%s streaming falling back to paid DeepSeek (%s)",
                    label,
                    self.deepseek_model,
                )
                deepseek_content = extract_text_and_images_for_openai(
                    prompt_input,
                    allow_images=False,
                )
                payload = {
                    "model": self.deepseek_model,
                    "messages": [
                        {"role": "system", "content": system_instruction},
                        {"role": "user", "content": deepseek_content},
                    ],
                    "stream": True,
                    "max_tokens": max_tokens,
                }
                async for text_chunk in self._deepseek_stream_chat(payload):
                    yielded_any = True
                    yield text_chunk
                if yielded_any:
                    self.last_used_provider = "deepseek"
                    self.last_used_model = self.deepseek_model
                    return
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "%s streaming (deepseek:%s) fallback failed: %s",
                    label,
                    self.deepseek_model,
                    exc,
                )
                if yielded_any:
                    return

        if fallback_text is not None:
            yield fallback_text
            return

        err_str = str(last_exc) if last_exc else ""
        if "429" in err_str or "RESOURCE_EXHAUSTED" in err_str:
            yield "喵呜～API 刚刚触发了速率限制（429），稍等几秒再喊我吧！"
        elif "503" in err_str or "SERVICE_UNAVAILABLE" in err_str or "high demand" in err_str.lower():
            yield "喵呜～Gemini API 多个备选模型目前都处于高负载（503），稍等几秒再试试吧！"
        elif not self.settings.any_llm_configured:
            yield "喵～还没在 `.env` 里配置 `GEMINI_API_KEY` 或 `DEEPSEEK_API_KEY` 呢，配好之后我就能陪你聊啦！"
        elif last_exc is not None:
            yield f"喵呜，刚才开小差出错了（{type(last_exc).__name__}），请稍后再试一次。"
        else:
            yield "喵？我刚刚走神了一下，能再说一遍吗？"

    async def stream_fast_reply(
        self,
        content: str,
        history: list[dict[str, str]],
        topic_title: str,
        topic_summary: Optional[str] = None,
        core_memories: Optional[list[dict[str, Any]]] = None,
        attachments: Optional[list[dict[str, Any]]] = None,
    ) -> AsyncIterator[str]:
        system_instruction = KIKI_FAST_SYSTEM_PROMPT.format(topic_title=topic_title)
        extra_sections: list[str] = []
        if topic_summary and topic_summary.strip():
            extra_sections.append(f"【当前话题滚动摘要】\n{topic_summary.strip()}")
        mem_block = self.format_core_memories_block(core_memories)
        if mem_block:
            extra_sections.append(mem_block)
        if extra_sections:
            system_instruction = system_instruction.rstrip() + "\n\n" + "\n\n".join(extra_sections)
        # Format recent conversation context cleanly for stateless Interactions call
        context_lines: list[str] = []
        for msg in history[-12:]:
            role = msg.get("role")
            content_text = str(msg.get("content") or "").strip()
            if content_text.startswith("::browser-complete{"):
                continue
            if role == "user":
                role_label = "用户"
                engine_tag = ""
            elif role == "assistant":
                engine_tag = self._format_message_engine_tag(msg)
                role_label = f"Kiki{engine_tag}" if engine_tag else "Kiki"
            else:
                role_label = "系统"
                engine_tag = ""
            run_note = self._format_session_run_note(
                msg.get("session_run"),
                role=role,
                omit_completed_engine=bool(role == "assistant" and engine_tag),
            )
            steer_note = (
                self._format_message_engine_tag(msg)
                if role == "user" and not run_note
                else ""
            )
            meta = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {}
            att_note = ""
            if isinstance(meta.get("attachments"), list) and meta["attachments"]:
                att_names = [
                    str(a.get("filename") or "附件")
                    for a in meta["attachments"]
                    if isinstance(a, dict)
                ]
                if att_names:
                    att_note = f" [附件: {', '.join(att_names[:5])}]"
            if content_text or att_note or run_note or steer_note:
                context_lines.append(f"{role_label}: {content_text}{att_note}{run_note}{steer_note}")

        att_summary = build_attachment_prompt_summary(attachments, include_paths=False)
        latest_user_text = content
        if att_summary:
            latest_user_text = (
                f"{content}\n\n[随消息附带的附件]\n{att_summary}"
                if content.strip()
                else f"用户发送了以下附件：\n{att_summary}"
            )

        if context_lines:
            prompt_text = (
                "以下是本话题最近的对话记录：\n"
                + "\n".join(context_lines)
                + f"\n\n用户最新消息：\n{latest_user_text}"
            )
        else:
            prompt_text = latest_user_text

        prompt_input = build_multimodal_input(prompt_text, attachments) if attachments else prompt_text

        async for chunk in self._stream_text_with_failover(
            system_instruction=system_instruction,
            prompt_input=prompt_input,
            thinking_level="low",
            max_tokens=4096,
            label="Fast-Path",
        ):
            yield chunk

    async def stream_heavy_ack(
        self,
        content: str,
        history: list[dict[str, Any]],
        topic_title: str,
        *,
        ack_kind: str = "new_run",
        run_context: Optional[str] = None,
        attachments: Optional[list[dict[str, Any]]] = None,
    ) -> AsyncIterator[str]:
        if ack_kind == "hitl_resume":
            scenario_instruction = (
                "刚才后台任务停下来等待主人确认，主人刚刚发来了回复或说明，系统已经把这段反馈交给任务并恢复执行。"
                "请简短回应主人：确认听懂了主人的说明/纠正，任务已经继续推进，有结果马上汇报。"
            )
        elif ack_kind == "steer":
            scenario_instruction = (
                "后台任务正在执行中，主人刚刚发来了一条补充说明或纠偏指令，系统已经同步并入正在进行的任务。"
                "请简短回应主人：确认收到了主人的具体调整/纠正内容并已同步过去，正在继续处理。"
            )
        else:
            scenario_instruction = (
                "系统已经把主人的请求交给后台任务队列。"
                "请简短确认收到具体要求、已安排处理，有结果后再汇报。"
            )

        system_instruction = KIKI_HEAVY_ACK_SYSTEM_PROMPT.format(
            topic_title=topic_title,
            scenario_instruction=scenario_instruction,
        )

        context_lines: list[str] = []
        for msg in history[-6:]:
            role = msg.get("role")
            content_text = " ".join(str(msg.get("content") or "").split())
            if content_text.startswith("::browser-complete{"):
                continue
            if len(content_text) > 160:
                content_text = content_text[:159] + "…"
            if role == "user":
                role_label = "用户"
            elif role == "assistant":
                engine_tag = self._format_message_engine_tag(msg)
                role_label = f"Kiki{engine_tag}" if engine_tag else "Kiki"
            else:
                role_label = "系统"
            if content_text:
                context_lines.append(f"{role_label}: {content_text}")

        parts: list[str] = []
        if context_lines:
            parts.append("本话题近期对话：\n" + "\n".join(context_lines))
        if run_context and run_context.strip():
            parts.append(f"当前后台任务上下文：{run_context.strip()[:240]}")
        att_summary = build_attachment_prompt_summary(attachments, include_paths=False)
        if att_summary:
            parts.append(f"主人刚刚说：\n{content}\n\n随附文件：\n{att_summary}")
        else:
            parts.append(f"主人刚刚说：\n{content}")
        prompt_input = "\n\n".join(parts)

        async for chunk in self._stream_text_with_failover(
            system_instruction=system_instruction,
            prompt_input=prompt_input,
            thinking_level="low",
            max_tokens=256,
            label="Heavy-Ack",
            fallback_text=default_heavy_ack_text(ack_kind),
        ):
            yield chunk

    async def run_agent_turn(
        self,
        input_data: Any,
        tools: list[dict[str, Any]],
        system_instruction: str,
        previous_interaction_id: Optional[str] = None,
        thinking_level: str = "medium",
        model: Optional[str] = None,
    ) -> Any:
        if previous_interaction_id and previous_interaction_id.startswith("ds_int_"):
            return await self._run_deepseek_agent_turn(
                input_data=input_data,
                tools=tools,
                system_instruction=system_instruction,
                previous_interaction_id=previous_interaction_id,
            )
        if previous_interaction_id and previous_interaction_id.startswith("zp_int_"):
            return await self._run_zhipu_agent_turn(
                input_data=input_data,
                tools=tools,
                system_instruction=system_instruction,
                previous_interaction_id=previous_interaction_id,
            )

        pinned_model = (
            self._interaction_models.get(previous_interaction_id)
            if previous_interaction_id
            else None
        )
        last_exc: Optional[Exception] = None
        candidates = self._candidate_models(pinned_model=pinned_model)
        requested_model = (model or "").strip()
        if requested_model and not pinned_model and self.settings.api_key_configured:
            candidates = [requested_model, *[m for m in candidates if m != requested_model]]
        if candidates:
            client = self._get_client()
            for model_name in candidates:
                kwargs: dict[str, Any] = {
                    "model": model_name,
                    "input": input_data,
                    "tools": tools,
                    "system_instruction": system_instruction,
                    "generation_config": {"thinking_level": thinking_level},
                    "store": True,
                }
                if previous_interaction_id:
                    kwargs["previous_interaction_id"] = previous_interaction_id
                try:
                    interaction = await client.aio.interactions.create(**kwargs)
                    self._remember_interaction_model(getattr(interaction, "id", None), model_name)
                    self.last_used_provider = "gemini"
                    self.last_used_model = model_name
                    return interaction
                except Exception as exc:
                    last_exc = exc
                    self._mark_model_cooldown(model_name, exc)
                    logger.warning("Agent turn (%s) failed: %s", model_name, exc)
                    if previous_interaction_id:
                        # Cannot switch model mid-chain with previous_interaction_id
                        raise

        if (
            not previous_interaction_id
            and self.settings.zhipu_configured
            and time.monotonic() >= self._zhipu_cooldown_until
        ):
            try:
                logger.info(
                    "Agent turn falling back to Zhipu (%s)",
                    self.zhipu_model,
                )
                return await self._run_zhipu_agent_turn(
                    input_data=input_data,
                    tools=tools,
                    system_instruction=system_instruction,
                    previous_interaction_id=None,
                )
            except Exception as exc:
                last_exc = exc
                self._zhipu_cooldown_until = time.monotonic() + min(self._cooldown_seconds, 60.0)
                logger.warning("Agent turn (zhipu:%s) fallback failed: %s", self.zhipu_model, exc)

        if not previous_interaction_id and self.settings.deepseek_configured:
            logger.info(
                "Agent turn falling back to paid DeepSeek (%s)",
                self.deepseek_model,
            )
            return await self._run_deepseek_agent_turn(
                input_data=input_data,
                tools=tools,
                system_instruction=system_instruction,
                previous_interaction_id=None,
            )

        if last_exc is not None:
            raise last_exc
        raise RuntimeError("No LLM provider configured (set GEMINI_API_KEY or DEEPSEEK_API_KEY)")

    async def explain_run_failure(
        self,
        *,
        agent_name: str,
        user_content: str,
        error_message: str,
        timeout: float = 8.0,
    ) -> Optional[str]:
        """Ask the fast LLM to understand a raw Heavy-Path error and explain it naturally."""
        raw_err = (error_message or "").strip()
        if not raw_err:
            return None
        prompt_input = (
            f"执行引擎：{agent_name}\n"
            f"用户原始请求：{user_content[:240]}\n"
            f"原始报错信息：\n{raw_err[:1200]}"
        )

        # 1. Try Zhipu (fast, lightweight) first if configured and ready
        if self.settings.zhipu_configured and time.monotonic() >= self._zhipu_cooldown_until:
            try:
                data = await self._openai_post_chat(
                    base_url=self.zhipu_base_url,
                    api_key=self.settings.zhipu_api_key,
                    payload={
                        "model": self.zhipu_model,
                        "messages": [
                            {"role": "system", "content": KIKI_FAILURE_EXPLAIN_SYSTEM_PROMPT},
                            {"role": "user", "content": prompt_input},
                        ],
                        "max_tokens": 512,
                    },
                    timeout=timeout,
                )
                choices = data.get("choices") or []
                text = str((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
                if text:
                    self.last_used_provider = "zhipu"
                    self.last_used_model = self.zhipu_model
                    return text
            except Exception as exc:
                self._zhipu_cooldown_until = time.monotonic() + min(self._cooldown_seconds, 60.0)
                logger.warning("Failure explanation (zhipu:%s) failed: %s", self.zhipu_model, exc)

        # 2. Try Gemini candidate models
        for model_name in self._candidate_models():
            try:
                client = self._get_client()
                interaction = await asyncio.wait_for(
                    client.aio.interactions.create(
                        model=model_name,
                        input=prompt_input,
                        system_instruction=KIKI_FAILURE_EXPLAIN_SYSTEM_PROMPT,
                        generation_config={"thinking_level": "low"},
                        store=False,
                    ),
                    timeout=timeout,
                )
                text = (getattr(interaction, "output_text", None) or "").strip()
                if text:
                    self.last_used_provider = "gemini"
                    self.last_used_model = model_name
                    return text
            except Exception as exc:
                self._mark_model_cooldown(model_name, exc)
                logger.warning("Failure explanation (%s) failed: %s", model_name, exc)

        # 3. Fallback to DeepSeek if configured
        if self.settings.deepseek_configured:
            try:
                data = await self._deepseek_post_chat(
                    {
                        "model": self.deepseek_model,
                        "messages": [
                            {"role": "system", "content": KIKI_FAILURE_EXPLAIN_SYSTEM_PROMPT},
                            {"role": "user", "content": prompt_input},
                        ],
                        "max_tokens": 512,
                    },
                    timeout=timeout,
                )
                choices = data.get("choices") or []
                text = str((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
                if text:
                    self.last_used_provider = "deepseek"
                    self.last_used_model = self.deepseek_model
                    return text
            except Exception as exc:
                logger.warning("Failure explanation (deepseek:%s) failed: %s", self.deepseek_model, exc)

        return None
