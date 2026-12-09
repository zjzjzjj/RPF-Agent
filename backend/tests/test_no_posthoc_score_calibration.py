# -*- coding: utf-8 -*-
"""评分后校准层已彻底移除（2026-12-09 用户拍板）。

原先有三层会在分数落库之后改写 final_score：

1. 跨项目偏差（`calibrate_objective_scores` + `data/calibration/multi_project_bias.json`）
   —— 偏差表由 `scripts/build_multi_project_dataset.py` 读取测试1-12 的人工答案
   （`测试N.json` 的 `manual.items`）构建，对同一细则下所有投标人统一减常数，
   违反「禁止对项目答案拟合」红线（实测测试1 每家 -2.21、测试3 约 -2.2）。
2. 同项横向校准（`calibrate_subjective_scores`）—— 实测格级位移 <=0.06，
   几乎空操作，但会覆写 ai_suggested_score 污染审计。
3. 确定性行守卫（`_is_deterministic_row`）—— 只为前两层存在，一并移除。

这三层都违反「final_score 只有确定性引擎/人工确认/人工改分三处能写」不变式。
本文件用禁词扫描锁死它们不被重新引入。
"""
from __future__ import annotations

from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
REPO = BACKEND.parent
APP = BACKEND / "app"

# 评分后改写 final_score 的层，禁止再出现的标识符与审计键
FORBIDDEN_SYMBOLS = (
    "calibrate_objective_scores",
    "calibrate_subjective_scores",
    "multi_project_bias_enabled",
    "multi_project_bias_profile",
    "subjective_relative_calibration_enabled",
    # 第三层（2026-12-09 一并移除）：data/calibration/default.json 的
    # subjective_models，ridge 拟合自 run175-177，套在主观分子项合计上
    "_calibrate_subjective_total",
    "_legacy_subjective_calibration",
    "_subjective_calibration_features",
    "_model_maxima_match",
)
FORBIDDEN_AUDIT_KEYS = (
    "multi_project_bias",
    "subjective_relative_calibration",
    "subjective_models",
)
FORBIDDEN_FILES = (
    REPO / "data" / "calibration" / "multi_project_bias.json",
    REPO / "scripts" / "build_multi_project_dataset.py",
)


def _app_sources():
    for path in sorted(APP.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        yield path


def _all_app_text() -> str:
    return "\n".join(
        path.read_text(encoding="utf-8") for path in _app_sources()
    )


def test_config_exposes_no_calibration_switches():
    from app import config

    for name in FORBIDDEN_SYMBOLS:
        assert not hasattr(config, name), f"config 仍暴露校准开关 {name}"


def test_scoring_service_exposes_no_calibration_entrypoints():
    from app.services import automatic_scoring_service as svc

    for name in FORBIDDEN_SYMBOLS:
        assert not hasattr(svc, name), f"automatic_scoring_service 仍暴露 {name}"
    # 守卫只为校准层存在，随层一并移除
    assert not hasattr(svc, "_is_deterministic_row")


def test_no_calibration_symbols_anywhere_in_app():
    text = _all_app_text()
    for name in FORBIDDEN_SYMBOLS:
        assert name not in text, f"app 源码仍引用已删除的校准符号 {name}"


def test_no_calibration_audit_keys_anywhere_in_app():
    text = _all_app_text()
    for key in FORBIDDEN_AUDIT_KEYS:
        assert f'"{key}"' not in text and f"'{key}'" not in text, (
            f"app 源码仍写入校准审计键 {key}"
        )


def test_calibration_artifacts_are_gone():
    for path in FORBIDDEN_FILES:
        assert not path.exists(), f"拟合产物仍在仓库：{path}"


def test_shipped_scale_profile_has_no_fitted_models():
    """随包发布的 data/calibration/default.json 只留评分标尺文本，不带拟合系数。"""
    import json

    path = REPO / "data" / "calibration" / "default.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "subjective_models" not in data, "default.json 仍带 ridge 拟合模型"
    assert set(data) <= {"version", "scale_text"}
    # scale_text 是纯文字评分标尺（0/25/50/75/100% 档位描述），注入 prompt 用
    assert data.get("scale_text"), "scale_text 是合法的评分标尺文本，应保留"


def test_multi_project_bias_env_is_ignored():
    """即使有人把旧开关配回 1，也不得有任何效果。"""
    from app.services import automatic_scoring_service as svc

    import pytest

    for env_name in ("BID_EVAL_MULTI_PROJECT_BIAS",
                     "BID_EVAL_SUBJECTIVE_RELATIVE_CALIBRATION"):
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv(env_name, "1")
            for attr in ("calibrate_objective_scores", "calibrate_subjective_scores"):
                assert not hasattr(svc, attr), (
                    f"{env_name}=1 时 {attr} 被重新引入"
                )
