"""MLflow 净退场钉测(Issue #21,plan §3 PR-3 验收门)。

钉的是**活动引用清零**(票内决策点 1 的收口口径):import/API 调用、配置字段、
依赖声明、兼容读、旧时代脚本与运维手册载体——这些面一旦回潮(合并冲突复活旧
代码、新依赖间接拖回 mlflow、手写脚本抄旧样板)当场红。

**不钉**的面上限由纪律而非本文件兜:provenance 注释承载知识溯源(如镜像故障
纪律与 MLflow 时代的对照)、ADR 是历史记录、`evals/reports/` 是历史评估报告
证据——按 ADR-0004/票 AC5 豁免,本文件对 "MLflow" 字样不设禁令,只拦活引用。
"""
from __future__ import annotations

import inspect
import re
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
BACKEND = _HERE.parent
REPO = BACKEND.parent
sys.path.insert(0, str(_HERE / "dify_deepeval"))

import dify_eval_env as denv  # noqa: E402


def _sources(root: Path) -> list[Path]:
    return [f for f in root.rglob("*.py") if "__pycache__" not in f.parts]


class TestNoLiveMlflowSurface:
    def test_no_mlflow_imports_in_sources(self):
        """app/tests/scripts 全部 .py + backend 根直文件(main.py/conftest.py)
        无 `import mlflow` / `from mlflow ...` 语句行(#21 二轮 review 补根目录盲区)。

        只匹配语句起始(注释/docstring 里的 "MLflow" 字样是豁免的 provenance)。
        """
        pat = re.compile(r"^\s*(import|from)\s+mlflow\b", re.MULTILINE)
        files = [f for d in ("app", "tests", "scripts") for f in _sources(BACKEND / d)]
        files += [f for f in BACKEND.glob("*.py") if "__pycache__" not in f.parts]
        hits = [
            str(f.relative_to(BACKEND))
            for f in files
            if pat.search(f.read_text(encoding="utf-8"))
        ]
        assert hits == []

    def test_settings_has_no_mlflow_fields(self):
        from app.core.config import Settings

        left = {n for n in Settings.model_fields if n.startswith("MLFLOW_")}
        assert left == set()

    def test_observability_has_no_mlflow_autolog(self):
        import app.core.observability as obs

        assert not hasattr(obs, "_init_mlflow_autolog")
        src = inspect.getsource(obs.init_observability)
        assert "MLFLOW" not in src and "mlflow" not in src

    def test_legacy_eval_trace_env_name_gone(self, monkeypatch):
        """shim 兼容读拆除(#20 关门清单):旧名在场不再生效。"""
        assert not hasattr(denv, "ENV_EVAL_TRACE_LEGACY")
        monkeypatch.delenv(denv.ENV_EVAL_TRACE, raising=False)
        monkeypatch.setenv("EVAL_MLFLOW_TRACE", "1")
        assert denv.eval_trace_flag() is False

    def test_requirements_free_of_mlflow(self):
        """依赖声明净:`pyproject.toml` 与 `requirements.txt` 无 mlflow 条目。"""
        for name in ("pyproject.toml", "requirements.txt"):
            lines = (BACKEND / name).read_text(encoding="utf-8").splitlines()
            assert not [l for l in lines if "mlflow" in l.lower()], name

    def test_uv_lock_free_of_mlflow(self):
        """uv.lock 随 `uv lock` 重算——lock 里仍解析出 mlflow 即依赖声明未拆净。
        前缀匹配(#21 二轮 review):`mlflow-skinny` 等变体同样拦。"""
        lock = (BACKEND / "uv.lock").read_text(encoding="utf-8")
        assert not re.search(r'^name = "mlflow', lock, re.MULTILINE)


class TestRetiredAssets:
    def test_old_mlflow_smoke_scripts_removed(self):
        """8 个 test_mlflow_p*.py 已删(#21 决策点 2:历史在 git,不留归档)。"""
        assert list((BACKEND / "scripts").glob("test_mlflow_p*.py")) == []

    def test_runbook_renamed_to_langfuse(self):
        """runbook 载体 git mv(AC3):旧文件不存在、新文件在场。"""
        assert not (REPO / "docs" / "runbook-mlflow.md").exists()
        assert (REPO / "docs" / "runbook-langfuse.md").exists()

    def test_dotenv_example_free_of_mlflow(self):
        """.env.example 无 MLFLOW_* 键,也无不带 scheme 前缀残留的 mlflow 网关样板(AC2)。"""
        text = (BACKEND / ".env.example").read_text(encoding="utf-8")
        assert "mlflow" not in text.lower()


class TestRunbookConsistency:
    """手册换载体后不得引用已删脚本(悬空指针 = 过期表述,AC4/AC5 机械面)。"""

    def test_no_tracked_source_points_at_removed_scripts(self):
        """悬空指针全仓扫(#21 一轮 review 加严,取代逐文件白名单):backend 与
        docs 的全部 .py/.md + 仓库根 *.md 一律不得再出现已删脚本名 `test_mlflow_p`。
        豁免 = 本文件(该字面量是判据自身)+ 隐藏目录(.venv/.workbuddy 等非交付物);
        `evals/reports/*.json` 历史证据不在 .py/.md 面,按票 AC5 豁免口径不扫。
        历史表述的规范写法:"MLflow 时代 pN 演练脚本已随 #21 删除,历史见 git"
        ——不含旧文件名本身。"""
        here = Path(__file__).resolve()
        candidates = (
            list(BACKEND.rglob("*.py")) + list(BACKEND.rglob("*.md"))
            + list((REPO / "docs").rglob("*")) + list(REPO.glob("*.md"))
        )
        hits = []
        for f in candidates:
            r = f.resolve()
            if r == here or r.suffix not in (".py", ".md") or not r.is_file():
                continue
            rel = r.relative_to(REPO)
            if any(p.startswith(".") for p in rel.parts) or "__pycache__" in rel.parts:
                continue
            if "test_mlflow_p" in r.read_text(encoding="utf-8", errors="ignore"):
                hits.append(str(rel))
        assert hits == [], f"悬空指针(交付物仍引用已删脚本名): {hits}"
