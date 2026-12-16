"""提取金标准集的结构与真实性校验(Issue #49 / 设计 v2.2 §8 块1)。

这些断言**不依赖** `app/extraction`(尚未建)——本票只交付语料本身。校验目标:
  1. manifest 模式完整(version/provenance/groups/counts/cases);
  2. 五组下限 + 总量 30–50 达标;
  3. 每个用例文件真实存在、大小一致、扩展名与声明一致;
  4. real_type/real_magic **未与字节漂移**(现读首 8 字节重嗅);
  5. 三态/错误契约形状合法(ok|degraded|no_text / UnsupportedFormat|CorruptedSource);
  6. 假扩展名/损坏件的"前提"自洽(声明≠真实、空/图/OLE→对应错误);
  7. §2.1 碎空格技能命中翻转在真实旧提取器 + 真实闸门下**仍可复现**
     (复用 tools/repro_flip.verify_case,把一次性手工核验升级为 CI 断言);
  8. PII 政策在结构层钉死(provenance 声明不读 uploads;语料不含真件指纹)。
"""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path
from typing import Any, Dict, List

import pytest

BACKEND = Path(__file__).resolve().parents[1]
CASES_DIR = BACKEND / "evals" / "extraction_cases"
MANIFEST_PATH = CASES_DIR / "extraction_cases.json"
REPRO_FLIP = CASES_DIR / "tools" / "repro_flip.py"

VALID_QUALITY = {"ok", "degraded", "no_text"}
VALID_ERROR = {"UnsupportedFormat", "CorruptedSource"}
# worst 序:聚合质量取页级最差(设计 §4「聚合取最差」)
_QUALITY_RANK = {"ok": 0, "degraded": 1, "no_text": 2}
# 真件 PII 指纹(audit §2.1 的两份 uploads 样本),任何一条出现即违规
_PII_TOKENS = ["何才", "合肥工业", "18551785831", "2321017398", "仙鹤茗", "陈思远", "202303"]


def _load_manifest() -> Dict[str, Any]:
    data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _repro_flip() -> Any:
    spec = importlib.util.spec_from_file_location("repro_flip", REPRO_FLIP)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def manifest() -> Dict[str, Any]:
    assert MANIFEST_PATH.exists(), f"金标准集 manifest 缺失: {MANIFEST_PATH}"
    return _load_manifest()


@pytest.fixture(scope="module")
def cases(manifest: Dict[str, Any]) -> List[Dict[str, Any]]:
    data = manifest["cases"]
    assert isinstance(data, list)
    return data


def _sniff(b: bytes) -> str:
    """镜像 build_cases.sniff_bytes 的首层魔数判定(设计 §4)。"""
    if len(b) == 0:
        return "empty"
    if b[:4] == b"%PDF":
        return "pdf"
    if b[:8].hex() == "d0cf11e0a1b11ae1":
        return "ole_doc"
    if b[:4] == b"PK\x03\x04":
        return "zip"
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image_png"
    if b[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return "text_utf16"
    return "text"


# ---------------------------------------------------------------------------
# 1. manifest 模式
# ---------------------------------------------------------------------------

def test_manifest_schema(manifest: Dict[str, Any]) -> None:
    assert manifest["version"] == 1
    assert manifest["name"] == "extraction_cases"
    assert manifest.get("description"), "缺 description"
    assert manifest["spec_ref"]["issue"] == "#49"
    prov = manifest["provenance"]
    assert "ResumeCollection" in prov["resume_source"]
    assert prov["pii_policy"], "缺 PII 政策声明"
    assert "uploads" in prov["pii_policy"], "pii_policy 应显式声明不读 uploads"
    assert isinstance(manifest["cases"], list) and manifest["cases"]


def test_every_case_has_required_fields(cases: List[Dict[str, Any]]) -> None:
    ids = set()
    for c in cases:
        for key in ("id", "group", "name", "file", "declared_ext", "expected", "basis", "real_type", "size_bytes"):
            assert key in c, f"{c.get('id', '?')} 缺字段 {key}"
        assert c["id"].startswith("ex_"), f"id 前缀应为 ex_: {c['id']}"
        assert c["id"] not in ids, f"id 重复: {c['id']}"
        ids.add(c["id"])


# ---------------------------------------------------------------------------
# 2. 分组下限 + 总量
# ---------------------------------------------------------------------------

def test_group_floors_and_total(manifest: Dict[str, Any], cases: List[Dict[str, Any]]) -> None:
    by_group: Dict[str, int] = {}
    for c in cases:
        by_group[c["group"]] = by_group.get(c["group"], 0) + 1

    assert set(manifest["groups"]) == set(by_group), "manifest.groups 与实际分组不符"
    for gname, gmeta in manifest["groups"].items():
        floor = gmeta["floor"]
        assert by_group[gname] >= floor, f"{gname} 件数 {by_group[gname]} < 下限 {floor}"

    total = len(cases)
    assert 30 <= total <= 50, f"金标准集总量 {total} 不在 30–50"
    assert manifest["counts"]["total"] == total
    assert manifest["counts"]["by_group"] == by_group


# ---------------------------------------------------------------------------
# 3. 文件真实存在 / 大小 / 扩展名一致
# ---------------------------------------------------------------------------

def test_files_exist_size_and_ext(cases: List[Dict[str, Any]]) -> None:
    for c in cases:
        fpath = CASES_DIR / c["file"]
        assert fpath.exists(), f"用例文件缺失: {c['file']}"
        size = fpath.stat().st_size
        assert size == c["size_bytes"], f"{c['id']} 磁盘大小 {size} ≠ manifest {c['size_bytes']}"
        assert fpath.suffix == c["declared_ext"], (
            f"{c['id']} 磁盘后缀 {fpath.suffix} ≠ declared_ext {c['declared_ext']}"
        )


# ---------------------------------------------------------------------------
# 4. real_type / real_magic 未漂移
# ---------------------------------------------------------------------------

def test_real_type_not_stale(cases: List[Dict[str, Any]]) -> None:
    for c in cases:
        raw = (CASES_DIR / c["file"]).read_bytes()
        # real_magic = 首 8 字节十六进制(空文件为空串)
        assert raw[:8].hex().startswith(c["real_magic"]), (
            f"{c['id']} real_magic={c['real_magic']} 与字节 {raw[:8].hex()} 漂移"
        )
        assert _sniff(raw) == c["real_type"], (
            f"{c['id']} real_type={c['real_type']} 与现读嗅探 {_sniff(raw)} 漂移"
        )


# ---------------------------------------------------------------------------
# 5. 三态 / 错误契约形状
# ---------------------------------------------------------------------------

def test_expected_contract_shape(cases: List[Dict[str, Any]]) -> None:
    for c in cases:
        exp = c["expected"]
        assert exp["outcome"] in {"quality", "error"}, f"{c['id']} outcome 非法: {exp['outcome']}"
        if exp["outcome"] == "error":
            assert exp.get("error") in VALID_ERROR, f"{c['id']} error 类非法: {exp.get('error')}"
            assert exp.get("message"), f"{c['id']} 错误用例缺 message"
        else:
            assert exp["quality"] in VALID_QUALITY, f"{c['id']} quality 非法: {exp['quality']}"
            pages = exp.get("pages") or []
            assert pages, f"{c['id']} quality 用例缺 pages"
            for p in pages:
                assert p["quality"] in VALID_QUALITY, f"{c['id']} 页态非法: {p['quality']}"
            # 聚合取最差(设计 §4)
            worst = max((p["quality"] for p in pages), key=lambda q: _QUALITY_RANK[q])
            assert exp["quality"] == worst, (
                f"{c['id']} 聚合质量 {exp['quality']} ≠ 页级最差 {worst}"
            )


# ---------------------------------------------------------------------------
# 6. 假扩展名 / 损坏件"前提"自洽(结构层交叉校验,不需新包)
# ---------------------------------------------------------------------------

def test_bad_case_premises(cases: List[Dict[str, Any]]) -> None:
    by_id = {c["id"]: c for c in cases}

    def exp(c: Dict[str, Any]) -> Any:
        return c["expected"]

    # 声明扩展名对应的"名义类型"与真实嗅探类型不同 = 假扩展名前提成立
    nominal_by_ext = {".pdf": "pdf", ".txt": "text", ".doc": "ole_doc", ".docx": "zip"}
    for cid in ("ex_g5_fake_pdf_is_png_003", "ex_g5_fake_txt_is_pdf_004",
                "ex_g5_fake_doc_is_docx_002", "ex_g5_garbage_as_docx_006"):
        c = by_id[cid]
        nominal = nominal_by_ext[c["declared_ext"]]
        assert nominal != c["real_type"], (
            f"{cid} 名义类型 {nominal} 与 real_type {c['real_type']} 一致,假扩展名前提不成立"
        )

    # 空文件 → CorruptedSource(类型声明是 pdf,非 UnsupportedFormat)
    assert exp(by_id["ex_g5_empty_pdf_007"])["error"] == "CorruptedSource"
    # PNG 伪装 pdf:无 OCR → UnsupportedFormat
    fake_png = by_id["ex_g5_fake_pdf_is_png_003"]
    assert fake_png["real_type"] == "image_png" and exp(fake_png)["error"] == "UnsupportedFormat"
    # 真 OLE .doc:首期 → UnsupportedFormat + 收紧文案
    real_doc = by_id["ex_g5_real_doc_unsupported_001"]
    assert real_doc["real_type"] == "ole_doc" and exp(real_doc)["error"] == "UnsupportedFormat"
    assert ".doc" in exp(real_doc)["message"] or "docx" in exp(real_doc)["message"]
    # 截断/坏头 PDF:声明 pdf 但解析失败 → CorruptedSource
    for cid in ("ex_g5_truncated_pdf_005", "ex_g5_fake_header_pdf_008"):
        c = by_id[cid]
        assert c["real_type"] == "pdf" and exp(c)["error"] == "CorruptedSource"
    # 假 .doc 实为 zip docx、假 .txt 实为 pdf → sniff 纠偏后质量用例可读
    assert exp(by_id["ex_g5_fake_doc_is_docx_002"])["outcome"] == "quality"
    assert exp(by_id["ex_g5_fake_txt_is_pdf_004"])["outcome"] == "quality"


def test_scan_group_is_no_text(cases: List[Dict[str, Any]]) -> None:
    scan = [c for c in cases if c["group"] == "scan"]
    assert len(scan) >= manifest_fixture_floor_scan()
    for c in scan:
        assert c["expected"]["outcome"] == "quality"
        assert c["expected"]["quality"] == "no_text", f"{c['id']} 扫描件应判 no_text"


def manifest_fixture_floor_scan() -> int:
    return int(_load_manifest()["groups"]["scan"]["floor"])


# ---------------------------------------------------------------------------
# 7. §2.1 碎空格技能命中翻转 —— 真实可复现(CI 化)
# ---------------------------------------------------------------------------

def test_flip_reproduces_against_real_extractor(cases: List[Dict[str, Any]]) -> None:
    # 带 flip_evidence 的件分两类:tag=flip 的 §2.1 翻转件,与折叠对照件(证明折叠不改判定)。
    flip = [c for c in cases if c.get("flip_evidence")]
    assert flip, "金标准集应至少含一个碎空格翻转/对照用例(§2.1)"
    repro = _repro_flip()
    designated = [c for c in flip if repro.is_flip_case(c)]
    assert designated, "至少一个 tag=flip 的 §2.1 翻转件(如 ex_g1_bigdata_frag_001)"

    for c in flip:
        problems = repro.verify_case(c)
        assert not problems, f"{c['id']} 核验失败:\n  " + "\n  ".join(problems)

    # headline:§2.1 翻转件确实在真实旧提取器 + 真实闸门下出现 False→True
    for c in designated:
        assert repro.flip_skills(c), f"{c['id']} flip_evidence 应含 old=False→normalized=True 的真翻转"


def test_fold_cjk_idempotent_on_fragmented() -> None:
    repro = _repro_flip()
    frag = "求 职 意 向:大 数 据 开 发"
    folded = repro.fold_cjk(frag)
    assert "大数据开发" in folded
    assert "大 数 据" not in folded
    # 不动点:再折一次不变
    assert repro.fold_cjk(folded) == folded
    # 拉丁字母/数字与单侧 CJK 不受影响
    assert repro.fold_cjk("Spark Flink 3 年") == "Spark Flink 3 年"


# ---------------------------------------------------------------------------
# 8. PII 结构层守卫
# ---------------------------------------------------------------------------

def test_pii_guard(cases: List[Dict[str, Any]]) -> None:
    # manifest 全文与所有用例原始字节都不应含真件指纹
    blob = MANIFEST_PATH.read_text(encoding="utf-8")
    for c in cases:
        raw = (CASES_DIR / c["file"]).read_bytes()
        for tok in _PII_TOKENS:
            assert tok not in blob, f"manifest 含真件指纹 {tok}"
            assert tok.encode("utf-8") not in raw, f"{c['id']} 原始字节含真件指纹 {tok}"
    # 生成器不读 uploads 目录(只能自造或读 ResumeCollection)
    src = (CASES_DIR / "tools" / "build_cases.py").read_text(encoding="utf-8")
    assert not re.search(r"(open|Path|read_bytes|copy)[^\n]*uploads/", src), (
        "build_cases.py 不应从 backend/uploads 读取真件"
    )
