"""扫描件编号视觉补读（scan_unread 行专用）。

2026-12-18 用户拍板「加视觉」：证书扫描件的编号行 OCR 漏识时（先进数通
p109/110 实证），渲染证书页原图走视觉大模型补读编号。只补编号，不改判定；
读不出 → 保持 scan_unread 转人工，不猜。

复用既有链路：evidence.renderer.render_long_image（页图+竖拼缓存）→
auto_review.get_vision_gateway（VISION_MODEL 三件套 + 涉密闸门）→
gateway.chat(images=)。输出契约：JSON {"cert_number": ...}，解析走
gateway.extract_json（仓库纪律：模型输出 JSON 的唯一入口）。
"""
from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

READ_PROMPT = (
    "你是认证证书编号识别器。图中是认证证书的扫描页。"
    "只输出一个 JSON 对象：{\"cert_number\": \"<编号字符串或null>\"}。\n"
    "规则：\n"
    "1. 只认「证书编号/注册号/证书号/No.」标签旁的编号，原样保留大小写与连字符、去空格；\n"
    "2. 没有编号标签或看不清 → cert_number 输出 null；\n"
    "3. 不要输出任何其他文字。"
)

_NUM_SHAPE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z\-/\.]{4,49}$")


def _parse_number(text: str) -> str | None:
    """从模型输出解析编号；空/None/形态不对 → None（不猜）。"""
    if not text:
        return None
    try:
        from app.llm.gateway import extract_json

        obj = extract_json(text)
    except Exception:  # noqa: BLE001 —— 解析失败按未识别处理
        obj = None
    value = None
    if isinstance(obj, dict):
        value = obj.get("cert_number")
    if value is None:
        # 兜底：直接找形似编号的 token（模型偶尔不守 JSON 契约）
        m = re.search(r"[0-9A-Za-z][0-9A-Za-z\-/\.]{4,49}", text)
        value = m.group(0) if m else None
    if not value or str(value).strip().lower() in ("null", "none", "无", "n/a"):
        return None
    value = re.sub(r"\s+", "", str(value))
    if not _NUM_SHAPE.match(value) or not any(c.isdigit() for c in value):
        return None
    return value


def read_number_from_doc(stored_path: str, sha256: str, pages: list[int],
                         data_class: str = "synthetic") -> str | None:
    """渲染证书页原图 → 视觉大模型补读编号。失败/没配置 → None（不猜）。"""
    if not pages:
        return None
    try:
        from app.engine.auto_review import get_vision_gateway
        from app.evidence.renderer import render_long_image

        segments = render_long_image(sha256, stored_path, pages,
                                     max_pages_per_segment=2, min_pages=1)
        if not segments:
            return None
        gateway = get_vision_gateway(timeout=60)
    except Exception as exc:  # noqa: BLE001 —— 未配 VISION_MODEL/渲染失败=不可用
        logger.info("视觉补读不可用：%s", exc)
        return None

    for seg in segments[:2]:  # 每行最多 2 段（4 页），控成本
        try:
            result = gateway.chat(READ_PROMPT, "识别图中证书的编号。",
                                  images=[seg["data_url"]], data_class=data_class)
            text = (getattr(result, "content", None)
                    or getattr(result, "text", None) or str(result))
        except Exception as exc:  # noqa: BLE001 —— 单段失败继续下一段
            logger.warning("视觉补读调用失败：%s", exc)
            continue
        number = _parse_number(text)
        if number:
            return number
    return None
