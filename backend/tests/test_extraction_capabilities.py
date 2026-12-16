"""能力清单单测(Issue #53 M-1a / 设计 v2.2 §6;G4 单一事实源)。

钉死:票面验收(txt/md/docx 三键 + ext/engines/limits 形状);**实时派生**——
M-1b 注册 pdf 引擎后条目自动出现,不手抄、不缓存(本测用桩引擎证明机制)。
"""
from __future__ import annotations

from app.extraction import capabilities, supported_extensions
from app.extraction.config import ExtractionConfig
from app.extraction.registry import Registry, build_default_registry
from app.extraction.sniff import SniffResult


class TestShape:
    def test_keys(self) -> None:
        caps = capabilities()
        assert {"txt", "md", "docx"} <= set(caps)
        assert "pdf" not in caps  # M-1b(#54)注册引擎前不得虚报

    def test_entry_shape(self) -> None:
        caps = capabilities()
        for tid in ("txt", "md", "docx"):
            entry = caps[tid]
            assert set(entry) == {"ext", "engines", "limits"}
            assert entry["ext"] and all(e.startswith(".") for e in entry["ext"])
            assert entry["engines"]
            assert entry["limits"]["max_bytes"] == 10 * 1024 * 1024
        assert caps["txt"]["ext"] == [".txt"]
        assert caps["md"]["ext"] == [".md", ".markdown"]
        assert caps["docx"]["ext"] == [".docx"]
        assert caps["docx"]["engines"] == ["docx"]

    def test_supported_extensions_view(self) -> None:
        assert supported_extensions() == {
            "txt": [".txt"],
            "md": [".md", ".markdown"],
            "docx": [".docx"],
        }


class _FakePdfEngine:
    name = "fake_pdf"

    def version(self) -> str:
        return "fake==0"

    def can_handle(self, sniff: SniffResult) -> bool:
        return sniff.real_type == "pdf"

    def extract(self, input):  # 能力清单不触 extract
        raise NotImplementedError


class TestRealtimeDerivation:
    def test_pdf_appears_when_engine_registered(self) -> None:
        """M-1b 零改动接线验证:注册引擎 + 回填链 → 清单自动多 pdf 条目。"""
        reg = build_default_registry()
        reg.register(_FakePdfEngine())
        cfg = ExtractionConfig(
            chains={**dict(ExtractionConfig().chains), "pdf": ("fake_pdf",)}
        )
        caps = capabilities(config=cfg, registry=reg)
        assert "pdf" in caps
        assert caps["pdf"]["engines"] == ["fake_pdf"]
        assert caps["pdf"]["ext"] == [".pdf"]
        # 默认视图不受污染(纯函数,无全局态)
        assert "pdf" not in capabilities()

    def test_engine_rejecting_probe_not_advertised(self) -> None:
        """链里有名但 can_handle 拒收 ≠ 能力(探针判定,不是名字判定)。"""

        class NeverEngine(_FakePdfEngine):
            name = "never"

            def can_handle(self, sniff: SniffResult) -> bool:
                return False

        reg = Registry([NeverEngine()])
        cfg = ExtractionConfig(chains={"zip": ("never",), "text": ("never",)})
        assert capabilities(config=cfg, registry=reg) == {}
