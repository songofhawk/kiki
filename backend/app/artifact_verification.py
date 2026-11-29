"""Determine explicit file requirements and inspect corresponding deliverables."""

import re
from pathlib import Path

from PIL import Image

from .schemas import ArtifactRequirement

ARTIFACT_LABELS: dict[ArtifactRequirement, str] = {
    "image": "图片",
    "pdf": "PDF",
    "document": "文档",
    "spreadsheet": "电子表格",
    "presentation": "演示文稿",
    "file": "文件",
}

_ARTIFACT_EXTENSIONS = {
    "image": {".png", ".jpeg", ".jpg", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".avif"},
    "pdf": {".pdf"},
    "document": {".doc", ".docx", ".md", ".odt", ".rtf", ".txt"},
    "spreadsheet": {".csv", ".tsv", ".xls", ".xlsx", ".xlsm", ".ods"},
    "presentation": {".ppt", ".pptx", ".odp"},
}

_OUTPUT_VERB = r"(?:生成|重做|重制|绘制|画一张|制作|导出|交付|保存为|另存为|generate|create|export|render)"
_OUTPUT_TYPES: tuple[tuple[ArtifactRequirement, str], ...] = (
    ("pdf", r"\bpdf\b|\.pdf"),
    ("spreadsheet", r"电子表格|\b(?:xlsx?|csv|tsv|spreadsheet)\b"),
    ("presentation", r"演示文稿|幻灯片|\b(?:pptx?|slide deck)\b"),
    ("image", r"图片|封面图?|插画|海报|\b(?:image|png|jpe?g|webp)\b"),
    ("document", r"文档|\b(?:docx?|markdown)\b"),
)


def infer_artifact_requirement(text: str) -> ArtifactRequirement | None:
    """Cover explicit requests on paths that bypass or lack an intent decision."""
    for kind, words in _OUTPUT_TYPES:
        if re.search(rf"{_OUTPUT_VERB}[^。！？!?；;\n]{{0,36}}?(?:{words})", text, re.IGNORECASE):
            return kind
    if re.search(r"(?:来|帮我|直接|先|继续|重新|完成这个)\s*生图|^生图", text):
        return "image"
    if re.search(rf"{_OUTPUT_VERB}[^。！？!?；;\n]{{0,20}}?(?:文件|\bfile\b)", text, re.IGNORECASE):
        return "file"
    return None


def is_deliverable(path: Path, requirement: ArtifactRequirement) -> bool:
    extensions = _ARTIFACT_EXTENSIONS.get(requirement)
    if extensions is not None and path.suffix.lower() not in extensions:
        return False
    try:
        if not path.is_file() or not path.stat().st_size:
            return False
        if requirement == "image":
            with Image.open(path) as image:
                image.load()
        elif requirement == "pdf":
            with path.open("rb") as stream:
                if not stream.read(5) == b"%PDF-":
                    return False
    except (OSError, ValueError, Image.DecompressionBombError):
        return False
    return True
