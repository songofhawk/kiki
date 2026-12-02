"""Tests for attachment uploads, pasted images, multimodal Fast-Path, and Heavy-Path delivery."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, Optional

import httpx
import pytest
from PIL import Image

from app.attachments import (
    build_multimodal_input,
    classify_upload,
    extract_text_and_images_for_openai,
    sanitize_filename,
)
from app.config import Settings
from app.db import Database
from app.main import create_app
from app.schemas import RouteDecision
from app.sse import EventBus


def _png_bytes(color: tuple[int, int, int] = (40, 120, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (24, 24), color=color).save(buf, format="PNG")
    return buf.getvalue()


class MultimodalFakeLLM:
    def __init__(self) -> None:
        self.route_calls: list[dict[str, Any]] = []
        self.fast_calls: list[dict[str, Any]] = []
        self.agent_inputs: list[Any] = []
        self.next_decision: Optional[RouteDecision] = None

    async def route_message(
        self,
        content: str,
        active_topics: list[dict[str, Any]],
        recent_messages: Optional[list[dict[str, Any]]] = None,
        attachments: Optional[list[dict[str, Any]]] = None,
    ) -> RouteDecision:
        self.route_calls.append(
            {
                "content": content,
                "attachments": list(attachments or []),
            }
        )
        if self.next_decision is not None:
            decision = self.next_decision
            self.next_decision = None
            return decision
        return RouteDecision(
            path="fast",
            topic_action="create",
            topic_id=None,
            new_topic_title="图片分析",
            confidence=0.95,
            reasoning="查看用户附带的图片",
        )

    async def stream_fast_reply(
        self,
        content: str,
        history: list[dict[str, Any]],
        topic_title: str,
        attachments: Optional[list[dict[str, Any]]] = None,
    ) -> AsyncIterator[str]:
        self.fast_calls.append(
            {
                "content": content,
                "topic_title": topic_title,
                "attachments": list(attachments or []),
            }
        )
        yield "收到你发的附件啦！"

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
        yield "收到文件和任务要求，正在后台处理中~"

    async def run_agent_turn(
        self,
        input_data: Any,
        tools: list[dict[str, Any]],
        system_instruction: str,
        previous_interaction_id: Optional[str] = None,
        thinking_level: str = "medium",
    ) -> Any:
        self.agent_inputs.append(input_data)
        return SimpleNamespace(
            id="int_att_1",
            status="completed",
            steps=[],
            output_text="已处理附带文件。",
        )


def _build_app(tmp_path: Path):
    db_path = tmp_path / "kiki_att_test.db"
    ws_root = tmp_path / "workspace"
    artifacts_dir = tmp_path / "artifacts"
    settings = Settings(
        gemini_api_key="test-key",
        gemini_model="gemini-3.5-flash-lite",
        workspace_root=ws_root,
        database_path=db_path,
        artifacts_dir=artifacts_dir,
    )
    db = Database(db_path)
    db.init_db()
    bus = EventBus()
    llm = MultimodalFakeLLM()
    app = create_app(settings=settings, db=db, llm=llm, event_bus=bus)
    return app, db, bus, llm, ws_root


def test_attachment_helpers_and_multimodal_conversion(tmp_path: Path) -> None:
    png = _png_bytes()
    assert sanitize_filename("../evil/../../截图 1.png", data=png) == "截图 1.png"
    assert sanitize_filename("", mime_type="image/png", data=png) == "image.png"

    mime, ftype, is_img = classify_upload("paste.bin", "application/octet-stream", png)
    assert mime == "image/png"
    assert ftype == "image"
    assert is_img is True

    img_path = tmp_path / "shot.png"
    img_path.write_bytes(png)
    txt_path = tmp_path / "notes.md"
    txt_path.write_text("# 标题\n这是一份测试说明", encoding="utf-8")

    mm = build_multimodal_input(
        "请看图和文档",
        [
            {"filename": "shot.png", "mime_type": "image/png", "path": str(img_path)},
            {"filename": "notes.md", "mime_type": "text/markdown", "path": str(txt_path)},
        ],
    )
    assert isinstance(mm, list)
    assert mm[0]["type"] == "text"
    assert "这是一份测试说明" in mm[0]["text"]
    assert mm[1]["type"] == "image"
    assert mm[1]["mime_type"] == "image/png"

    text_only = extract_text_and_images_for_openai(mm, allow_images=False)
    assert isinstance(text_only, str)
    assert "请看图和文档" in text_only
    assert "附带了 1 张图片" in text_only

    with_images = extract_text_and_images_for_openai(mm, allow_images=True)
    assert isinstance(with_images, list)
    assert with_images[1]["type"] == "image_url"
    assert with_images[1]["image_url"]["url"].startswith("data:image/png;base64,")


@pytest.mark.asyncio
async def test_upload_and_image_only_fast_chat_moves_into_topic_files(tmp_path: Path) -> None:
    app, db, _bus, llm, ws_root = _build_app(tmp_path)
    png = _png_bytes()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Empty upload rejected
        empty_res = await client.post("/api/uploads?filename=empty.png", content=b"")
        assert empty_res.status_code == 400

        # Empty content without attachments rejected
        bad_chat = await client.post("/api/chat", json={"content": "   "})
        assert bad_chat.status_code == 422

        # Upload pasted PNG image
        up_res = await client.post(
            "/api/uploads?filename=pasted-shot.png",
            content=png,
            headers={"Content-Type": "image/png"},
        )
        assert up_res.status_code == 201
        att = up_res.json()
        assert att["id"].startswith("att-")
        assert att["filename"] == "pasted-shot.png"
        assert att["is_image"] is True
        assert att["size_bytes"] == len(png)
        assert att["url"] == f"/api/uploads/{att['id']}"

        # Download/inline retrieval works
        get_res = await client.get(att["url"])
        assert get_res.status_code == 200
        assert get_res.content == png

        # Send image-only chat message (empty content + attachment_ids)
        chat_res = await client.post(
            "/api/chat",
            json={"content": "", "attachment_ids": [att["id"]]},
        )
        assert chat_res.status_code == 200
        payload = chat_res.json()
        topic_id = payload["topic"]["id"]
        user_msg = payload["user_message"]
        assert user_msg["content"] == ""
        assert len(user_msg["metadata"]["attachments"]) == 1
        assert user_msg["metadata"]["attachments"][0]["id"] == att["id"]

        # Verify file was moved into topic's files/ directory and URL still serves it
        expected_path = (ws_root / "topics" / topic_id / "files" / att["id"] / "pasted-shot.png").resolve()
        assert expected_path.is_file()
        assert expected_path.read_bytes() == png
        get_after_move = await client.get(f"{att['url']}?download=true")
        assert get_after_move.status_code == 200
        assert get_after_move.content == png
        assert "attachment;" in get_after_move.headers.get("content-disposition", "")

        await asyncio.sleep(0.05)
        assert len(llm.route_calls) == 1
        assert len(llm.route_calls[0]["attachments"]) == 1
        assert len(llm.fast_calls) == 1
        assert llm.fast_calls[0]["attachments"][0]["path"] == str(expected_path)


@pytest.mark.asyncio
async def test_heavy_path_receives_multimodal_and_workspace_attachment_path(tmp_path: Path) -> None:
    app, _db, _bus, llm, _ws_root = _build_app(tmp_path)
    png = _png_bytes((200, 60, 40))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        up_img = await client.post(
            "/api/uploads?filename=chart.png",
            content=png,
            headers={"Content-Type": "image/png"},
        )
        assert up_img.status_code == 201
        att_img = up_img.json()

        up_txt = await client.post(
            "/api/uploads?filename=data.csv",
            content=b"name,score\nalice,99\n",
            headers={"Content-Type": "text/csv"},
        )
        assert up_txt.status_code == 201
        att_txt = up_txt.json()

        llm.next_decision = RouteDecision(
            path="heavy",
            topic_action="create",
            topic_id=None,
            new_topic_title="分析图表与数据",
            agent_type="internal_agent",
            confidence=0.95,
            reasoning="处理用户上传的图片与 CSV 数据",
        )
        chat_res = await client.post(
            "/api/chat",
            json={
                "content": "请结合截图和 CSV 帮我做个汇总",
                "attachment_ids": [att_img["id"], att_txt["id"]],
            },
        )
        assert chat_res.status_code == 200
        run_id = chat_res.json()["session_run"]["id"]

        for _ in range(40):
            r = await client.get(f"/api/runs/{run_id}")
            if r.json()["status"] in ("completed", "failed"):
                break
            await asyncio.sleep(0.05)

        assert len(llm.agent_inputs) == 1
        first_input = llm.agent_inputs[0]
        assert isinstance(first_input, list)
        text_block = first_input[0]["text"]
        assert "chart.png" in text_block
        assert "data.csv" in text_block
        assert "alice,99" in text_block
        assert first_input[1]["type"] == "image"
