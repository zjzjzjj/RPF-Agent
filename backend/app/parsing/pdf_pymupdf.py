"""PDF 解析主路径：PyMuPDF（pymupdf）。

2026-10-13 许可决策反转（原 0001 决策弃用 AGPL 的 PyMuPDF，现按项目方向切回，
见 docs/decisions/0001 文末反转记录）；pdfplumber 保留为回退引擎
（BID_EVAL_PDF_ENGINE=pdfplumber 一行切回，MIT 闭包不变、不带 OCR）。

产出（与 pdf_pdfplumber.extract_pdf 同签名同契约）：
- 每页文本（逐行，附行 bbox）、页宽高、文字层标记；
- 表格 bbox（供条款树排除编号扫描）；
- 逐页 OCR 兜底：页字符数过少的页用 pypdfium2 渲染页图 → rapidocr 识别
  （扫描封面 + 数字正文的标准标书不再被整体拒绝）。

与 pdfplumber 行为对齐的两个关键点：
- 行文本 = span **无空格拼接**（中文不能插空格）；
- 行排序 = (round(y0,1), x0)（稳定阅读顺序，否则条款树边界漂移）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit, urlunsplit

from app import config
from app.parsing.base import DocumentRejectedError, ExtractedDocument, ExtractedPage

log = logging.getLogger("bid_eval.parsing.pymupdf")

_MAGIC_WINDOW = 1024  # 魔数探测窗口：容忍真实平台 PDF 的前导垃圾/电子签章头


def _check_file(path: str) -> None:
    p = Path(path)
    if not p.exists() or p.stat().st_size == 0:
        raise DocumentRejectedError(config.REJECT_EMPTY_FILE, "文件为空或不存在")
    if p.stat().st_size > config.max_parse_file_bytes():
        raise DocumentRejectedError(config.REJECT_TOO_LARGE, "文件超过大小上限")
    with open(path, "rb") as fh:
        head = fh.read(_MAGIC_WINDOW)
    if b"%PDF" not in head:
        raise DocumentRejectedError(config.REJECT_NOT_A_PDF, "文件不是 PDF 格式")


def _page_lines(page) -> tuple[list[str], list[tuple[float, float, float, float]]]:  # noqa: ANN001
    """页 → (行文本列表, 行 bbox 列表)。

    两步：① get_text("dict") 取原始行（spans 无空格拼接）；② **按 y 区间重叠合并
    视觉行**——PyMuPDF 把表格一行按单元格拆成多行（"档次"/"分值区间"/"评分标准"
    各一行），而下游（条款树编号扫描、LLM 的评分表抽取与证据定位）依赖
    "优 17-20分 判据…" 这样的整行形态；pdfplumber 的 extract_text_lines 正是按
    视觉行返回的，这里必须对齐，否则评分表抽取整块丢失。
    """
    raw: list[tuple[float, float, float, float, str]] = []
    data = page.get_text("dict")
    for block in data.get("blocks") or []:
        for line in block.get("lines") or []:
            text = "".join(span.get("text", "") for span in line.get("spans") or [])
            if not text.strip():
                continue
            x0, y0, x1, y1 = line.get("bbox") or (0, 0, 0, 0)
            raw.append((float(y0), float(x0), float(x1), float(y1), text))
    raw.sort(key=lambda r: (round(r[0], 1), r[1]))

    rows: list[list] = []  # 每项 [y0, x0, x1, y1, text]
    for y0, x0, x1, y1, text in raw:
        if rows:
            py0, _px0, px1, py1, ptext = rows[-1]
            overlap = min(py1, y1) - max(py0, y0)
            small = min(py1 - py0, y1 - y0)
            if small > 0 and overlap > 0.5 * small:
                # 同一视觉行（y 重叠过半）：合并文本与 bbox
                rows[-1] = [py0, min(_px0, x0), max(px1, x1), max(py1, y1),
                            ptext + " " + text]
                continue
        rows.append([y0, x0, x1, y1, text])

    texts = [r[4] for r in rows]
    boxes = [(r[1], r[0], r[2], r[3]) for r in rows]
    return texts, boxes


def _page_tables(page) -> list[tuple[float, float, float, float]]:  # noqa: ANN001
    tables = page.find_tables()
    out: list[tuple[float, float, float, float]] = []
    for table in tables or []:
        x0, top, x1, bottom = table.bbox
        out.append((float(x0), float(top), float(x1), float(bottom)))
    return out


# ---------------------------------------------------------------------------
# OCR 兜底（扫描页）
# ---------------------------------------------------------------------------
def _ocr_cache_path(png_bytes: bytes, engine: str, variant: str) -> Path:
    """OCR 结果缓存路径。

    键含 engine + 版本号 + 路径变体（page=整页渲染 / img=嵌入图原图）+ 提示词：
    旧实现只有 engine-v1，改渲染倍率/换 OCR 路径时旧结果会被复用（"字节变了
    所以键变了"是隐式推理，不可靠）。v2 显式失效历史缓存。
    """
    endpoint = urlsplit(config.paddle_ocr_url())
    host = endpoint.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    safe_endpoint = urlunsplit((endpoint.scheme, host + (f":{endpoint.port}" if endpoint.port else ""),
                               endpoint.path, "", ""))
    profile = [engine, "v3-complete", variant, config.paddle_ocr_prompt(), config.paddle_ocr_model(),
               config.paddle_ocr_max_tokens(), safe_endpoint]
    key = hashlib.sha256(json.dumps(profile, ensure_ascii=False).encode() + b"\x00" + png_bytes).hexdigest()
    return config.data_dir() / "ocr_cache" / key / "result.json"


def _cached_lines(
    png_bytes: bytes, engine: str, variant: str
) -> list[tuple[str, tuple[float, float, float, float]]] | None:
    path = _ocr_cache_path(png_bytes, engine, variant)
    if not path.exists():
        return None
    try:
        cached = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(cached, dict) or cached.get("version") != 3 or cached.get("engine") != engine
                or cached.get("image_sha256") != hashlib.sha256(png_bytes).hexdigest()):
            return None
        rows = cached.get("rows")
        if not isinstance(rows, list) or not rows:
            return None
        checksum = hashlib.sha256(json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
        if checksum != cached.get("rows_sha256"):
            return None
        if any(not isinstance(r, list) or len(r) != 2 or not isinstance(r[0], str) or not r[0].strip()
               or not isinstance(r[1], list) or len(r[1]) != 4
               or not all(isinstance(v, (float, int)) and math.isfinite(v) for v in r[1]) for r in rows):
            return None
        return [(r[0], tuple(r[1])) for r in rows]
    except Exception:  # noqa: BLE001 —— 缓存坏了当没有
        return None


def _store_lines(
    png_bytes: bytes,
    engine: str,
    variant: str,
    lines: list[tuple[str, tuple[float, float, float, float]]],
) -> None:
    path = _ocr_cache_path(png_bytes, engine, variant)
    try:
        from app.parsing.pdf_runtime import atomic_json

        if lines and all(t.strip() for t, _ in lines):
            rows = [[t, list(b)] for t, b in lines]
            atomic_json(path, {"version": 3, "engine": engine, "rows": rows,
                               "image_sha256": hashlib.sha256(png_bytes).hexdigest(),
                               "rows_sha256": hashlib.sha256(json.dumps(
                                   rows, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()})
    except Exception as exc:  # noqa: BLE001 —— 缓存写失败不影响解析
        log.warning("OCR 缓存写入失败：%s", exc)


def _has_large_image(page) -> bool:  # noqa: ANN001
    """页面含大幅图像（单图占比 ≥ OCR_IMAGE_MIN_RATIO）——「标题+扫描图」混排页的典型形态。

    这类页正文标题让字符数超过 OCR 阈值（30），但扫描图内容（合同/发票/验收
    报告）从未被识别（2026-10-15 实证：龙即 309 页、p133 验收报告 6143 字符
    丢失）。触发条件补充：字数少 + 大图 → 必须走 OCR。
    """
    try:
        rect = page.rect
        page_area = max(1.0, float(rect.width) * float(rect.height))
        for img in page.get_image_info():
            bbox = img.get("bbox")
            if not bbox:
                continue
            w = max(0.0, float(bbox[2]) - float(bbox[0]))
            h = max(0.0, float(bbox[3]) - float(bbox[1]))
            if (w * h) / page_area >= config.OCR_IMAGE_MIN_RATIO:
                return True
    except Exception:  # noqa: BLE001 —— 图像探测失败按无图处理
        return False
    return False


def _to_png(data: bytes) -> bytes | None:
    """嵌入图流 → PNG 字节（PIL 重编码）。

    嵌入流常是 JPEG/CMYK/带 SMask，直接 base64 加 `data:image/png` 前缀会被
    服务端拒绝或解码出错；重编码后缓存键也与原始 ext 无关、稳定。
    打不开（JPX 等）返回 None，由调用方退回整页渲染。
    """
    import io

    try:
        from PIL import Image

        img = Image.open(io.BytesIO(data))
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()
    except Exception:  # noqa: BLE001
        return None


def _page_image_blocks(
    doc, page, min_ratio: float | None = None  # noqa: ANN001
) -> list[tuple[tuple[float, float, float, float], bytes]]:
    """页内大幅嵌入图 → [((x0,y0,x1,y1), png_bytes)]（阅读序）。

    2026-10-21 服务器实证：整页渲染图送 PaddleOCR-VL **只能读回文字层**
    （诚道 p46 只返回"第 45 页"），而**嵌入图原图**能完整读出内容
    （同页 366 字："国家市场监督管理总局 全国认证认可信息公共服务平台…
    证书编号：02623Q30431R5M-HZ…杭州诚道科技股份有限公司"）。故扫描件优先原图。
    """
    try:
        rotation = abs(float(page.rotation or 0))
    except Exception:  # noqa: BLE001
        rotation = 0.0
    if rotation > 0.01:
        return []  # 旋转页 placement bbox 与渲染坐标不一致，退回整页渲染
    try:
        rect = page.rect
        page_area = max(1.0, float(rect.width) * float(rect.height))
        infos = page.get_image_info(xrefs=True)
    except Exception:  # noqa: BLE001
        return []
    out: list[tuple[tuple[float, float, float, float], bytes]] = []
    for info in infos or []:
        try:
            xref = int(info.get("xref") or 0)
        except (TypeError, ValueError):
            continue
        if xref <= 0:
            continue  # 内联图无 xref，extract_image 取不到
        bbox = info.get("bbox")
        if not bbox:
            continue
        x0, y0, x1, y1 = (float(v) for v in bbox[:4])
        w, h = max(0.0, x1 - x0), max(0.0, y1 - y0)
        if (w * h) / page_area < (
            config.OCR_IMAGE_MIN_RATIO if min_ratio is None else float(min_ratio)
        ):
            continue  # logo/印章/水印
        try:
            raw = doc.extract_image(xref)
        except Exception:  # noqa: BLE001
            continue
        if min(int(raw.get("width") or 0), int(raw.get("height") or 0)) < config.OCR_IMAGE_MIN_SIDE:
            continue
        png = _to_png(raw.get("image") or b"")
        if png is None:
            continue
        out.append(((x0, y0, x1, y1), png))
    out.sort(key=lambda item: (round(item[0][1], 1), item[0][0]))
    return out


_STATE_LOCK = threading.Lock()


def _remote_text(png_bytes: bytes, state: dict) -> str:
    """远程 OCR 调用（带熔断）。不可用或失败抛 RuntimeError。

    并行 OCR 下多个线程共享 state（失败计数/熔断标记），更新必须加锁。
    """
    if not state.get("remote_ok"):
        raise RuntimeError("远程 OCR 不可用")
    from app.parsing import paddle_client

    try:
        text = paddle_client.remote_ocr_page(png_bytes)
    except RuntimeError:
        with _STATE_LOCK:
            state["remote_failures"] = int(state.get("remote_failures", 0)) + 1
            if state["remote_failures"] >= config.ocr_max_failures():
                state["remote_ok"] = False
                state["tripped"] = True
        raise
    with _STATE_LOCK:
        state["remote_failures"] = 0
    return text


def _rapid_lines(
    png_bytes: bytes, rect: tuple[float, float, float, float]
) -> list[tuple[str, tuple[float, float, float, float]]]:
    """本地 rapidocr 识别并把像素 bbox 换算到给定 rect（PDF 点坐标）。"""
    import struct
    from app.parsing.pdf_runtime import run_pdf_task

    if len(png_bytes) < 24 or png_bytes[:8] != b"\x89PNG\r\n\x1a\n":
        raise RuntimeError("OCR 输入不是完整 PNG 图像")
    # PNG IHDR is fixed-size; native image decoding and local OCR stay in a worker.
    px_w, px_h = struct.unpack(">II", png_bytes[16:24])
    sx = max(1e-6, (rect[2] - rect[0]) / max(1, px_w))
    sy = max(1e-6, (rect[3] - rect[1]) / max(1, px_h))
    return [
        (
            t,
            (rect[0] + b[0] * sx, rect[1] + b[1] * sy, rect[0] + b[2] * sx, rect[1] + b[3] * sy),
        )
        for t, b in run_pdf_task("rapid_lines", png_bytes)
    ]


def _lines_in_rect(
    text: str, rect: tuple[float, float, float, float]
) -> list[tuple[str, tuple[float, float, float, float]]]:
    """整块文本按行拆开，每行都赋该块的 rect。

    远程引擎不返回 bbox。赋"该图/该页的 rect"而不是整页 rect，比旧实现
    （整页 blob 单行）更精确：`_in_table` 表格排除能生效，且**行数与
    text.split("\\n") 一一对应**（旧实现违反 base.ExtractedPage 契约，
    导致后续行 bbox=None 并可能凭空造出条款节点）。
    """
    return [(line, rect) for line in text.split("\n") if line.strip()]


def _ocr_image_lines(
    png_bytes: bytes, rect: tuple[float, float, float, float], engine: str, state: dict
) -> list[tuple[str, tuple[float, float, float, float]]]:
    """单张嵌入图 → OCR 行（带缓存）。"""
    variant = "img:" + json.dumps(rect)
    return _complete_ocr_lines(png_bytes, rect, engine, state, variant)


def _ocr_render_lines(
    png_bytes: bytes, page, engine: str, state: dict  # noqa: ANN001
) -> list[tuple[str, tuple[float, float, float, float]]]:
    """整页渲染图 → OCR 行（带缓存）。"""
    variant = f"page:{page.rect.width}:{page.rect.height}"
    rect = (0.0, 0.0, float(page.rect.width), float(page.rect.height))
    return _complete_ocr_lines(png_bytes, rect, engine, state, variant)


def _complete_ocr_lines(png_bytes: bytes, rect, engine: str, state: dict, variant: str):
    from app.parsing.pdf_runtime import artifact_lock

    engines = ["remote_paddle", "rapidocr"] if engine == "remote_paddle" else ["rapidocr"]
    for actual_engine in engines:
        cache = _ocr_cache_path(png_bytes, actual_engine, variant)
        with artifact_lock(cache.with_suffix(".lock")):
            cached = _cached_lines(png_bytes, actual_engine, variant)
            if cached is not None:
                return cached
            try:
                lines = (_lines_in_rect(_remote_text(png_bytes, state), rect) if actual_engine == "remote_paddle"
                         else _rapid_lines(png_bytes, rect))
                if not lines:
                    raise RuntimeError("OCR 未产生有效文本")
            except RuntimeError as exc:
                if actual_engine == engines[-1]:
                    raise
                log.warning("远程 OCR 未完成，尝试本地引擎：%s", type(exc).__name__)
                continue
            _store_lines(png_bytes, actual_engine, variant, lines)
            return lines
    raise RuntimeError("OCR 未完成")


def _ocr_page(
    doc, page, engine: str, state: dict  # noqa: ANN001
) -> tuple[list[tuple[str, tuple[float, float, float, float]]], str, bool]:
    """页 → (OCR 行, 路径 img|page, 是否低产出)。

    优先对页内嵌入图**原图**逐张 OCR（质量与速度都优于整页渲染），
    无可用图时退回整页渲染。两者都失败时抛 RuntimeError（调用方记警告）。
    """
    import pymupdf as fitz

    last_exc: Exception | None = None
    blocks = _page_image_blocks(doc, page)
    if blocks:
        lines: list[tuple[str, tuple[float, float, float, float]]] = []
        for rect, png in blocks:
            try:
                lines.extend(_ocr_image_lines(png, rect, engine, state))
            except RuntimeError as exc:
                last_exc = exc
        if lines:
            return lines, "img", False
    pix = page.get_pixmap(
        matrix=fitz.Matrix(config.OCR_RENDER_SCALE, config.OCR_RENDER_SCALE)
    )
    png_bytes = pix.tobytes("png")
    try:
        lines = _ocr_render_lines(png_bytes, page, engine, state)
    except RuntimeError:
        if last_exc is not None:
            raise last_exc
        raise
    low = len("".join(t for t, _b in lines).strip()) < config.OCR_RENDER_MIN_CHARS
    return lines, "page", low


def _prepare_ocr_images(path: str, page_no: int, min_image_ratio: float, *,
                        force_full_page: bool = False) -> dict:
    from app.parsing.pdf_runtime import run_pdf_task

    return run_pdf_task("ocr_images", path, page_no, min_image_ratio, config.OCR_RENDER_SCALE,
                        force_full_page=force_full_page)


def ocr_pages_text(
    path: str, page_nos: list[int], min_image_ratio: float = 0.10, *,
    on_textless: Callable[[dict], None] | None = None,
) -> dict[int, str]:
    """对指定页做定向 OCR（材料可见性救援），返回 page_no → 文本；**不写库**。

    与正常解析不同：**绕过 need_ocr 阈值**。材料页常是"标题 43 字 + 占比 0.19–0.23
    的发票/合同扫描图"——字符数 >30、图片占比 <0.35，正常解析不触发 OCR，文本里
    永远没有发票内容（2026-10-21 实证：doc2 发票页 132/141/… 只有
    "8.x.2 发票 - 124 -"）。这里优先 OCR **嵌入图原图**（阈值放宽到 min_image_ratio），
    无合适图再整页渲染。最多两页并行；结果及回调按输入页序归并。
    ``on_textless`` 只接收已执行但无文字的图像，调用方仍须视觉核验；
    其他技术故障始终抛出。默认保持完整文字读取的严格失败契约。
    """
    _check_file(path)
    from app.parsing.ocr import ocr_backend_available

    available, engine = ocr_backend_available()
    if not available:
        raise RuntimeError("OCR 后端不可用")
    from app.parsing.pdf_runtime import OCRNoTextError, OCRProcessingError
    from app.services.review_activity import report

    out: dict[int, str] = {}
    page_nos = list(dict.fromkeys(int(p) for p in page_nos))
    file_name = Path(path).name

    def contextual_error(exc, context):
        location = f"文件 {file_name} 第 {context['page_no']} 页"
        if context.get("image_index"):
            location += f"第 {context['image_index']}/{context['image_count']} 张图像"
        message = f"{location} {context['action']}：{exc}"
        attempts = list(getattr(exc, "engine_attempts", []))
        if isinstance(exc, OCRNoTextError):
            return OCRNoTextError(message, context=context, engine_attempts=attempts)
        if isinstance(exc, OCRProcessingError):
            return OCRProcessingError(message, context=context, engine_attempts=attempts)
        error = RuntimeError(message)
        error.ocr_context = context
        error.engine_attempts = attempts
        return error

    def recognize_page(index, pno):
        from app.jobs.queue import JobCancelled

        report(f"OCR 第 {index}/{len(page_nos)} 页（原文件第 {pno} 页）")
        context = {"file_name": file_name, "page_no": pno, "action": "prepare_ocr_images"}
        try:
            prepared = _prepare_ocr_images(path, pno, min_image_ratio)
        except JobCancelled:
            raise
        except RuntimeError as exc:
            raise contextual_error(exc, context) from exc
        images = prepared["images"]
        if not images:
            raise contextual_error(RuntimeError("没有可完成 OCR 的目标图像"), context)
        parts, unresolved = [], []
        for image_index, image in enumerate(images, 1):
            context = {"file_name": file_name, "page_no": pno, "action": "ocr_image",
                       "image_index": image_index, "image_count": len(images),
                       "image_kind": prepared["kind"], "image_rect": list(image["rect"]),
                       "image_sha256": hashlib.sha256(image["png"]).hexdigest()}
            try:
                text = _rescue_ocr_text(image["png"], engine)
                if not text.strip():
                    raise OCRNoTextError()
            except OCRNoTextError as exc:
                error = contextual_error(exc, context)
                if on_textless is None:
                    raise error from exc
                unresolved.append({**context, "engine_attempts": error.engine_attempts,
                                   "error": str(error), "state": "requires_vision"})
                continue
            except JobCancelled:
                raise
            except RuntimeError as exc:
                raise contextual_error(exc, context) from exc
            parts.append(text.strip())
        return pno, "\n".join(parts), unresolved

    # Each task owns a distinct Context; run identity, frozen model settings,
    # cancellation and activity observers must survive these executor threads.
    with ThreadPoolExecutor(max_workers=config.ocr_page_concurrency(), thread_name_prefix="targeted-ocr") as pool:
        pending = deque()
        source = iter(enumerate(page_nos, 1))

        def schedule():
            item = next(source, None)
            if item is not None:
                pending.append(pool.submit(copy_context().run, recognize_page, *item))

        schedule()
        schedule()
        try:
            while pending:
                pno, text, unresolved = pending.popleft().result()
                for issue in unresolved:
                    on_textless(issue)
                if text:
                    out[pno] = text
                schedule()
        finally:
            for future in pending:
                future.cancel()
    return out


def _rescue_ocr_page_text(doc, page, engine: str, min_image_ratio: float) -> str:  # noqa: ANN001
    """单页救援 OCR：嵌入图原图（放宽阈值）优先 → 整页渲染 → 本地 rapidocr。"""
    import pymupdf as fitz

    try:
        blocks = _page_image_blocks(doc, page, min_ratio=min_image_ratio)
    except Exception:  # noqa: BLE001
        blocks = []
    if blocks:
        # Every selected image must succeed; the first readable one is not a full page.
        return "\n".join(_rescue_ocr_text(png, engine) for _rect, png in blocks)
    pix = page.get_pixmap(matrix=fitz.Matrix(config.OCR_RENDER_SCALE, config.OCR_RENDER_SCALE))
    return _rescue_ocr_text(pix.tobytes("png"), engine)


# 恢复链 OCR 磁盘缓存命中计数（A2，run261）：命中零成本，不计入每家预算。
_RESCUE_CACHE_LOCK = threading.Lock()
_RESCUE_CACHE_HITS = 0


def rescue_cache_hits() -> int:
    with _RESCUE_CACHE_LOCK:
        return _RESCUE_CACHE_HITS


def _rescue_ocr_text(png_bytes: bytes, engine: str) -> str:
    from app.errors import AppError
    from app.jobs.queue import JobCancelled
    from app.parsing import paddle_client
    from app.parsing.pdf_runtime import OCRNoTextError, OCRProcessingError, artifact_lock, atomic_json, run_pdf_task

    global _RESCUE_CACHE_HITS
    engines = ["remote_paddle", "rapidocr"] if engine == "remote_paddle" else ["rapidocr"]
    attempts = []

    def cached_text(path, actual_engine):
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
            if (isinstance(cached, dict) and cached.get("version") == 3
                    and cached.get("complete") is True and cached.get("engine") == actual_engine
                    and cached.get("image_sha256") == hashlib.sha256(png_bytes).hexdigest()
                    and isinstance(cached.get("text"), str) and cached["text"].strip()
                    and cached.get("text_sha256") == hashlib.sha256(cached["text"].encode()).hexdigest()):
                return cached["text"]
        except (OSError, ValueError, AttributeError):
            pass
        return None

    def _cache_return(text):
        global _RESCUE_CACHE_HITS
        with _RESCUE_CACHE_LOCK:
            _RESCUE_CACHE_HITS += 1
        return text

    # A prior successful fallback is already a complete reading of these exact
    # image bytes. Reuse it before retrying a remote engine that failed earlier.
    # Empty, partial, corrupt or differently configured results cannot qualify.
    for actual_engine in engines:
        path = _ocr_cache_path(png_bytes, actual_engine, "rescue-complete")
        if path.is_file():
            with artifact_lock(path.with_suffix(".lock")):
                text = cached_text(path, actual_engine)
                if text is not None:
                    return _cache_return(text)
    for actual_engine in engines:
        path = _ocr_cache_path(png_bytes, actual_engine, "rescue-complete")
        with artifact_lock(path.with_suffix(".lock")):
            text = cached_text(path, actual_engine)
            if text is not None:
                return _cache_return(text)
            try:
                # The strict client rejects a truncated segment too; no partial output is published.
                text = (paddle_client.remote_ocr_page(png_bytes) if actual_engine == "remote_paddle"
                        else run_pdf_task("rapid_text", png_bytes))
                if not text.strip():
                    raise OCRNoTextError()
            except (AppError, JobCancelled):
                # Cancellation, budget and policy exits cannot trigger another engine.
                raise
            except RuntimeError as exc:
                attempts.append({"engine": actual_engine,
                    "outcome": "no_text" if isinstance(exc, OCRNoTextError) else "failed",
                    "error_type": type(exc).__name__, "error": str(exc)})
                if actual_engine == engines[-1]:
                    if isinstance(exc, OCRNoTextError):
                        exc.engine_attempts = attempts
                        raise
                    raise OCRProcessingError(str(exc), engine_attempts=attempts) from exc
                log.warning("材料页远程 OCR 未完成，尝试本地引擎：%s", type(exc).__name__)
                continue
            atomic_json(path, {"version": 3, "complete": True, "engine": actual_engine,
                               "image_sha256": hashlib.sha256(png_bytes).hexdigest(), "text": text.strip(),
                               "text_sha256": hashlib.sha256(text.strip().encode()).hexdigest()})
            return text.strip()
    raise RuntimeError("OCR 未完成")


_MATERIAL_HINTS = (
    "合同", "发票", "验收", "证书", "认证", "资质", "营业执照", "社保", "授权",
    "业绩", "案例", "检测", "设备", "购置", "审计", "信用", "资信", "体系",
    "ISO", "CMMI", "简历", "职称", "售后", "承诺", "供应商", "证明", "用户报告",
)


def _neighbor_material_pages(records: list[dict], span: int = 2) -> set[int]:
    """邻页命中证明材料关键词的页号（供扫描页补判归属）。

    2026-12-09（A-1，run1 诚道 c12 实证）：扫描页自己的文字层常只剩「第45页」，
    按本页文字层判「是不是证明页」在最需要它的地方失效。改为看 ±span 邻页的
    文字层——合同/发票/验收/证书通常成组出现，邻页标题足以给扫描页定性。
    """
    hits: set[int] = set()
    for idx, item in enumerate(records):
        sample = " ".join(item["texts"])[:400]
        if not any(hint in sample for hint in _MATERIAL_HINTS):
            continue
        for j in range(max(0, idx - span), min(len(records), idx + span + 1)):
            hits.add(int(records[j]["page_no"]))
    return hits


def _ocr_priority(item: dict, neighbor_hits: set[int] | None = None) -> tuple[int, int]:
    """材料页优先：证明材料关键词命中页先占 OCR 预算。

    本页命中 → 0；邻页命中（扫描页靠邻页定性）→ 1；其余 → 2。
    """
    sample = " ".join(item["texts"])[:400]
    if any(hint in sample for hint in _MATERIAL_HINTS):
        return (0, item["page_no"])
    if neighbor_hits and int(item["page_no"]) in neighbor_hits:
        return (1, item["page_no"])
    return (2, item["page_no"])


def _is_proof_candidate(item: dict, neighbor_hits: set[int] | None = None) -> bool:
    """本页或邻页命中证明材料关键词 → 算证明类候选页。"""
    return _ocr_priority(item, neighbor_hits)[0] <= 1


def extract_pdf(path: str, on_progress: Callable[[int, int], None] | None = None) -> ExtractedDocument:
    """解析 PDF：页文本 + 行 bbox + 表格 bbox + 扫描页 OCR 兜底。

    ``on_progress(page_no, page_total)`` 逐页回调：大标书（数百页扫描件）单页
    OCR 可达数秒，调用方据此刷新任务心跳，避免长任务被判僵尸重复领取。
    """
    from types import SimpleNamespace
    from app.parsing.pdf_runtime import run_pdf_task
    from app.jobs.queue import JobCancelled

    _check_file(path)
    warnings: list[str] = []
    degraded = False
    pages: list[ExtractedPage] = []
    table_boxes: dict[int, list[tuple[float, float, float, float]]] = {}
    ocr_used = False

    try:
        layout = run_pdf_task("layout", path)
    except JobCancelled:
        raise
    except Exception as exc:  # noqa: BLE001
        msg = str(exc).lower()
        if "password" in msg or "encrypt" in msg or "加密" in msg:
            raise DocumentRejectedError(config.REJECT_ENCRYPTED, "PDF 已加密，无法解析") from exc
        raise DocumentRejectedError(config.REJECT_EXTRACTION_FAILED, f"PDF 打开失败：{exc}") from exc

    if layout["page_count"] == 0:
        raise DocumentRejectedError(config.REJECT_EMPTY_FILE, "PDF 没有任何页面")

    ocr_budget = config.ocr_max_pages() if config.ocr_enabled() else 0
    ocr_available = False
    ocr_engine = config.ocr_engine()
    if ocr_budget > 0:
        # 2026-10-21 修复：必须按配置解析可用性（远程引擎探针），不能只看
        # 本地 rapidocr——旧实现在未装 rapidocr 的镜像里让 4 份标书零 OCR。
        from app.parsing.ocr import ocr_backend_available

        try:
            ocr_available, ocr_engine = ocr_backend_available()
        except Exception:  # noqa: BLE001
            ocr_available = False
    ocr_state: dict = {"remote_ok": ocr_engine == "remote_paddle"}
    if ocr_available:
        # 实际使用的引擎必须落进 warnings：这是排查"OCR 静默没跑"的唯一抓手
        warnings.append(
            f"OCR 引擎：{ocr_engine}"
            + (f"（{config.paddle_ocr_url()}）" if ocr_engine == "remote_paddle" else "")
        )
    ocr_pages = 0
    ocr_img_pages = 0
    ocr_skipped_pages = 0

    total_chars = 0
    no_text_pages = 0
    page_total = int(layout.get("page_count") or len(layout["pages"]))

    # ── 第一遍：组装基础页信息、收集待 OCR 页 ──────────────────────────────
    # 旧实现逐页串行 OCR（单页 2–7 秒），1200+ 页扫描标书一份要 30–40 分钟。
    # 拆分两遍后 OCR 页可并行；预算截断时按"材料页优先"挑页，先保证证明材料。
    records: list[dict] = []
    for record in layout["pages"]:
        i = int(record["page_no"])
        if on_progress is not None:
            on_progress(i, page_total)
        width, height = float(record["width"]), float(record["height"])
        texts, boxes = list(record["texts"]), list(record["boxes"])
        warnings.extend(record["warnings"])
        degraded = degraded or bool(record["warnings"])
        chars = sum(len(t) for t in texts)
        total_chars += chars
        blank = chars == 0 and not record["has_images"]  # 真空白页（分隔页）：不浪费 OCR
        records.append({
            "page_no": i, "width": width, "height": height,
            "texts": texts, "boxes": boxes, "has_layer": bool(texts),
            "tables": record["tables"],
            "source": "skipped" if blank else "text",
            "need_ocr": (not blank) and (
                chars < config.OCR_PAGE_MIN_CHARS
                or (chars < config.OCR_MIXED_PAGE_MAX_CHARS and record["has_large_image"])
            ),
        })

    selected: list[dict] = []
    candidates = [r for r in records if r["need_ocr"]]
    if candidates and ocr_budget > 0 and ocr_available:
        # A-1（2026-12-09 用户拍板「只 OCR 证明类页 + 自动回退」）：
        # ①证明类页（本页或邻页命中材料关键词）优先；②定位到的证明类页少于
        # 阈值 = 定位层不可靠（目录写得差的投标公司），自动回退为全部扫描页
        # OCR，宁慢不漏；③页数上限不再截断证明页（下限语义，与 A-3 一致）。
        neighbor_hits = _neighbor_material_pages(records)
        if config.ocr_prioritize_material():
            candidates.sort(key=lambda r: _ocr_priority(r, neighbor_hits))
        proof = [r for r in candidates if _is_proof_candidate(r, neighbor_hits)]
        auto_fallback = len(proof) < config.ocr_proof_min_pages()
        selected = list(candidates) if auto_fallback else proof
        picked = {id(r) for r in selected}
        for r in candidates:
            if id(r) in picked:
                continue
            r["need_ocr"] = False
            ocr_skipped_pages += 1
            warnings.append(f"第 {r['page_no']} 页疑似扫描件，本页与邻页均未命中"
                            "证明材料关键词，本轮不 OCR")
        if selected:
            warnings.append(
                f"扫描页 {len(candidates)} 页，本轮 OCR {len(selected)} 页（"
                + ("自动回退：定位到的证明类页不足，整册扫描页全读"
                   if auto_fallback else "证明类材料页优先")
                + f"；上限 {config.ocr_max_pages()} 页为下限语义不截断）")
    else:
        intentional_off = not config.ocr_enabled()
        for r in candidates:
            r["need_ocr"] = False
            no_text_pages += 1
            if intentional_off:
                warnings.append(f"第 {r['page_no']} 页扫描件（OCR 已关闭，按扫描页标签处理）")
            else:
                warnings.append(
                    f"第 {r['page_no']} 页疑似扫描件（OCR 不可用：引擎 {ocr_engine}，"
                    "远程探针未通过且本地未安装 rapidocr-onnxruntime）"
                )
        if intentional_off and candidates:
            warnings.append(f"扫描页 {len(candidates)} 页未做内容识别（BID_EVAL_OCR=0）")

    # ── 第二遍：并行 OCR（每页独立：独立缓存目录 + 原子锁，互不共享页数据）──
    def _ocr_one(item: dict) -> dict:
        i = item["page_no"]
        try:
            prepared = _prepare_ocr_images(path, i, config.OCR_IMAGE_MIN_RATIO)
            path_kind = prepared["kind"]
            ocr_lines = []
            for image in prepared["images"]:
                if path_kind == "img":
                    lines = _ocr_image_lines(image["png"], tuple(image["rect"]), ocr_engine, ocr_state)
                else:
                    geometry = SimpleNamespace(
                        rect=SimpleNamespace(width=item["width"], height=item["height"])
                    )
                    lines = _ocr_render_lines(image["png"], geometry, ocr_engine, ocr_state)
                if not lines:
                    raise RuntimeError("OCR 未完整读取全部目标图像")
                ocr_lines.extend(lines)
            if on_progress is not None:
                on_progress(i, page_total)
            return {"ok": True, "lines": ocr_lines, "kind": path_kind}
        except JobCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 —— 调用方统一记警告
            return {"ok": False, "error": str(exc)}

    results: dict[int, dict] = {}
    if selected:
        workers = min(config.ocr_page_concurrency(), len(selected))
        if workers <= 1:
            for item in selected:
                results[item["page_no"]] = _ocr_one(item)
        else:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ocr-page") as pool:
                futures = {pool.submit(_ocr_one, item): item["page_no"] for item in selected}
                try:
                    for fut in as_completed(futures):
                        results[futures[fut]] = fut.result()
                except BaseException:
                    for fut in futures:
                        fut.cancel()
                    raise

    # ── 第三遍：按页序合并 OCR 结果 ─────────────────────────────────────
    for item in records:
        i = item["page_no"]
        texts, boxes = item["texts"], item["boxes"]
        source = item["source"]
        res = results.get(i)
        if res is not None:
            if res["ok"]:
                ocr_lines = res["lines"]
                low_yield = len("".join(t for t, _ in ocr_lines).strip()) < config.OCR_RENDER_MIN_CHARS
                # 与文字层合并（阅读序）：文字层常含标题/页码，OCR 补扫描内容
                merged = [(round(b[1], 1), b[0], t, b) for t, b in zip(texts, boxes)]
                merged += [(round(b[1], 1), b[0], t, b) for t, b in ocr_lines if t.strip()]
                merged.sort(key=lambda r: (r[0], r[1]))
                texts = [m[2] for m in merged]
                boxes = [m[3] for m in merged]
                source = "ocr_img" if res["kind"] == "img" else "ocr"
                ocr_used = True
                degraded = True
                ocr_pages += 1
                if source == "ocr_img":
                    ocr_img_pages += 1
                if low_yield:
                    # 防"OCR 跑了但只读回页码"这类静默垃圾（旧实现无感知）
                    warnings.append(
                        f"第 {i} 页整页 OCR 产出过少（"
                        f"{len(chr(10).join(texts).strip())} 字），页内有大图，内容可能未识别"
                    )
            else:
                warnings.append(f"第 {i} 页 OCR 识别失败：{res['error']}")
                degraded = True
        if item["tables"]:
            table_boxes[i] = item["tables"]
        pages.append(ExtractedPage(
            page_no=i,
            text="\n".join(texts),
            width=item["width"],
            height=item["height"],
            has_text_layer=item["has_layer"],
            source=source,
            line_boxes=boxes,
        ))

    if ocr_state.get("tripped"):
        warnings.append(
            f"远程 OCR 连续失败 {config.ocr_max_failures()} 次，"
            "本文档部分页改用本地引擎或跳过"
        )

    if ocr_pages or ocr_skipped_pages:
        warnings.append(
            f"OCR 汇总：识别 {ocr_pages} 页（嵌入图原图 {ocr_img_pages} 页）"
            + (f"，超限跳过 {ocr_skipped_pages} 页" if ocr_skipped_pages else "")
        )

    # OCR 主动关闭（用户指令：扫描件只打标签）时，纯扫描件不再整本拒绝——
    # 保留页面结构/标签供"读取存疑"语义使用；仅在 OCR 应开而不可用时才拒绝。
    if (total_chars == 0 and no_text_pages == layout["page_count"]
            and layout["page_count"] > 0 and config.ocr_enabled()):
        raise DocumentRejectedError(
            config.REJECT_NO_TEXT_LAYER,
            "PDF 无文字层（疑似扫描件）。请配置 OCR 引擎"
            "（BID_EVAL_OCR_ENGINE=remote_paddle + 可达的 PADDLE_OCR_URL，"
            "或本地 pip install rapidocr-onnxruntime）或提供数字版文件。",
        )

    return ExtractedDocument(
        pages=pages,
        engine="pymupdf+ocr" if ocr_used else "pymupdf",
        warnings=warnings,
        table_boxes=table_boxes,
        degraded=degraded,
    )
