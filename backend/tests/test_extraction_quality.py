"""三态判定单测(Issue #53 M-1a / 设计 v2.2 §4)。

钉死:θ 规则表的四个分支、no_text 必须嵌图证据(金标准 g4_empty 合法空正文
判 ok 的口径)、比例度量边界。θ 常量为**初值待金标准标定**(P2-a 收口)。
"""
from __future__ import annotations

import pytest

from app.extraction.contracts import PageQuality
from app.extraction.quality import (
    QualityThresholds,
    cjk_fragment_ratio,
    classify_page_quality,
    garbage_ratio,
)

CLEAN = "赵明,JAVA开发工程师,精通 Spring、MySQL,杭州"
FFFD = "\ufffd"  # U+FFFD 替换符(源码转义,防传输吞字)


class TestRatios:
    def test_fragment_ratio(self) -> None:
        assert cjk_fragment_ratio("") == 0.0
        assert cjk_fragment_ratio(CLEAN) < 0.01
        assert cjk_fragment_ratio("大 数 据 开 发 工 程 师") == 7 / 8  # 7 碎空/8 汉字
        assert cjk_fragment_ratio("Spark Flink 3 年") == 0.0  # 非双 CJK 夹空

    def test_garbage_ratio(self) -> None:
        assert garbage_ratio("") == 0.0
        assert garbage_ratio(CLEAN) == 0.0
        assert garbage_ratio("正常" + "\x01\x7f" * 10) > 0.4
        assert garbage_ratio("正常" + FFFD * 10) > 0.4
        # 制表/换行界不计入垃圾(版面证据)
        assert garbage_ratio("a\tb\nc\x0b\x0c") == 0.0


class TestClassify:
    def test_ok(self) -> None:
        assert classify_page_quality(CLEAN, len(CLEAN), 0) is PageQuality.OK

    def test_degraded_fragmented(self) -> None:
        raw = "大 数 据 开 发 工 程 师 技 能"
        assert classify_page_quality(raw, len(raw), 0) is PageQuality.DEGRADED

    def test_degraded_garbage(self) -> None:
        raw = CLEAN + FFFD * 2  # 替换符占比远超 θ₂=1%
        assert classify_page_quality(raw, len(raw), 0) is PageQuality.DEGRADED

    def test_low_nonzero_chars_degraded(self) -> None:
        assert classify_page_quality("短", 1, 0) is PageQuality.DEGRADED

    def test_zero_chars_no_images_is_ok(self) -> None:
        """金标准 g4_empty 口径:0 字符无嵌图 = 合法空正文,不得谎称 no_text。"""
        assert classify_page_quality("", 0, 0) is PageQuality.OK

    def test_no_text_requires_images(self) -> None:
        assert classify_page_quality("", 0, 1) is PageQuality.NO_TEXT
        assert classify_page_quality("", 3, 2) is PageQuality.NO_TEXT

    def test_thresholds_injectable(self) -> None:
        """θ 开点走参数注入(设计 §2),不碰全局。"""
        raw = "大 数 据 开 发"
        strict = QualityThresholds(fragment_ratio=0.5, page_min_chars=40)
        assert classify_page_quality(raw, len(raw), 0, strict) is PageQuality.DEGRADED
        loose = QualityThresholds(fragment_ratio=1.5)
        assert classify_page_quality(raw, len(raw), 0, loose) is PageQuality.OK


@pytest.mark.parametrize(
    "raw,chars,images,want",
    [
        (CLEAN, len(CLEAN), 0, PageQuality.OK),
        ("大 数 据 开 发", 6, 0, PageQuality.DEGRADED),
        ("", 0, 0, PageQuality.OK),
        ("", 0, 1, PageQuality.NO_TEXT),
    ],
)
def test_rule_table(raw: str, chars: int, images: int, want: PageQuality) -> None:
    assert classify_page_quality(raw, chars, images) is want
