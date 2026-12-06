"""T6 评估注入胶水单测(Issue #7 接缝 ③):preflight / eval_trace / 报告版本证据。

对象是 `tests/dify_deepeval/dify_eval_env.py` 里新增的 A/B 层(离线,fake registry
边界,不连 server、不跑 deepeval 用例)。loader 侧的 PROMPT 注入语义(旁路白名单、
压过别名、失联回退+pinned 留痕)已在 test_prompt_loader.py 钉死;这里钉的是
**评估侧绝不拿兜底冒充版本**的红线:preflight 三种坏法都 EvalSetupError,好注入
产出 {name: name@vN} 证据进报告 _meta,eval_trace 未激活零 mlflow 触碰。
真实两轮 A/B 的端到端演练见 scripts/test_mlflow_p6_deepeval_ab.py。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "dify_deepeval"))

import dify_eval_env as denv  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.prompts import loader  # noqa: E402
from app.prompts.catalog import GLOBAL_SYSTEM, JUDGE_DIFY_EVAL  # noqa: E402
from app.prompts.loader import _RegistryPrompt, clear_prompt_cache  # noqa: E402


@pytest.fixture(autouse=True)
def hermetic(monkeypatch):
    """注入环境全隔离:PROMPT/TRACE/EXPERIMENT 不进不出,模块状态零残留。"""
    monkeypatch.delenv(denv.ENV_PROMPT, raising=False)
    monkeypatch.delenv(denv.ENV_EVAL_TRACE, raising=False)
    monkeypatch.delenv(denv.ENV_EVAL_EXPERIMENT, raising=False)
    monkeypatch.setattr(denv, "_prompt_versions", {}, raising=False)
    monkeypatch.setattr(denv, "_mlflow_active", False, raising=False)
    monkeypatch.setattr(loader, "_tracking_uri_set", False, raising=False)
    clear_prompt_cache()
    yield
    clear_prompt_cache()


def install_fake_fetch(monkeypatch, by_ref):
    """按 (name, ref) 返回 registry 载荷;ref 是注入的版本/别名原文。"""
    calls: list = []

    def _fetch(name, alias):
        calls.append((name, alias))
        result = by_ref[(name, alias)]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(loader, "_fetch_from_registry", _fetch)
    return calls


class TestPreflight:
    def test_no_injection_returns_empty(self):
        assert denv.preflight_prompt_pins() == {}
        assert denv.prompt_versions() == {}

    def test_malformed_injection_raises_setup_error(self, monkeypatch):
        monkeypatch.setenv(denv.ENV_PROMPT, "judge.dify_eval")  # 缺 @ref
        with pytest.raises(denv.EvalSetupError, match="格式错误"):
            denv.preflight_prompt_pins()

    def test_unregistered_name_rejected(self, monkeypatch):
        monkeypatch.setenv(denv.ENV_PROMPT, "no.such@3")
        with pytest.raises(denv.EvalSetupError, match="未在 catalog"):
            denv.preflight_prompt_pins()

    def test_good_injection_yields_version_evidence(self, monkeypatch):
        monkeypatch.setenv(denv.ENV_PROMPT, f"{JUDGE_DIFY_EVAL}@7")
        install_fake_fetch(monkeypatch, {(JUDGE_DIFY_EVAL, "7"): _RegistryPrompt(7, [{"role": "system", "content": "s"}])})
        assert denv.preflight_prompt_pins() == {JUDGE_DIFY_EVAL: f"{JUDGE_DIFY_EVAL}@v7"}
        assert denv.prompt_versions() == {JUDGE_DIFY_EVAL: f"{JUDGE_DIFY_EVAL}@v7"}

    def test_alias_injection_records_resolved_number(self, monkeypatch):
        monkeypatch.setenv(denv.ENV_PROMPT, f"{JUDGE_DIFY_EVAL}@canary")
        install_fake_fetch(monkeypatch, {(JUDGE_DIFY_EVAL, "canary"): _RegistryPrompt(12, [{"role": "system", "content": "s"}])})
        assert denv.preflight_prompt_pins() == {JUDGE_DIFY_EVAL: f"{JUDGE_DIFY_EVAL}@v12"}

    def test_unreachable_pinned_version_fails_loud(self, monkeypatch):
        """loader 纪律是回退+pinned 留痕;评估纪律是把留痕翻成红(AC1 前提)。"""
        monkeypatch.setenv(denv.ENV_PROMPT, f"{GLOBAL_SYSTEM}@99")
        install_fake_fetch(monkeypatch, {(GLOBAL_SYSTEM, "99"): ConnectionError("server down")})
        with pytest.raises(denv.EvalSetupError, match="未能从 registry 解析"):
            denv.preflight_prompt_pins()

    def test_two_versions_preflight_produce_distinct_evidence(self, monkeypatch):
        """接缝 ③ 的核心:同一名字两轮注入 → 两份不同的版本证据(A/B 可比对的基础)。"""
        install_fake_fetch(monkeypatch, {
            (JUDGE_DIFY_EVAL, "1"): _RegistryPrompt(1, [{"role": "system", "content": "v1"}]),
            (JUDGE_DIFY_EVAL, "2"): _RegistryPrompt(2, [{"role": "system", "content": "v2"}]),
        })
        monkeypatch.setenv(denv.ENV_PROMPT, f"{JUDGE_DIFY_EVAL}@1")
        first = dict(denv.preflight_prompt_pins())
        monkeypatch.setenv(denv.ENV_PROMPT, f"{JUDGE_DIFY_EVAL}@2")
        second = dict(denv.preflight_prompt_pins())
        assert first != second
        assert first[JUDGE_DIFY_EVAL].endswith("@v1") and second[JUDGE_DIFY_EVAL].endswith("@v2")
        assert denv.prompt_meta_section()["resolved_versions"] == second


class TestEvalMlflowInit:
    def test_experiment_defaults_to_business_name_plus_suffix(self, monkeypatch):
        import mlflow

        seen: dict = {}
        monkeypatch.setattr(mlflow, "set_tracking_uri", lambda uri: seen.__setitem__("uri", uri))
        monkeypatch.setattr(mlflow, "set_experiment", lambda name: seen.__setitem__("exp", name))
        monkeypatch.setattr(settings, "MLFLOW_EXPERIMENT_NAME", "hr-agent", raising=False)
        denv.init_eval_mlflow()
        assert seen["exp"] == "hr-agent-deepeval"
        assert loader._tracking_uri_set is True  # loader 不再把实验指回业务主实验
        assert denv.eval_mlflow_active() is True

    def test_experiment_override_and_idempotent(self, monkeypatch):
        import mlflow

        calls: list = []
        monkeypatch.setattr(mlflow, "set_tracking_uri", lambda uri: calls.append(uri))
        monkeypatch.setattr(mlflow, "set_experiment", lambda name: calls.append(name))
        monkeypatch.setenv(denv.ENV_EVAL_EXPERIMENT, "custom-eval")
        denv.init_eval_mlflow()
        denv.init_eval_mlflow()  # 幂等:第二次不再触碰
        assert len(calls) == 2 and calls[1] == "custom-eval"

    def test_init_failure_propagates_for_usage_error(self, monkeypatch):
        """server 没起:set_experiment 抛错必须原样上抛(conftest 翻 UsageError),不静默降级。"""
        import mlflow

        def _boom(*a, **k):
            raise ConnectionError("mlflow server down")

        monkeypatch.setattr(mlflow, "set_tracking_uri", _boom)
        with pytest.raises(ConnectionError):
            denv.init_eval_mlflow()
        assert denv.eval_mlflow_active() is False


class TestEvalTrace:
    def test_inactive_is_passthrough(self):
        with denv.eval_trace("jd_x") as span:
            assert span is None

    def test_active_wraps_case_span_with_ab_tags(self, monkeypatch):
        import json
        import mlflow

        events: list = []

        class _Span:
            def __enter__(self):
                events.append("enter")
                return "span-obj"

            def __exit__(self, *exc):
                events.append("exit")
                return False

        monkeypatch.setattr(mlflow, "start_span",
                            lambda name=None, **kw: events.append(("start", name)) or _Span())
        monkeypatch.setattr(mlflow, "update_current_trace",
                            lambda tags=None, **kw: events.append(("tags", tags)))
        monkeypatch.setattr(denv, "_mlflow_active", True, raising=False)
        monkeypatch.setenv(denv.ENV_PROMPT, f"{JUDGE_DIFY_EVAL}@7")
        monkeypatch.setattr(denv, "_prompt_versions", {JUDGE_DIFY_EVAL: f"{JUDGE_DIFY_EVAL}@v7"}, raising=False)

        with denv.eval_trace("jd_001") as span:
            assert span == "span-obj"

        assert ("start", "dify_eval:jd_001") in events
        tags = dict(next(e[1] for e in events if isinstance(e, tuple) and e[0] == "tags"))
        assert tags["eval_case_id"] == "jd_001"
        assert tags["eval_prompt_pin"] == f"{JUDGE_DIFY_EVAL}@7"
        assert json.loads(tags["eval_prompt_versions"])[JUDGE_DIFY_EVAL] == f"{JUDGE_DIFY_EVAL}@v7"
        assert events[-1] == "exit"

    def test_exception_inside_span_still_closes(self, monkeypatch):
        import mlflow

        events: list = []

        class _Span:
            def __enter__(self):
                return "span-obj"

            def __exit__(self, *exc):
                events.append("exit")
                return False

        monkeypatch.setattr(mlflow, "start_span", lambda name=None, **kw: _Span())
        monkeypatch.setattr(mlflow, "update_current_trace", lambda tags=None, **kw: None)
        monkeypatch.setattr(denv, "_mlflow_active", True, raising=False)

        with pytest.raises(RuntimeError, match="用例炸了"):
            with denv.eval_trace("jd_x"):
                raise RuntimeError("用例炸了")
        assert events == ["exit"]  # 失败用例的 trace 也闭环,不漏活跃 span


class TestMetaAndFlush:
    def test_meta_section_without_ab_records_none_injection(self):
        assert denv.prompt_meta_section() == {
            "injection": None, "resolved_versions": {}, "mlflow_experiment": None,
        }

    def test_flush_inactive_returns_none(self):
        assert denv.flush_eval_traces() is None

    def test_flush_error_is_reported_not_raised(self, monkeypatch):
        """flush 失败只影响 UI 证据完整,不该把跑完的用例改判失败。"""
        import mlflow

        monkeypatch.setattr(denv, "_mlflow_active", True, raising=False)
        monkeypatch.setattr(mlflow, "flush_trace_async_logging",
                            lambda *a, **k: (_ for _ in ()).throw(OSError("exporter 挂了")))
        assert "OSError" in denv.flush_eval_traces()

    def test_flush_success_returns_none(self, monkeypatch):
        import mlflow

        called: list = []
        monkeypatch.setattr(denv, "_mlflow_active", True, raising=False)
        monkeypatch.setattr(mlflow, "flush_trace_async_logging", lambda *a, **k: called.append(1))
        assert denv.flush_eval_traces() is None
        assert called == [1]
