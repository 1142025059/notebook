"""面经 / 笔记图片 → 纯文本（AI 一键导入的图片识别能力）。

「AI 导入拆题」（importer）只接收文本：用户上传截图时，先由本模块调用
视觉模型把图片逐张转录为纯文本，再和粘贴的文本合并后交给 importer 拆题。
能力 key 是 importer_vision，在「AI 配置」页单独配置接口地址 / API Key /
模型（需选支持视觉输入的模型），提示词维护在 app/prompts/importer_vision.md。
"""

import base64
from pathlib import Path

from .llm import AIError, chat_vision

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "importer_vision.md"

IMAGE_EXTS = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
MAX_IMAGE_BYTES = 10 * 1024 * 1024   # 单张图片上限（base64 后主流视觉接口普遍限 10~20MB）
MAX_IMAGES = 5                       # 单次导入最多识别的图片数


def load_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8")


def transcribe_image(raw: bytes, ext: str, cfg: tuple[str, str, str] | None = None) -> str:
    """把一张图片转录为纯文本。ext 带点（如 .png）；格式不支持或识别为空抛 AIError。"""
    mime = IMAGE_EXTS.get(ext.lower())
    if mime is None:
        raise AIError(f"不支持的图片格式：{ext or '无扩展名'}（仅支持 png / jpg / jpeg / webp）")
    data_url = "data:%s;base64,%s" % (mime, base64.b64encode(raw).decode("ascii"))
    text = chat_vision(load_prompt(), "请把这张图片里的全部文字完整转录为纯文本。", [data_url], cfg=cfg)
    if not text.strip():
        raise AIError("模型没有从图片中识别出文字")
    return text.strip()