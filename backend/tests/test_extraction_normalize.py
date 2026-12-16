"""文本规整单测(Issue #53 M-1a / 设计 v2.2 §5)。

钉死:折叠不动点与循环终止(票面验收)、BOM 不落进输出(票面验收)、
控制符清洗(FFFD 保留)、节标题提升的收紧边界、页边界标记、换行卫生。
"""
from __future__ import annotations

from app.extraction.normalize import (
    PAGE_MARKER_FMT,
    clean_control_chars,
    fold_cjk_spaces,
    join_pages,
    normalize_newlines,
    normalize_page,
    promote_section_headings,
    strip_invisible,
)


class TestFoldCjkSpaces:
    def test_fold_reaches_fixed_point(self) -> None:
        """票面验收:循环折叠到不动点——再折一次必须原样,且一次收敛终止。"""
        cases = {
            "大 数 据 开 发 工 程 师": "大数据开发工程师",
            # 只折 CJK-CJK 之间;拉丁碎拼与单侧邻接原样保留
            "技 能 : J a v a 与 S p r i n g": "技能 : J a v a 与 S p r i n g",
            "经 验 丰 富" * 30: "经验丰富" * 30,  # 长串同样一轮即达不动点
        }
        for raw, want in cases.items():
            once = fold_cjk_spaces(raw)
            assert once == want
            assert fold_cjk_spaces(once) == once

    def test_fold_only_between_cjk(self) -> None:
        """两侧必须都是 CJK 才折;"Spark Flink 3 年" 原样(拉丁/数字邻接不折)。"""
        assert fold_cjk_spaces("Spark Flink 3 年") == "Spark Flink 3 年"
        assert fold_cjk_spaces("杭 州 市") == "杭州市"
        assert fold_cjk_spaces("A B") == "A B"

    def test_fold_loop_terminates(self) -> None:
        """循环终止:病态长碎串在有限轮内到达不动点(不触 _FOLD_MAX_PASSES 上限)。"""
        raw = " ".join("数" for _ in range(2000))
        out = fold_cjk_spaces(raw)
        assert out == "数" * 2000
        assert fold_cjk_spaces(out) == out

    def test_empty(self) -> None:
        assert fold_cjk_spaces("") == ""


class TestInvisibleAndControls:
    def test_bom_never_survives(self) -> None:
        """票面验收:BOM(U+FEFF)与零宽族不进输出。"""
        assert strip_invisible("\ufeff零\u200b宽\u200d") == "零宽"
        assert "\ufeff" not in normalize_page("\ufeff基本信息\n赵明")
        assert "\u200b" not in normalize_page("技\u200b能")

    def test_control_cleanup_keeps_layout_and_fff(self) -> None:
        # 制表/换行保留;NUL/0x01/DEL/C1 删除;U+FFFD 保留(θ₂ 证据链)
        out = clean_control_chars("a\tb\nc\x00\x01\x7f\x85d�")
        assert out == "a\tb\ncd�"

    def test_newlines_normalized(self) -> None:
        assert normalize_newlines("a\r\nb\rc") == "a\nb\nc"

    def test_blank_line_hygiene(self) -> None:
        assert normalize_page("一\n\n\n\n二") == "一\n\n二"


class TestSectionHeadings:
    def test_bare_section_name_promoted(self) -> None:
        assert promote_section_headings("个人简介") == "## 个人简介"
        assert promote_section_headings("求职意向:") == "## 求职意向:"

    def test_numbered_headings(self) -> None:
        assert promote_section_headings("1、项目经历") == "## 1、项目经历"
        assert promote_section_headings("二、教育背景") == "## 二、教育背景"

    def test_false_positives_stay_body_text(self) -> None:
        """收紧边界:日期、"3.5年经验"、长 bullet 不得误升。"""
        for line in (
            "2019.06",
            "3.5年经验",
            "1、负责公司后端服务开发,并参与网关选型与性能优化",
        ):
            assert promote_section_headings(line) == line

    def test_existing_markdown_untouched(self) -> None:
        assert promote_section_headings("## 教育背景") == "## 教育背景"

    def test_fold_before_heading_detection(self) -> None:
        """顺序要点(§5):碎空格节名先愈合再认出节名。"""
        assert normalize_page("求 职 意 向") == "## 求职意向"


class TestPageJoin:
    def test_page_markers(self) -> None:
        assert PAGE_MARKER_FMT.format(0) == "<<<page:0>>>"
        joined = join_pages(["甲", "乙", "丙"])
        assert joined == (
            "<<<page:0>>>\n甲\n<<<page:1>>>\n乙\n<<<page:2>>>\n丙"
        )

    def test_single_page(self) -> None:
        assert join_pages(["只有一页"]) == "<<<page:0>>>\n只有一页"
