"""Check the complete request, never just the material excerpt.

UTF-8 byte count is a conservative text token upper bound. Image reservations
are operational allowances, not a claim about a vendor's tokenizer. A verified
context size must be configured before a V2 performance gate can be accepted.
"""
from __future__ import annotations

import json
import os

from app.llm.base import LLMError
from app.services.execution_version import execution_config_value


class ReviewContextExceeded(LLMError):
    pass


def _image_reserve() -> int:
    """单张页图的上下文预留（tokens）。2026-11-30 默认 16384→4096：
    65536 上下文下 8 图 VL 请求才装得下（8×4096≈32k + 输出 8k + 提示）。"""
    return max(1024, int(os.environ.get("BID_EVAL_VISION_IMAGE_CONTEXT_RESERVE", "4096")))


def text_budget_chars(*, images: int = 0, overhead_bytes: int = 0) -> int:
    """动态文本批预算（字符数）：按冻结上下文/输出/图片预留反推。

    中文按 3 字节/字符的保守上界换算；未配置上下文时退回旧口径
    （BID_EVAL_REVIEW_REQUEST_CHARS 默认 64000）。"""
    configured = int(execution_config_value("llm_context_tokens") or 0)
    if not configured:
        return max(8000, int(os.environ.get("BID_EVAL_REVIEW_REQUEST_CHARS", "64000")))
    output = int(execution_config_value("llm_default_max_tokens") or 8192)
    usable = configured - output - _image_reserve() * max(0, images) - 1024 - max(0, overhead_bytes)
    return max(4000, usable // 3)


def image_capacity(*, text_bytes: int = 0, max_images: int = 8) -> int:
    """本次请求最多能携带几张页图（0=装不下，调用方应放弃图片通道）。"""
    configured = int(execution_config_value("llm_context_tokens") or 0)
    if not configured:
        return max_images
    output = int(execution_config_value("llm_default_max_tokens") or 8192)
    usable = configured - output - max(0, text_bytes) - 1024
    return max(0, min(max_images, usable // _image_reserve()))


# 校准估算（run221 离线拟合，2026-12-01）：DeepSeek-V4.1-Flash 的 tokens_in 在 216 个纯文本
# 批次上约为 0.745·CJK + 0.641·ASCII + 3946。取 1.3·CJK + 0.7·ASCII + 6000，对全部纯文本批次
# 都不低估（最小余量 393 token）。系统提示词按字符计入，属于有意偏保守。
# 旧口径 UTF-8 字节数对中文约 3 token/字，会把可接受的请求高估约 4 倍，导致整段被拒。
CALIBRATED_CJK_TOKENS = 1.3
CALIBRATED_ASCII_TOKENS = 0.7
CALIBRATED_BASE_TOKENS = 6000


def estimate_text_tokens(text: str) -> int:
    cjk = sum(1 for ch in text if ord(ch) >= 128)
    return int(CALIBRATED_CJK_TOKENS * cjk + CALIBRATED_ASCII_TOKENS * (len(text) - cjk)
               + CALIBRATED_BASE_TOKENS)


def request_usage(system: str, user: str, images: list[str] | None = None) -> dict:
    configured = int(execution_config_value("llm_context_tokens") or 0)
    output = int(execution_config_value("llm_default_max_tokens") or 8192)
    text = json.dumps([{"role": "system", "content": system},
                       {"role": "user", "content": user}], ensure_ascii=False)
    image_reserve = _image_reserve()
    return {"text_chars": len(text),
            # 准入依据：校准估算。字节上界仅作审计对照，不参与准入。
            "text_token_estimate": estimate_text_tokens(text),
            "text_token_upper_bound": len(text.encode("utf-8")),
            "image_count": len(images or []), "image_token_reserve": image_reserve * len(images or []),
            "output_tokens": output, "context_tokens": configured,
            "context_verified": configured > 0}


def assert_request_fits(system: str, user: str, images: list[str] | None = None) -> dict:
    usage = request_usage(system, user, images)
    chars = max(8000, int(os.environ.get("BID_EVAL_REVIEW_REQUEST_CHARS", "64000")))
    if usage["text_chars"] > chars or usage["image_count"] > 4:
        raise ReviewContextExceeded("完整评审请求超过安全批次预算，必须继续拆分材料或事实组")
    if usage["context_tokens"] and (
        usage["text_token_estimate"] + usage["image_token_reserve"] + usage["output_tokens"] + 1024
        > usage["context_tokens"]
    ):
        raise ReviewContextExceeded("完整评审请求超过已配置模型上下文，禁止删除证据或压低合法输出预算")
    return usage
