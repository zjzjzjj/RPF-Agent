"""出网控制：白名单 + 限速 + 磁盘缓存 + 熔断。

复用 paddle_client 的成熟模式（成功永久缓存/失败短 TTL 探针、并发槽、连续
失败熔断），但对机构站点更保守：默认**白名单为空=不出网**，必须在
BID_EVAL_CERT_VERIFY_HOSTS 显式列出机构域名才启用自动查询。
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from app import config

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
_LAST_CALL: dict[str, float] = {}          # host → 上次请求时刻（限速）
_CONSECUTIVE_FAILURES: dict[str, int] = {}  # host → 连续失败次数
_CIRCUIT_OPEN_UNTIL: dict[str, float] = {}  # host → 熔断解除时刻

FAILURES_TRIP = 3          # 连续 3 次失败熔断
CIRCUIT_COOLDOWN_S = 600.0  # 熔断 10 分钟
TIMEOUT_S = 30


def reset_state() -> None:
    """清空限速/熔断状态（测试与长期运行重置用，同 paddle_client 先例）。"""
    with _LOCK:
        _LAST_CALL.clear()
        _CONSECUTIVE_FAILURES.clear()
        _CIRCUIT_OPEN_UNTIL.clear()


def host_allowed(host: str) -> bool:
    host = host.strip().lower()
    return bool(host) and host in config.cert_verify_hosts()


def _cache_path(cache_dir: Path, key: str) -> Path:
    return cache_dir / f"{hashlib.sha256(key.encode('utf-8')).hexdigest()[:24]}.json"


def _cache_get(cache_dir: Path, key: str) -> dict | None:
    path = _cache_path(cache_dir, key)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 —— 坏缓存当未命中
        return None


def _cache_put(cache_dir: Path, key: str, value: dict) -> None:
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        _cache_path(cache_dir, key).write_text(
            json.dumps(value, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        logger.warning("cert_verify cache write failed for %s", key)


def _throttle(host: str) -> None:
    gap = config.cert_verify_rate_s()
    with _LOCK:
        last = _LAST_CALL.get(host, 0.0)
        wait = gap - (time.monotonic() - last)
        _LAST_CALL[host] = time.monotonic()
    if wait > 0:
        time.sleep(wait)


def _note_failure(host: str) -> None:
    with _LOCK:
        n = _CONSECUTIVE_FAILURES.get(host, 0) + 1
        _CONSECUTIVE_FAILURES[host] = n
        if n >= FAILURES_TRIP:
            _CIRCUIT_OPEN_UNTIL[host] = time.monotonic() + CIRCUIT_COOLDOWN_S
            logger.warning("cert_verify circuit OPEN for %s（连续 %d 次失败，冷却 %.0fs）",
                           host, n, CIRCUIT_COOLDOWN_S)


def _note_success(host: str) -> None:
    with _LOCK:
        _CONSECUTIVE_FAILURES[host] = 0


def circuit_open(host: str) -> bool:
    with _LOCK:
        until = _CIRCUIT_OPEN_UNTIL.get(host)
    return until is not None and time.monotonic() < until


def fetch_json(host: str, url: str, *, method: str = "GET",
               data: bytes | None = None, headers: dict | None = None,
               cache_key: str | None = None, cache_dir: Path | None = None,
               use_cache: bool = True) -> dict:
    """受控 HTTP 请求。返回 {"ok": bool, "status": int, "body": str, "cached": bool,
    "error": str|None}。所有失败都走返回值不抛——调用方降级 unknown。

    - 白名单：host 不在 BID_EVAL_CERT_VERIFY_HOSTS → ok=False, error=host_not_allowed
    - 熔断：连续失败 ≥3 → 冷却 10 分钟内不发请求
    - 缓存：同 cache_key 直接命中（机构查询结果按编号缓存，评标场景天然幂等）
    """
    host = host.strip().lower()
    result = {"ok": False, "status": 0, "body": "", "cached": False, "error": None}

    if not host_allowed(host):
        result["error"] = "host_not_allowed"
        return result
    if circuit_open(host):
        result["error"] = "circuit_open"
        return result
    if use_cache and cache_key and cache_dir is not None:
        cached = _cache_get(cache_dir, cache_key)
        if cached is not None:
            cached["cached"] = True
            return cached

    _throttle(host)
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"User-Agent": "Mozilla/5.0 (compatible; RPF-Agent-CertVerify/1.0)",
                                          **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            body = resp.read().decode("utf-8", "replace")
            result.update(ok=True, status=resp.status, body=body)
            _note_success(host)
    except urllib.error.HTTPError as exc:
        result.update(status=exc.code, error=f"http_{exc.code}")
        _note_failure(host)
    except Exception as exc:  # noqa: BLE001 —— 网络失败不抛，降级
        result.update(error=str(exc)[:200] or "network_error")
        _note_failure(host)

    if result["ok"] and use_cache and cache_key and cache_dir is not None:
        _cache_put(cache_dir, cache_key, result)
    return result
