"""项目包 RAR 导入：魔数分派、结构识别、安全边界与错误码。

fixture 由 WinRAR Rar.exe 生成（backend/tests/fixtures/rar/，一次性生成后入库）：
- standard.rar  标准结构（招标/+投标/公司甲、乙/，中文名，m5 压缩）
- wrapped.rar   资源管理器「压缩父文件夹」形态（多一层 包装根/）
- encrypted.rar 头加密（-hp）——连条目名都加密，infolist 静默为空

解压需外部后端（unrar/unar/7z/bsdtar 之一）；本机走 WinRAR UnRAR.exe
（zip_intake._windows_rar_tools 探测），CI/无工具环境跳过解压类用例。
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from app.errors import ImportBundleError, RarUnsupported
from app.ingest.zip_intake import (
    _ensure_rar_tool,
    extract_bundle,
    peek_zip,
    plan_from_names,
)

FIXTURES = Path(__file__).parent / "fixtures" / "rar"


def _rar_tool_available() -> bool:
    try:
        _ensure_rar_tool()
        return True
    except RarUnsupported:
        return False


needs_rar_tool = pytest.mark.skipif(
    not _rar_tool_available(), reason="无 RAR 解压后端（unrar/unar/7z/bsdtar）"
)


# ---- 预检（纯 Python 头解析，不依赖解压工具的结构部分由 plan_from_names 覆盖） ----


def test_peek_standard_layout() -> None:
    plan = peek_zip(FIXTURES / "standard.rar")
    assert [c[0] for c in plan.companies] == ["公司乙", "公司甲"]
    # 主招标文件：文件名含「招标」优先
    assert plan.tender_files[0] == ("项目(招标文件).pdf", True)
    assert ("评审材料.pdf", False) in plan.tender_files
    assert plan.wrapper_stripped is False


def test_peek_wrapper_root_stripped() -> None:
    plan = peek_zip(FIXTURES / "wrapped.rar")
    assert plan.wrapper_stripped is True
    assert plan.tender_root == "包装根/招标"
    assert plan.bid_root == "包装根/投标"
    assert [c[0] for c in plan.companies] == ["公司乙", "公司甲"]


def test_encrypted_rar_rejected_with_actionable_message() -> None:
    """头加密（-hp）：infolist 静默为空，须按 needs_password 给可操作提示。"""
    with pytest.raises(RarUnsupported) as e:
        peek_zip(FIXTURES / "encrypted.rar")
    assert e.value.code == "RAR_UNSUPPORTED"
    assert "加密" in e.value.message


def test_garbage_named_rar_reports_zip_invalid() -> None:
    bad = Path(__file__).parent / "_tmp_bad.rar"
    bad.write_bytes(b"not an archive at all")
    try:
        with pytest.raises(ImportBundleError) as e:
            peek_zip(bad)
        assert e.value.code == "ZIP_INVALID"
    finally:
        bad.unlink(missing_ok=True)


def test_magic_dispatch_beats_extension(tmp_path: Path) -> None:
    """`.zip` 后缀装 RAR 内容照样按魔数走 rar 分派（不信任扩展名）。"""
    disguised = tmp_path / "disguised.zip"
    shutil.copy(FIXTURES / "standard.rar", disguised)
    plan = peek_zip(disguised)
    assert [c[0] for c in plan.companies] == ["公司乙", "公司甲"]


def test_zip_still_routes_to_zip_branch(tmp_path: Path) -> None:
    """回归：真 zip 不受 rar 分派影响（缺失投标目录仍报 ZIP_MISSING_BID_DIR）。"""
    import zipfile

    zp = tmp_path / "only_tender.zip"
    with zipfile.ZipFile(zp, "w") as zf:
        zf.writestr("招标/项目(招标文件).pdf", "%PDF-1.4 x")
    with pytest.raises(ImportBundleError) as e:
        peek_zip(zp)
    assert e.value.code == "ZIP_MISSING_BID_DIR"


# ---- 结构错误码（与 zip 分支共用 plan_from_names，口径一致） ----


def test_rar_missing_tender_dir(tmp_path: Path) -> None:
    import subprocess

    src = tmp_path / "src"
    (src / "投标" / "公司甲").mkdir(parents=True)
    (src / "投标" / "公司甲" / "开标一览表.pdf").write_bytes(b"%PDF-1.4 x")
    out = tmp_path / "p.rar"
    r = subprocess.run(
        [r"C:\Program Files\WinRAR\Rar.exe", "a", "-idq", "-ep1", str(out), "投标"],
        cwd=src,
        capture_output=True,
    )
    if r.returncode != 0 or not out.exists():
        pytest.skip("本机无 WinRAR，无法生成缺目录 fixture")
    with pytest.raises(ImportBundleError) as e:
        peek_zip(out)
    assert e.value.code == "ZIP_MISSING_TENDER_DIR"


# ---- 解压（需外部工具） ----


@needs_rar_tool
def test_extract_standard_layout(tmp_path: Path) -> None:
    layout = extract_bundle(FIXTURES / "standard.rar", tmp_path / "out")
    assert layout.wrapper_stripped is False
    primary = [t for t in layout.tender_files if t.is_primary]
    assert len(primary) == 1
    assert "招标文件" in primary[0].path.name
    assert primary[0].path.read_bytes().startswith(b"%PDF-1.4")
    assert {t.path.name for t in layout.tender_files} == {"项目(招标文件).pdf", "评审材料.pdf"}
    assert {c.name for c in layout.companies} == {"公司甲", "公司乙"}
    jia = next(c for c in layout.companies if c.name == "公司甲")
    assert jia.folder.is_dir()
    assert {p.name for p in jia.files} == {"开标一览表.pdf", "投标文件.pdf"}
    # 解压内容非空（走的是真实解压后端，不是空壳落盘）
    assert all(p.stat().st_size > 0 for c in layout.companies for p in c.files)


@needs_rar_tool
def test_extract_wrapper_stripped(tmp_path: Path) -> None:
    layout = extract_bundle(FIXTURES / "wrapped.rar", tmp_path / "out")
    assert layout.wrapper_stripped is True
    assert layout.root == tmp_path / "out" / "包装根"
    assert (layout.root / "招标").is_dir()
    assert layout.companies[0].folder.parent.name == "投标"


@needs_rar_tool
def test_extract_encrypted_rejected(tmp_path: Path) -> None:
    with pytest.raises(RarUnsupported):
        extract_bundle(FIXTURES / "encrypted.rar", tmp_path / "out")


def test_rar_entries_go_through_shared_slip_guard() -> None:
    """rar 分支与 zip 共用 plan_from_names/_entry_parts——`..`/盘符条目同口径拦截。

    （WinRAR 打包时会规范化条目名，造不出真实恶意 rar，故在共享层断言；
    _extract_rar 内部同样调用 _entry_parts，与 zip 分支逐行对应。）
    """
    plan = plan_from_names(
        ["../evil.pdf", "招标/项目(招标文件).pdf", "投标/公司甲/../越级.pdf", "投标/公司甲/ok.pdf"]
    )
    assert any("evil.pdf" in w for w in plan.warnings)
    assert any("越级.pdf" in w for w in plan.warnings)
    # 安全条目正常成plan（evil/越级 不进 companies/tender 列表）
    assert plan.tender_files == [("项目(招标文件).pdf", True)]
    assert [c[0] for c in plan.companies] == ["公司甲"]
    assert plan.companies[0][2] == ["ok.pdf"]
