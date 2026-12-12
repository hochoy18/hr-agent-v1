"""T6 评估注入胶水单测(Issue #7 接缝 ③ + Issue #20 评估镜像换轨)。

对象是 `tests/dify_deepeval/dify_eval_env.py` 的 A/B 层(离线,假 client/假 registry
边界,不连平台、不跑 deepeval 用例)。钉两半:

- **预检半(红线不变)**:评估侧绝不拿兜底冒充版本——preflight 三种坏法都
  EvalSetupError,好注入产出 {name: name@vN} 证据进报告 _meta;
- **镜像半(#20 换轨)**:init/eval_trace/flush 载体是 Langfuse——未激活零平台触碰,
  激活后 span 名/标签保形;与 MLflow 时代的差别是平台失联不再拦门禁(镜像单测见
  test_eval_mirror.py)。真实两轮 A/B + 平台对账的端到端演练见
  scripts/test_langfuse_p6_eval_mirror.py。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE / "dify_deepeval"))

import dify_eval_env as denv  # noqa: E402
from dify_eval_env_fake import FakeLangfuse  # noqa: E402

from app.prompts import loader  # noqa: E402
from app.prompts.catalog import GLOBAL_SYSTEM, JUDGE_DIFY_EVAL  # noqa: E402
from app.prompts.loader import _RegistryPrompt, clear_prompt_cache  # noqa: E402


@pytest.fixture(autouse=True)
def hermetic(monkeypatch):
    """注入环境全隔离:PROMPT/TRACE 不进不出,镜像模块状态零残留。"""
    monkeypatch.delenv(denv.ENV_PROMPT, raising=False)
    monkeypatch.delenv(denv.ENV_EVAL_TRACE, raising=False)
    monkeypatch.delenv(denv.ENV_EVAL_TRACE_LEGACY, raising=False)
    monkeypatch.setattr(denv, "_prompt_versions", {}, raising=False)
    denv.reset_eval_mirror_state()
    clear_prompt_cache()
    yield
    denv.reset_eval_mirror_state()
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


def activate(fake, *, dataset=None, items=None, label=None):
    dataset = dataset or denv.DATASET_DIFY_DEEPEVAL
    items = items if items is not None else [{"id": "jd_001", "input": "q", "expected_output": None, "metadata": {}}]
    err = denv.init_eval_langfuse(dataset=dataset, items=items, label=label, client=fake)
    assert err is None, err
    return dataset


class TestPreflight:
    def test_no_injection_returns_empty(self):
        assert denv.preflight_prompt_pins() == {}
        assert denv.prompt_meta_section()["resolved_versions"] == {}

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
        assert denv.prompt_meta_section()["resolved_versions"] == {
            JUDGE_DIFY_EVAL: f"{JUDGE_DIFY_EVAL}@v7"
        }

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


class TestEvalLangfuseInit:
    """init 换轨:成功激活挂 run;平台失联只回错误说明(镜像故障不拦门禁,AC4)。"""

    def test_defaults_activate_and_name_run(self, monkeypatch):
        fake = FakeLangfuse()
        activate(fake, label="canary")
        assert denv.eval_langfuse_active() is True
        assert denv.eval_dataset_name() == denv.DATASET_DIFY_DEEPEVAL
        run = denv.eval_run_name()
        assert run is not None and run.startswith(f"{denv.DATASET_DIFY_DEEPEVAL}-canary-")
        stamp = run.rsplit("-", 1)[-1]
        assert len(stamp) == 15 and stamp[8] == "_"  # UTC %Y%m%d_%H%M%S

    def test_existing_dataset_not_recreated_missing_one_is(self):
        known = FakeLangfuse(known_datasets={"jd-parse": "ds-existing"})
        activate(known, dataset=denv.DATASET_JD_PARSE)
        assert known.datasets_created == []  # get_dataset 命中,不再 create

        denv.reset_eval_mirror_state()  # 模拟新会话:同进程不允许挂第二个 dataset
        fresh = FakeLangfuse()
        activate(fresh, dataset=denv.DATASET_JD_GENERATE)
        assert [d["name"] for d in fresh.datasets_created] == [denv.DATASET_JD_GENERATE]
        assert fresh.items_written[0]["dataset_name"] == denv.DATASET_JD_GENERATE

    def test_idempotent_within_dataset(self):
        fake = FakeLangfuse()
        activate(fake)
        before = (len(fake.items_written), denv.eval_run_name())
        assert denv.init_eval_langfuse(
            dataset=denv.DATASET_DIFY_DEEPEVAL, items=[{"id": "jd_001"}], client=fake
        ) is None
        assert (len(fake.items_written), denv.eval_run_name()) == before

    def test_second_dataset_rejected_keeps_first(self):
        fake = FakeLangfuse()
        activate(fake)
        err = denv.init_eval_langfuse(
            dataset=denv.DATASET_JD_PARSE, items=[{"id": "jp_x"}], client=fake
        )
        assert "不能再挂" in (err or "")
        assert denv.eval_dataset_name() == denv.DATASET_DIFY_DEEPEVAL

    def test_keys_missing_is_soft_error_not_raise(self, monkeypatch):
        from app.core.config import settings

        monkeypatch.setattr(settings, "LANGFUSE_PUBLIC_KEY", "", raising=False)
        monkeypatch.setattr(settings, "LANGFUSE_SECRET_KEY", "", raising=False)
        err = denv.init_eval_langfuse(dataset=denv.DATASET_DIFY_DEEPEVAL, items=[])
        assert err and "未配置齐" in err
        assert denv.eval_langfuse_active() is False
        assert denv.mirror_error() == err

    def test_auth_failure_is_soft(self):
        fake = FakeLangfuse(auth_ok=False)
        err = denv.init_eval_langfuse(dataset=denv.DATASET_JD_PARSE, items=[{"id": "jp_x"}], client=fake)
        assert err and "auth_check" in err
        assert denv.eval_langfuse_active() is False
        assert fake.items_written == []

    def test_dataset_init_failure_is_soft(self):
        fake = FakeLangfuse()
        fake.arm("create_dataset", ConnectionError("平台失联"))
        err = denv.init_eval_langfuse(dataset=denv.DATASET_DIFY_DEEPEVAL, items=[{"id": "jd_001"}], client=fake)
        assert err and "初建失败" in err
        assert denv.eval_langfuse_active() is False

    def test_all_items_fail_is_soft(self):
        fake = FakeLangfuse()
        fake.arm("create_dataset_item", RuntimeError("写入失败"))
        err = denv.init_eval_langfuse(
            dataset=denv.DATASET_JD_PARSE, items=[{"id": "jp_a"}, {"id": "jp_b"}], client=fake
        )
        assert err and "全部失败" in err
        assert denv.eval_langfuse_active() is False

    def test_eval_trace_flag_reads_new_and_legacy_env(self, monkeypatch):
        assert denv.eval_trace_flag() is False
        monkeypatch.setenv(denv.ENV_EVAL_TRACE_LEGACY, "1")
        assert denv.eval_trace_flag() is True
        monkeypatch.delenv(denv.ENV_EVAL_TRACE_LEGACY)
        monkeypatch.setenv(denv.ENV_EVAL_TRACE, "on")
        assert denv.eval_trace_flag() is True


class TestEvalTrace:
    def test_inactive_is_passthrough(self):
        fake = FakeLangfuse()
        with denv.eval_trace("jd_x") as span:
            assert span is None
        assert fake.spans == [] and fake.calls == []

    def test_active_wraps_case_span_with_ab_tags(self, monkeypatch):
        fake = FakeLangfuse()
        activate(fake)
        monkeypatch.setenv(denv.ENV_PROMPT, f"{JUDGE_DIFY_EVAL}@7")
        monkeypatch.setattr(denv, "_prompt_versions", {JUDGE_DIFY_EVAL: f"{JUDGE_DIFY_EVAL}@v7"}, raising=False)

        with denv.eval_trace("jd_001") as span:
            assert span is fake.spans[-1]

        case_span = fake.span_by_name("dify_eval:jd_001")
        assert case_span is not None
        assert case_span.kwargs["as_type"] == "span"
        tags = case_span.metadata()
        assert tags["eval_case_id"] == "jd_001"
        assert tags["eval_prompt_pin"] == f"{JUDGE_DIFY_EVAL}@7"
        import json

        assert json.loads(tags["eval_prompt_versions"])[JUDGE_DIFY_EVAL] == f"{JUDGE_DIFY_EVAL}@v7"
        assert tags["eval_run"] == denv.eval_run_name()
        assert case_span.exits, "span 必须闭环"

    def test_exception_inside_span_still_closes(self):
        fake = FakeLangfuse()
        activate(fake)
        with pytest.raises(RuntimeError, match="用例炸了"):
            with denv.eval_trace("jd_x"):
                raise RuntimeError("用例炸了")
        assert fake.span_by_name("dify_eval:jd_x").exits  # 失败用例的 trace 也闭环

    def test_span_start_failure_degrades_to_passthrough(self):
        """平台在跑中失联:起 span 失败只记 mirror_error,用例照常跑完(镜像不拦门禁)。"""
        fake = FakeLangfuse()
        activate(fake)
        fake.arm("start_as_current_observation", ConnectionError("exporter 挂了"))
        ran = []
        with denv.eval_trace("jd_x") as span:
            assert span is None
            ran.append(1)
        assert ran == [1]
        assert "jd_x" in (denv.mirror_error() or "")

    def test_live_trace_coordinates_recorded_for_mirror(self):
        fake = FakeLangfuse()
        activate(fake)
        with denv.eval_trace("jd_001") as span:
            pass
        assert denv._state["traces"]["jd_001"] == (span.trace_id, span.id)


class TestMetaAndFlush:
    def test_meta_section_without_ab_records_none_injection(self):
        assert denv.prompt_meta_section() == {
            "injection": None, "resolved_versions": {}, "langfuse_eval_run": None,
        }

    def test_meta_section_active_records_run_name(self):
        fake = FakeLangfuse()
        activate(fake)
        assert denv.prompt_meta_section()["langfuse_eval_run"] == denv.eval_run_name()

    def test_flush_inactive_returns_none(self):
        assert denv.flush_eval_traces() is None

    def test_flush_error_is_reported_not_raised(self):
        """flush 失败只影响平台侧证据完整,不该把跑完的用例改判失败。"""
        fake = FakeLangfuse()
        activate(fake)
        fake.arm("flush", OSError("exporter 挂了"))
        assert "OSError" in (denv.flush_eval_traces() or "")
        assert "OSError" in (denv.mirror_error() or "")

    def test_flush_success_returns_none(self):
        fake = FakeLangfuse()
        activate(fake)
        assert denv.flush_eval_traces() is None
        assert fake.flushes == 1
