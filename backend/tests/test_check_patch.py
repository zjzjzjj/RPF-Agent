"""check 参数补丁接口（PATCH /rules/criteria/{id}/checks）。

背景（2026-12-18 测试10 run23）：编译期模型给半截 params——per_missing 给了、
per_negative 没给，check_infer 的确定性补全在 engine 已填时整段跳过，
引擎对缺失系数按 0 执行（负偏离不扣分）。此前无 HTTP 写入口可修。

验证：键级合并（补全语义）、缺行补建、审计留痕、非草稿 409、空理由/非法 on_fail 422。
"""
from __future__ import annotations

import sqlite3

from .conftest import samples_dir  # noqa: F401
from .test_template_instantiate import _instantiate


def _perf_criterion(client, package_id: int) -> dict:  # noqa: ANN001
    pkg = client.get(f"/api/rules/packages/{package_id}").json()
    return next(c for c in pkg["criteria"] if c["name"] == "同类项目业绩")


def test_patch_checks_merges_params(client, app_env) -> None:  # noqa: ANN001
    pid = client.post("/api/projects", json={"name": "check参数补丁演示"}).json()["id"]
    package_id = _instantiate(client, pid)
    crit = _perf_criterion(client, package_id)
    assert crit["checks"], crit
    old_params = crit["checks"][0]["params"]
    assert old_params.get("per_item") == 2
    assert "per_negative" not in old_params

    # 键级合并：patch 键覆盖/新增，未提及键保留
    r = client.patch(
        f"/api/rules/criteria/{crit['id']}/checks",
        json={
            "params": {"per_negative": "1", "per_item": "3"},
            "reason": "补 per_negative（负偏离扣分系数）并修正 per_item",
        },
    )
    assert r.status_code == 200, r.text

    pkg = client.get(f"/api/rules/packages/{package_id}").json()
    got = next(c for c in pkg["criteria"] if c["id"] == crit["id"])
    params = got["checks"][0]["params"]
    assert params["per_negative"] == "1"
    assert params["per_item"] == "3"          # 覆盖
    assert params["max_items"] == 5           # 未提及键保留
    assert params["min_amount_yuan"] == 800000
    assert got["status"] == "verified"


def test_patch_checks_updates_type_and_on_fail(client, app_env) -> None:  # noqa: ANN001
    pid = client.post("/api/projects", json={"name": "check类型补丁"}).json()["id"]
    package_id = _instantiate(client, pid)
    crit = _perf_criterion(client, package_id)

    r = client.patch(
        f"/api/rules/criteria/{crit['id']}/checks",
        json={"check_type": "human_only", "on_fail": "pass", "reason": "改为人工判定口径"},
    )
    assert r.status_code == 200, r.text
    got = next(c for c in client.get(f"/api/rules/packages/{package_id}").json()["criteria"]
               if c["id"] == crit["id"])
    assert got["checks"][0]["check_type"] == "human_only"
    assert got["checks"][0]["on_fail"] == "pass"
    # 只改类型不动 params
    assert got["checks"][0]["params"].get("per_item") == 2


def test_patch_checks_creates_missing_row(client, app_env) -> None:  # noqa: ANN001
    pid = client.post("/api/projects", json={"name": "check缺行补建"}).json()["id"]
    package_id = _instantiate(client, pid)
    pkg = client.get(f"/api/rules/packages/{package_id}").json()
    # 找一条没有 check 行的准则（模板判据可能整行缺 check）
    target = next((c for c in pkg["criteria"] if not c.get("checks")), None)
    if target is None:
        # 模板全部带 check：直接造缺行场景——新增准则本就无 check
        created = client.post(
            f"/api/rules/packages/{package_id}/criteria",
            json={"category": "technical", "name": "新增计分项", "score_type": "count",
                  "max_score": 2, "reason": "演示缺行补建"},
        )
        assert created.status_code == 200, created.text
        target = created.json()

    r = client.patch(
        f"/api/rules/criteria/{target['id']}/checks",
        json={"check_type": "count_at_least",
              "params": {"engine": "deviation_deduct_table", "per_missing": "2",
                         "per_negative": "1", "_objective_form": "deduct"},
              "reason": "缺行补建：偏离表逐条扣分参数一次给全"},
    )
    assert r.status_code == 200, r.text
    got = next(c for c in client.get(f"/api/rules/packages/{package_id}").json()["criteria"]
               if c["id"] == target["id"])
    assert got["checks"][0]["check_type"] == "count_at_least"
    assert got["checks"][0]["params"]["per_negative"] == "1"


def test_patch_checks_validation_and_guard(client, app_env) -> None:  # noqa: ANN001
    pid = client.post("/api/projects", json={"name": "check补丁护栏"}).json()["id"]
    package_id = _instantiate(client, pid)
    crit = _perf_criterion(client, package_id)

    r = client.patch(f"/api/rules/criteria/{crit['id']}/checks",
                     json={"params": {"per_negative": "1"}, "reason": "  "})
    assert r.status_code == 422, r.text

    r = client.patch(f"/api/rules/criteria/{crit['id']}/checks",
                     json={"on_fail": "not_a_value", "reason": "非法 on_fail"})
    assert r.status_code == 422, r.text

    r = client.patch(f"/api/rules/criteria/999999/checks",
                     json={"params": {"a": 1}, "reason": "不存在的准则"})
    assert r.status_code == 404, r.text

    # 冻结后 409（confirm 前先走签批/采纳，同 test_accept_all 的门禁）
    assert client.post(f"/api/rules/packages/{package_id}/signoff-all",
                       json={"reason": "演示启用模板判据"}).status_code == 200
    assert client.post(f"/api/rules/packages/{package_id}/accept-all",
                       json={"reason": "演示批量采纳"}).status_code == 200
    assert client.post(f"/api/rules/packages/{package_id}/confirm").status_code == 200
    assert client.post(f"/api/rules/packages/{package_id}/freeze").status_code == 200
    r = client.patch(f"/api/rules/criteria/{crit['id']}/checks",
                     json={"params": {"per_negative": "1"}, "reason": "冻结后改"})
    assert r.status_code == 409, r.text


def test_patch_checks_audit_trace(client, app_env, tmp_path) -> None:  # noqa: ANN001
    pid = client.post("/api/projects", json={"name": "check补丁留痕"}).json()["id"]
    package_id = _instantiate(client, pid)
    crit = _perf_criterion(client, package_id)

    r = client.patch(
        f"/api/rules/criteria/{crit['id']}/checks",
        json={"params": {"per_negative": "1"}, "reason": "补负偏离扣分系数"},
    )
    assert r.status_code == 200, r.text

    db_path = app_env / "test.db"
    con = sqlite3.connect(str(db_path))
    try:
        rows = con.execute(
            "SELECT action, actor, reason, old_value_json, new_value_json FROM review_records "
            "WHERE subject_type='criterion' AND subject_id=? AND action='set_checks'",
            (str(crit["id"]),),
        ).fetchall()
    finally:
        con.close()
    assert rows, "ReviewRecord 未留痕"
    action, actor, reason, old_j, new_j = rows[-1]
    assert action == "set_checks"
    assert "per_negative" in new_j
    assert "补负偏离扣分系数" in reason
