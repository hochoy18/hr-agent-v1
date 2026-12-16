"""契约冻结自检(Issue #50 T-d / 设计 v2.2 §2 · ADR-0008)。

钉死三块,后续票(M-1a #53、M-2)改动任何一项都应让本文件变红:

  1. **形状**:三个 dataclass 的字段名与顺序、PageQuality 值域、SCHEMA_VERSION=1、
     meta 五字段齐、blocks 默认空(§2 契约原文逐项对账);
  2. **聚合**:页级 → 整体取最差(ok < degraded < no_text),规则实现唯一入口
     ``aggregate_quality``,并与金标准 #49 manifest 逐案对账;
  3. **纯度**:包内不 import ``app.*``、不触 DB/框架(ADR-0008 硬纪律,
     AST 静态扫描佐证,对应票面「可 grep/静态检查佐证」)。
"""
from __future__ import annotations

import ast
import json
import re
from dataclasses import FrozenInstanceError, asdict, fields
from pathlib import Path
from typing import List

import pytest

from app.extraction import (
    SCHEMA_VERSION,
    CorruptedSource,
    ExtractionError,
    ExtractionMeta,
    ExtractionResult,
    PageQuality,
    PageResult,
    UnsupportedFormat,
    aggregate_quality,
)

BACKEND = Path(__file__).resolve().parents[1]
PACKAGE_DIR = BACKEND / "app" / "extraction"
GOLDEN_MANIFEST = BACKEND / "evals" / "extraction_cases" / "extraction_cases.json"


def _page(index: int, quality: PageQuality) -> PageResult:
    return PageResult(
        index=index,
        text="" if quality is PageQuality.NO_TEXT else "正文",
        quality=quality,
        engine="golden",
        chars=0 if quality is PageQuality.NO_TEXT else 2,
        images=0,
    )


def _result(*qualities: PageQuality) -> ExtractionResult:
    pages = [_page(i, q) for i, q in enumerate(qualities)]
    return ExtractionResult.from_pages(text="全文", pages=pages)


# ---------------------------------------------------------------- 形状(§2 逐项)


def test_schema_version_frozen_at_1() -> None:
    assert SCHEMA_VERSION == 1
    assert ExtractionMeta().schema_version == 1


def test_page_quality_value_domain() -> None:
    # 设计 §2:三态枚举 ok / degraded / no_text,值域不多不少
    assert {q.value for q in PageQuality} == {"ok", "degraded", "no_text"}
    # str 混入:与值字符串相等、可 JSON 序列化(§7 varchar 存的就是这三个词)
    assert PageQuality.NO_TEXT == "no_text"
    assert json.dumps(PageQuality.DEGRADED) == '"degraded"'


def test_result_fields_match_design_v22() -> None:
    assert [f.name for f in fields(ExtractionResult)] == [
        "text",
        "pages",
        "quality",
        "blocks",
        "meta",
    ]


def test_page_fields_match_design_v22() -> None:
    assert [f.name for f in fields(PageResult)] == [
        "index",
        "text",
        "quality",
        "engine",
        "chars",
        "images",
    ]


def test_meta_five_fields_default_constructible() -> None:
    # 票面自检项:meta 五字段齐
    assert [f.name for f in fields(ExtractionMeta)] == [
        "schema_version",
        "extraction_version",
        "engine_versions",
        "sniffed_type",
        "warnings",
    ]
    meta = ExtractionMeta()
    assert meta.extraction_version  # 包版本非空,可随结果入库
    assert meta.engine_versions == {}
    assert meta.sniffed_type is None  # 未嗅探=None;提取链路必填(M-1a)
    assert meta.warnings == []


def test_blocks_default_empty_and_reserved() -> None:
    # 票面自检项:blocks 默认空;v1 为结构输出预留,非空构造即拒绝
    assert _result(PageQuality.OK).blocks == []
    with pytest.raises(ValueError, match="恒空"):
        ExtractionResult(
            text="全文",
            pages=[_page(0, PageQuality.OK)],
            quality=PageQuality.OK,
            blocks=[{"type": "paragraph"}],
        )


def test_blocks_guard_unconditional_no_version_bypass() -> None:
    # #50 双轴评审:守卫不依赖自报版本号——旁路(原洞)= blocks 非空+未来版本
    with pytest.raises(ValueError, match="schema_version"):
        ExtractionResult(
            text="全文",
            pages=[_page(0, PageQuality.OK)],
            quality=PageQuality.OK,
            blocks=[{"type": "paragraph"}],
            meta=ExtractionMeta(schema_version=SCHEMA_VERSION + 99),
        )
    # 即便未来 blocks 允许,自报超过冻结版本的 meta 本身在 v1 界内即非法
    with pytest.raises(ValueError, match="回炉"):
        ExtractionResult(
            text="全文",
            pages=[_page(0, PageQuality.OK)],
            quality=PageQuality.OK,
            meta=ExtractionMeta(schema_version=SCHEMA_VERSION + 1),
        )


# ---------------------------------------------------------------- 聚合取最差(§2/§4)


def test_aggregate_worst_case_rules() -> None:
    assert aggregate_quality([_page(0, PageQuality.OK)]) is PageQuality.OK
    assert (
        aggregate_quality([_page(0, PageQuality.OK), _page(1, PageQuality.DEGRADED)])
        is PageQuality.DEGRADED
    )
    assert (
        aggregate_quality(
            [_page(0, PageQuality.NO_TEXT), _page(1, PageQuality.DEGRADED)]
        )
        is PageQuality.NO_TEXT
    )
    # 与页序无关(最差档不因排列改变)
    shuffled = [
        _page(0, PageQuality.NO_TEXT),
        _page(1, PageQuality.OK),
        _page(2, PageQuality.DEGRADED),
    ]
    assert aggregate_quality(shuffled) is PageQuality.NO_TEXT
    assert aggregate_quality(list(reversed(shuffled))) is PageQuality.NO_TEXT


def test_aggregate_empty_pages_is_no_text() -> None:
    # 冻结裁决:无页可聚合 = 没有文本可读,判 no_text 而非 ok
    assert aggregate_quality([]) is PageQuality.NO_TEXT
    assert _result().quality is PageQuality.NO_TEXT


def test_result_quality_consistency_enforced() -> None:
    pages = [_page(0, PageQuality.DEGRADED), _page(1, PageQuality.OK)]
    # 谎报聚合档 → 拒绝构造
    with pytest.raises(ValueError, match="聚合取最差"):
        ExtractionResult(text="全文", pages=pages, quality=PageQuality.OK)
    # from_pages 自动取最差
    assert ExtractionResult.from_pages(text="全文", pages=pages).quality is (
        PageQuality.DEGRADED
    )
    # 值字符串入参转换为枚举(str 混入的容错)
    assert ExtractionResult(text="全文", pages=pages, quality="degraded").quality is (
        PageQuality.DEGRADED
    )


def test_golden_manifest_agreement() -> None:
    """与金标准 #49 逐案对账:聚合规则 + 错误值域,裁判数据即契约测试。"""
    manifest = json.loads(GOLDEN_MANIFEST.read_text(encoding="utf-8"))
    cases: List[dict] = manifest["cases"]
    checked_quality = checked_error = 0
    for case in cases:
        expected = case["expected"]
        if expected["outcome"] == "quality":
            pages = [
                _page(p["index"], PageQuality(p["quality"]))
                for p in expected.get("pages", [])
            ]
            assert aggregate_quality(pages) is PageQuality(expected["quality"]), case["id"]
            checked_quality += 1
        elif expected["outcome"] == "error":
            checked_error += 1
    assert checked_quality >= 10 and checked_error >= 5
    # errors.py 的类名恰为金标准 error 值域,不许多也不许少
    golden_errors = {
        c["expected"]["error"] for c in cases if c["expected"]["outcome"] == "error"
    }
    assert golden_errors == {UnsupportedFormat.__name__, CorruptedSource.__name__}


# ---------------------------------------------------------------- 错误语义分离(§2/§3)


def test_error_hierarchy_and_separation() -> None:
    assert issubclass(UnsupportedFormat, ExtractionError)
    assert issubclass(CorruptedSource, ExtractionError)
    # 语义分离:互不继承,合并 catch 必须经 ExtractionError 且分支仍可区分
    assert not issubclass(UnsupportedFormat, CorruptedSource)
    assert not issubclass(CorruptedSource, UnsupportedFormat)
    with pytest.raises(ExtractionError):
        raise UnsupportedFormat("老版 .doc 暂不支持,请另存为 .docx")


# ---------------------------------------------------------------- 冻结纪律


def test_dataclasses_are_frozen() -> None:
    page = _page(0, PageQuality.OK)
    with pytest.raises(FrozenInstanceError):
        page.index = 1  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        page.quality = PageQuality.NO_TEXT  # type: ignore[misc]


def test_json_serializable_for_db_columns() -> None:
    # §7 入库路径预演:asdict → json 无自定义钩子,枚举落为值字符串
    result = _result(PageQuality.OK, PageQuality.NO_TEXT)
    payload = json.dumps(
        {
            "quality": result.quality,
            "pages": [asdict(p) for p in result.pages],
            "meta": asdict(result.meta),
        },
        ensure_ascii=False,
    )
    dumped = json.loads(payload)
    assert dumped["quality"] == "no_text"
    assert dumped["pages"][1]["quality"] == "no_text"
    assert dumped["meta"]["schema_version"] == 1


# ---------------------------------------------------------------- 纯度纪律(ADR-0008)


def _package_sources():
    paths = sorted(PACKAGE_DIR.rglob("*.py"))
    assert paths, f"包内应至少有 Python 源文件: {PACKAGE_DIR}"
    return paths


def test_purity_no_app_absolute_imports() -> None:
    """包内任何模块不得绝对导入 app.*——import 面即容器化边界(ADR-0008)。"""
    for path in _package_sources():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            modules: List[str] = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                modules = [node.module or ""]
            for module in modules:
                top = module.split(".")[0]
                assert top != "app", f"{path.relative_to(BACKEND)} 出现绝对导入 {module!r}"


# DB 客户端/ORM/web 框架:能力层包一概不碰(入库是调用方的事,§2)
_DB_OR_WEB_TOKENS = re.compile(
    r"\b(sqlalchemy|asyncpg|psycopg2?|motor|pymongo|aiomysql|aiosqlite|redis"
    r"|fastapi|starlette)\b",
    re.IGNORECASE,
)


def test_purity_no_db_or_web_framework() -> None:
    for path in _package_sources():
        source = path.read_text(encoding="utf-8")
        hit = _DB_OR_WEB_TOKENS.search(source)
        assert hit is None, f"{path.relative_to(BACKEND)} 触碰 DB/框架 token: {hit.group(0) if hit else ''}"
