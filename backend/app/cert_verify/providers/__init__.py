"""机构查询 Provider 注册表。

新增机构 = providers/<slug>.py 里实现 CertVerifyProvider 并调 register(provider)。
"""
from __future__ import annotations

from app.cert_verify.providers.base import (  # noqa: F401
    CertVerifyProvider,
    CertVerifyRequest,
    CertVerifyResult,
)

_REGISTRY: dict[str, CertVerifyProvider] = {}


def register(provider: CertVerifyProvider) -> None:
    _REGISTRY[provider.slug] = provider


def get(slug: str) -> CertVerifyProvider | None:
    return _REGISTRY.get(slug)


def all_providers() -> list[CertVerifyProvider]:
    _load_builtin()
    return list(_REGISTRY.values())


_BUILTIN_LOADED = False


def _load_builtin() -> None:
    """内置适配器（import 即注册）。新增机构在这里追加 import。"""
    global _BUILTIN_LOADED
    if _BUILTIN_LOADED:
        return
    _BUILTIN_LOADED = True
    from app.cert_verify.providers import btcc  # noqa: F401  (register BtccProvider)
    from app.cert_verify.providers import uicc  # noqa: F401  (register UiccProvider)
