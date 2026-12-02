"""Attachment classification, prompt formatting, and multimodal helpers for Kiki."""

from __future__ import annotations

import base64
import mimetypes
import re
from pathlib import Path
from typing import Any, Optional

MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MB
MAX_INLINE_MEDIA_BYTES = 12 * 1024 * 1024  # 12 MB per image/pdf sent inline to LLM
MAX_INLINE_TEXT_CHARS = 24_000

_GEMINI_IMAGE_MIMES = {
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/heic",
    "image/heif",
    "image/gif",
    "image/bmp",
    "image/tiff",
}

_GEMINI_DOCUMENT_MIMES = {
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.ms-powerpoint",
    "application/vnd.oasis.opendocument.presentation",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.template",
    "application/vnd.oasis.opendocument.text",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-excel",
    "application/vnd.oasis.opendocument.spreadsheet",
}

_TEXT_EXTENSIONS = {
    ".txt",
    ".md",
    ".markdown",
    ".json",
    ".jsonl",
    ".yaml",
    ".yml",
    ".toml",
    ".csv",
    ".tsv",
    ".xml",
    ".svg",
    ".html",
    ".htm",
    ".css",
    ".scss",
    ".less",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".mjs",
    ".cjs",
    ".py",
    ".rb",
    ".go",
    ".rs",
    ".java",
    ".c",
    ".cpp",
    ".h",
    ".hpp",
    ".sh",
    ".bash",
    ".zsh",
    ".sql",
    ".log",
    ".ini",
    ".cfg",
    ".conf",
    ".env.example",
}

_CODE_EXTENSIONS = {
    ".py",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".mjs",
    ".cjs",
    ".go",
    ".rs",
    ".java",
    ".c",
    ".cpp",
    ".h",
    ".hpp",
    ".sh",
    ".bash",
    ".zsh",
    ".sql",
    ".html",
    ".css",
    ".scss",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".xml",
}

_IMAGE_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".bmp",
    ".tif",
    ".tiff",
    ".heic",
    ".heif",
    ".svg",
    ".ico",
}


def format_file_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def _detect_magic_mime(data: bytes) -> Optional[str]:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"BM"):
        return "image/bmp"
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    return None


def _ext_for_mime(mime_type: str) -> str:
    mapping = {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/webp": ".webp",
        "image/gif": ".gif",
        "image/bmp": ".bmp",
        "image/svg+xml": ".svg",
        "application/pdf": ".pdf",
        "text/plain": ".txt",
        "text/markdown": ".md",
        "text/csv": ".csv",
        "application/json": ".json",
    }
    if mime_type in mapping:
        return mapping[mime_type]
    guessed = mimetypes.guess_extension(mime_type)
    return guessed or ".bin"


def sanitize_filename(raw_name: Optional[str], *, mime_type: str = "", data: bytes = b"") -> str:
    base = Path((raw_name or "").replace("\\", "/")).name.strip()
    # Strip control characters and path separators while preserving Unicode names
    cleaned = re.sub(r"[\x00-\x1f\x7f/<>:\"|?*]+", "_", base).strip(" .")
    if not cleaned:
        magic = _detect_magic_mime(data)
        ext = _ext_for_mime(magic or mime_type)
        prefix = "image" if (magic or mime_type).startswith("image/") else "attachment"
        return f"{prefix}{ext}"
    if "." not in cleaned:
        magic = _detect_magic_mime(data)
        ext = _ext_for_mime(magic or mime_type)
        if ext and ext != ".bin":
            cleaned = f"{cleaned}{ext}"
    if len(cleaned) > 160:
        stem = Path(cleaned).stem[:120]
        suffix = Path(cleaned).suffix[:30]
        cleaned = f"{stem}{suffix}"
    return cleaned


def classify_upload(filename: str, raw_mime: str, data: bytes) -> tuple[str, str, bool]:
    """Return (normalized_mime_type, file_type, is_image)."""
    header_mime = (raw_mime or "").split(";", 1)[0].strip().lower()
    magic_mime = _detect_magic_mime(data)
    guessed_mime, _ = mimetypes.guess_type(filename)
    guessed_mime = (guessed_mime or "").lower()

    if magic_mime:
        mime = magic_mime
    elif header_mime and header_mime != "application/octet-stream":
        mime = header_mime
    elif guessed_mime:
        mime = guessed_mime
    else:
        mime = "application/octet-stream"

    ext = Path(filename).suffix.lower()
    if mime == "image/jpg":
        mime = "image/jpeg"

    is_image = mime.startswith("image/") or ext in _IMAGE_EXTENSIONS
    if is_image:
        return mime, "image", True
    if mime == "application/pdf" or ext == ".pdf":
        return "application/pdf", "pdf", False
    if ext in {".csv", ".tsv", ".xls", ".xlsx", ".xlsm", ".ods"} or "spreadsheet" in mime:
        return mime, "spreadsheet", False
    if ext in {".ppt", ".pptx", ".odp"} or "presentation" in mime:
        return mime, "presentation", False
    if ext in {".doc", ".docx", ".odt", ".rtf"} or "wordprocessing" in mime:
        return mime, "document", False
    if ext in _CODE_EXTENSIONS:
        return mime if mime != "application/octet-stream" else "text/plain", "code", False
    if mime.startswith("text/") or ext in _TEXT_EXTENSIONS:
        return mime if mime != "application/octet-stream" else "text/plain", "text", False
    return mime, "file", False


def attachment_url(upload_id: str) -> str:
    return f"/api/uploads/{upload_id}"


def to_attachment_metadata(
    row: dict[str, Any],
    *,
    include_path: bool = False,
) -> dict[str, Any]:
    mime_type = str(row.get("mime_type") or "application/octet-stream")
    file_type = str(row.get("file_type") or "file")
    is_image = file_type == "image" or mime_type.startswith("image/")
    payload: dict[str, Any] = {
        "id": str(row["id"]),
        "filename": str(row["filename"]),
        "mime_type": mime_type,
        "file_type": file_type,
        "size_bytes": int(row.get("size_bytes") or 0),
        "is_image": is_image,
        "url": attachment_url(str(row["id"])),
        "topic_id": row.get("topic_id"),
        "created_at": row.get("created_at"),
    }
    if include_path and row.get("storage_path"):
        payload["path"] = str(row["storage_path"])
    return payload


def build_attachment_prompt_summary(
    attachments: Optional[list[dict[str, Any]]],
    *,
    include_paths: bool = False,
) -> str:
    if not attachments:
        return ""
    lines: list[str] = []
    for att in attachments:
        name = str(att.get("filename") or "attachment")
        mime = str(att.get("mime_type") or "application/octet-stream")
        size = format_file_size(int(att.get("size_bytes") or 0))
        path = str(att.get("path") or att.get("storage_path") or "").strip()
        if include_paths and path:
            lines.append(f"- `{name}` ({mime}, {size}) -> 本地路径: {path}")
        else:
            lines.append(f"- `{name}` ({mime}, {size})")
    return "\n".join(lines)


def _read_text_excerpt(path: Path, filename: str) -> Optional[str]:
    ext = Path(filename).suffix.lower()
    if ext not in _TEXT_EXTENSIONS:
        return None
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if not raw or b"\x00" in raw[:4096]:
        return None
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    if len(text) > MAX_INLINE_TEXT_CHARS:
        text = text[:MAX_INLINE_TEXT_CHARS] + "\n... (内容过长已截断，完整文件见本地工作区路径)"
    return text


def build_multimodal_input(
    text: str,
    attachments: Optional[list[dict[str, Any]]],
    *,
    include_text_excerpts: bool = True,
) -> str | list[dict[str, Any]]:
    """Build Gemini Interactions input (plain string or multimodal Content list)."""
    if not attachments:
        return text

    media_blocks: list[dict[str, Any]] = []
    text_excerpts: list[str] = []

    for att in attachments:
        raw_path = str(att.get("path") or att.get("storage_path") or "").strip()
        if not raw_path:
            continue
        file_path = Path(raw_path)
        if not file_path.is_file():
            continue
        filename = str(att.get("filename") or file_path.name)
        mime = str(att.get("mime_type") or "application/octet-stream").split(";", 1)[0].strip().lower()
        try:
            size_bytes = file_path.stat().st_size
        except OSError:
            continue

        if mime in _GEMINI_IMAGE_MIMES and size_bytes <= MAX_INLINE_MEDIA_BYTES:
            try:
                b64 = base64.b64encode(file_path.read_bytes()).decode("ascii")
                media_blocks.append({"type": "image", "data": b64, "mime_type": mime})
            except OSError:
                pass
            continue

        if mime in _GEMINI_DOCUMENT_MIMES and size_bytes <= MAX_INLINE_MEDIA_BYTES:
            try:
                b64 = base64.b64encode(file_path.read_bytes()).decode("ascii")
                media_blocks.append({"type": "document", "data": b64, "mime_type": mime})
            except OSError:
                pass
            continue

        if include_text_excerpts and (mime.startswith("text/") or Path(filename).suffix.lower() in _TEXT_EXTENSIONS):
            excerpt = _read_text_excerpt(file_path, filename)
            if excerpt:
                text_excerpts.append(f"【附件 `{filename}` 内容】\n```\n{excerpt}\n```")

    enriched_text = text
    if text_excerpts:
        enriched_text = f"{text}\n\n" + "\n\n".join(text_excerpts) if text else "\n\n".join(text_excerpts)

    if not media_blocks:
        return enriched_text

    return [{"type": "text", "text": enriched_text}, *media_blocks]


def extract_text_and_images_for_openai(
    input_data: Any,
    *,
    allow_images: bool = False,
) -> str | list[dict[str, Any]]:
    """Convert Gemini Interactions multimodal input into OpenAI chat message content."""
    if isinstance(input_data, str):
        return input_data
    if not isinstance(input_data, list):
        return str(input_data or "")

    text_parts: list[str] = []
    image_parts: list[dict[str, Any]] = []
    omitted_images = 0
    omitted_docs = 0

    for item in input_data:
        if not isinstance(item, dict):
            if item is not None:
                text_parts.append(str(item))
            continue
        itype = item.get("type")
        if itype == "text":
            t = str(item.get("text") or "")
            if t:
                text_parts.append(t)
        elif itype == "image":
            b64 = item.get("data")
            mime = item.get("mime_type") or "image/png"
            if allow_images and isinstance(b64, str) and b64:
                image_parts.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{b64}"},
                    }
                )
            else:
                omitted_images += 1
        elif itype == "document":
            omitted_docs += 1
        else:
            text_parts.append(str(item))

    if omitted_images:
        text_parts.append(f"[附带了 {omitted_images} 张图片；当前纯文本备选模型无法直接识图]")
    if omitted_docs:
        text_parts.append(f"[附带了 {omitted_docs} 份文档；当前备选模型无法直接解析二进制文档]")

    combined_text = "\n\n".join(p for p in text_parts if p)
    if allow_images and image_parts:
        parts: list[dict[str, Any]] = []
        if combined_text:
            parts.append({"type": "text", "text": combined_text})
        parts.extend(image_parts)
        return parts
    return combined_text
