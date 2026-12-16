"""三态判定单测(Issue #53 M-1a / 设计 v2.2 §4;#54 M-1b 双通道基元)。

钉死:θ 规则表的四个分支、no_text 必须嵌图证据(金标准 g4_empty 合法空正文
判 ok 的口径)、比例度量边界;M-1b 追加 ``edit_distance_ratio``(θ₃ 消费点)
与 ``pick_better_page`` 五级优劣序(#54 票面验收④:构造 degraded 页断言
选了更优通道)。θ 常量为**初值待金标准标定**(P2-a 收口)。
"""
from __future__ import annotations

import pytest

from app.extraction.contracts import PageQuality
from app.extraction.quality import (
    PageEvidence,
    QualityThresholds,
    cjk_fragment_ratio,
    classify_page_quality,
    edit_distance_ratio,
    garbage_ratio,
    pick_better_page,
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


# ---------------------------------------------------------------- 双通道基元(M-1b #54)

FFFD_STR = FFFD
FRAG = "大 数 据 开 发 工 程 师 技 能"  # 19 字,碎空比 0.9 → degraded


class TestEditDistanceRatio:
    def test_identical_zero(self) -> None:
        assert edit_distance_ratio(CLEAN, CLEAN) == 0.0

    def test_newline_convention_not_divergence(self) -> None:
        """pdfium 交 \\r\\n、pdfplumber 交 \\n —— 换行约定差不吃 θ₃ 预算。"""
        assert edit_distance_ratio("基本信息\r\n姓名:林可\r\n", "基本信息\n姓名:林可\n") == 0.0
        assert edit_distance_ratio("a\rb", "a\nb") == 0.0

    def test_empty_side_is_max_divergence(self) -> None:
        assert edit_distance_ratio("", "abc") == 1.0
        assert edit_distance_ratio("abc", "") == 1.0
        assert edit_distance_ratio("", "") == 0.0

    def test_autojunk_disabled_keeps_long_cjk_diff_small(self) -> None:
        """SequenceMatcher 默认 autojunk 会把长序列里的高频字当 junk、距离虚高;
        autojunk=False 后一字之差 ≈0(#54 双通道对同文长件的度量前提)。"""
        a = "数据分析工程师" * 30
        b = a[:5] + "X" + a[6:]
        assert edit_distance_ratio(a, b) < 0.05

    def test_unrelated_text_far_apart(self) -> None:
        assert edit_distance_ratio("完全不同的中文甲", "another totally other") > 0.5


class TestPickBetterPage:
    """#54 票面验收④:构造 degraded 页断言选更优通道(五级优劣序)。"""

    def test_clean_fallback_beats_fragmented(self) -> None:
        assert pick_better_page(PageEvidence(FRAG, len(FRAG)), PageEvidence(CLEAN, len(CLEAN))) == "fallback"

    def test_ok_primary_not_overturned_by_worse_fallback(self) -> None:
        """1|档位序:主通道 ok、备通道 degraded → 不换。"""
        assert pick_better_page(PageEvidence(CLEAN, len(CLEAN)), PageEvidence(FRAG, len(FRAG))) == "primary"

    def test_garbage_level_beats_chars_level(self) -> None:
        """2|同 degraded 档:乱码证据少者胜——即便对手字符更多(压过第 4 档)。"""
        primary = CLEAN + FFFD_STR  # 32 字,g=1/32≈0.031
        fallback = CLEAN + FFFD_STR * 2  # 33 字(字符占优),g=2/33≈0.061(更差)
        assert classify_page_quality(primary, len(primary), 0) is PageQuality.DEGRADED
        assert classify_page_quality(fallback, len(fallback), 0) is PageQuality.DEGRADED
        assert pick_better_page(PageEvidence(primary, len(primary)), PageEvidence(fallback, len(fallback))) == "primary"

    def test_fragment_level_beats_chars_level(self) -> None:
        """3|同 degraded 同零乱码:碎空证据少者胜——即便对手字符更多(压过第 4 档)。"""
        fallback = "大 数 据 开 发"  # 9 字,碎空比 0.8 < 0.9,仍 degraded
        assert len(fallback) >= 8 and len(fallback) < len(FRAG)
        assert pick_better_page(PageEvidence(FRAG, len(FRAG)), PageEvidence(fallback, len(fallback))) == "fallback"

    def test_near_empty_fallback_does_not_outwin_full_page(self) -> None:
        """护栏:备通道交回近空页(chars<θ),「不碎空」是没内容的假象,
        按第 4 档字符数判负——完整正文的碎空格页保留。"""
        assert pick_better_page(PageEvidence(FRAG, len(FRAG)), PageEvidence("短", 1)) == "primary"

    def test_no_text_fallback_never_wins(self) -> None:
        assert pick_better_page(PageEvidence(FRAG, len(FRAG)), PageEvidence("", 0, 1)) == "primary"

    def test_identical_channels_keep_primary(self) -> None:
        """5|全平保留主通道(输出稳定;金标准 g1 实测两通道同文走此支)。"""
        assert pick_better_page(PageEvidence(FRAG, len(FRAG)), PageEvidence(FRAG, len(FRAG))) == "primary"
