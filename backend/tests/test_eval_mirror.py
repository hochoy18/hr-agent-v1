"""评估镜像单测(Issue #20 AC2/AC3/AC4,离线,假 client)。

钉的是 shim `dify_eval_env.py` 的镜像面:
- datasets 初建形状与 item 确定性 id(重复 run 不堆条目);
- run 名 `<suite>-<label>-<UTC>`;
- 三套件分数映射(jd-generate 四线含 arena_winner CATEGORICAL;jd-parse;dify-deepeval)
  ——score 名 = 报告字段名,门禁「逐指标一致」按名对账;
- 旧版 A/B 数据进同 item trace 的 metadata(不进 score);
- experiment 属性直写(evaluation 环境,不走会强改环境的 SDK propagate 通道);
- **故障注入**:平台失联/写入失败 → 记 mirror_error、永不抛、不连坐其余 case。

平台真实语义(run 合成、dataset_run_id join)不归离线假件管——活体验证在
scripts/test_langfuse_p6_eval_mirror.py;本文件绿 ≠ 平台对账绿。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE / "dify_deepeval"))

import dify_eval_env as denv  # noqa: E402
from dify_eval_env_fake import FakeLangfuse  # noqa: E402

from langfuse import LangfuseOtelSpanAttributes as A  # noqa: E402


@pytest.fixture(autouse=True)
def hermetic(monkeypatch):
    monkeypatch.delenv(denv.ENV_PROMPT, raising=False)
    monkeypatch.delenv(denv.ENV_EVAL_TRACE, raising=False)
    monkeypatch.delenv(denv.ENV_EVAL_TRACE_LEGACY, raising=False)
    monkeypatch.setattr(denv, "_prompt_versions", {}, raising=False)
    denv.reset_eval_mirror_state()
    yield
    denv.reset_eval_mirror_state()


JD_ITEMS = [
    {"id": "jg_001", "input": "帮我写后端JD", "expected_output": "rubric text",
     "metadata": {"category": "技术", "tags": ["salaried"]}},
    {"id": "jg_002", "input": "写运营JD", "expected_output": "r2",
     "metadata": {"category": "运营", "tags": []}},
]

JD_ROW_1 = {
    "case_id": "jg_001", "category": "技术", "new_source": "registry@2",
    "has_outputs": True, "skipped_infra": False, "case_pass": True,
    "new_format_pass": True, "new_compliance_pass": True, "new_fidelity_pass": True,
    "old_format_pass": False, "old_compliance_pass": True,
    "new_rule_score": 0.92, "old_rule_score": 0.71,
    "alignment_score": 0.91, "rubric_score": 0.83, "compliance_score": 0.97,
    "arena_winner": "new", "new_chars": 1200, "old_chars": 800,
    "new_latency_s": 3.2, "old_latency_s": 2.1,
    "new_output": "新版全文", "old_output": "旧版全文",
}

JD_ROW_2 = {
    "case_id": "jg_002", "category": "运营", "new_source": "const",
    "has_outputs": True, "skipped_infra": False, "case_pass": False,
    "alignment_score": None,  # 裁判关了就不该有这行分
    "rubric_score": 0.5, "compliance_score": 0.6, "arena_winner": "tie",
    "new_output": "N2", "old_output": "O2",
}

JD_SUMMARY = {
    "executed": 2, "case_pass_rate": 0.5, "compliance_pass_rate": 1.0,
    "format_pass_rate": 1.0, "avg_alignment": 0.91, "arena_new_win_rate": 0.5,
    "fidelity_pass_rate": 1.0, "avg_rubric": 0.665, "avg_compliance_judge": 0.785,
    "avg_new_rule_score": 0.92, "avg_old_rule_score": 0.71,
    "old_format_pass_rate": 0.5, "old_compliance_pass_rate": 1.0,
    "arena_new_wins": 1, "arena_old_wins": 0, "arena_ties": 1, "arena_ran": 2,
    "skipped_infra": 0,
}


def boot(dataset=denv.DATASET_JD_GENERATE, items=None, label="canary"):
    fake = FakeLangfuse()
    err = denv.init_eval_langfuse(
        dataset=dataset, items=JD_ITEMS if items is None else items, label=label, client=fake
    )
    assert err is None, err
    return fake


class TestDatasetsInit:
    def test_item_shape_and_deterministic_ids(self):
        fake = boot()
        assert {i["id"] for i in fake.items_written} == {
            denv._stable_item_id(denv.DATASET_JD_GENERATE, "jg_001"),
            denv._stable_item_id(denv.DATASET_JD_GENERATE, "jg_002"),
        }
        first = next(i for i in fake.items_written if i["metadata"]["category"] == "技术")
        assert first["input"] == "帮我写后端JD"
        assert first["expected_output"] == "rubric text"

    def test_reinit_same_dataset_is_idempotent(self):
        boot()
        run = denv.eval_run_name()
        fake2 = FakeLangfuse()
        err = denv.init_eval_langfuse(
            dataset=denv.DATASET_JD_GENERATE, items=JD_ITEMS, label="prod", client=fake2
        )
        assert err is None
        assert denv.eval_run_name() == run  # 同会话不换 run
        assert fake2.items_written == [] and fake2.spans == []  # 不重写不另起 client 调用

    def test_item_id_scoped_by_dataset(self):
        assert denv._stable_item_id("jd-parse", "jp_a") != denv._stable_item_id(
            "dify-deepeval", "jp_a"
        )

    def test_run_name_shape(self):
        boot(label="v24")
        assert re.fullmatch(
            r"jd-generate-query-v24-\d{8}_\d{6}", denv.eval_run_name()
        )

    def test_empty_items_rejected_soft(self):
        """controller 侧空集=用例集读取失败:软拒不激活——挂了也是每条 case
        "不在 dataset items",与其形同虚设,不如把错误摆在 mirror_error 里。"""
        fake = FakeLangfuse()
        err = denv.init_eval_langfuse(dataset=denv.DATASET_JD_PARSE, items=[], client=fake)
        assert err and "items 为空" in err
        assert denv.eval_langfuse_active() is False
        assert fake.items_written == []
        assert denv.mirror_error() == err

    def test_attach_only_activates_without_item_writes(self):
        """xdist worker 会话挂名(attach_only):不写 items,run 名/坐标照挂。"""
        fake = FakeLangfuse()
        err = denv.init_eval_langfuse(
            dataset=denv.DATASET_JD_PARSE, items=[], attach_only=True, client=fake
        )
        assert err is None
        assert denv.eval_langfuse_active() is True
        assert fake.items_written == []
        assert denv.eval_run_name() is not None


class TestMirrorRun:
    def test_per_case_trace_and_experiment_attrs(self):
        fake = boot()
        fake.spans.clear()
        err = denv.mirror_eval_traces([JD_ROW_1], JD_SUMMARY)
        assert err is None
        span = fake.span_by_name("eval_run:jg_001")
        assert span is not None
        assert span.kwargs["input"] == "帮我写后端JD"
        assert span.kwargs["output"] == "新版全文"  # 新版输出走 span output
        attrs = span.attributes
        assert attrs[A.EXPERIMENT_ID] == denv._state["experiment_id"]
        assert attrs[A.EXPERIMENT_NAME] == denv.eval_run_name()
        assert attrs[A.EXPERIMENT_DATASET_ID] == denv._state["dataset_id"]
        assert attrs[A.EXPERIMENT_ITEM_ID] == denv._stable_item_id(
            denv.DATASET_JD_GENERATE, "jg_001"
        )
        assert attrs[A.EXPERIMENT_ITEM_ROOT_OBSERVATION_ID] == span.id
        assert json.loads(attrs[A.EXPERIMENT_ITEM_EXPECTED_OUTPUT]) == "rubric text"
        assert json.loads(attrs[A.EXPERIMENT_ITEM_METADATA])["category"] == "技术"
        assert attrs[A.ENVIRONMENT] == denv.EVAL_ENVIRONMENT  # AC1:evaluation,不是 sdk-experiment

    def test_four_line_scores_named_as_report_fields(self):
        fake = boot()
        assert denv.mirror_eval_traces([JD_ROW_1], None) is None
        by_name = {s["name"]: s for s in fake.scores}
        assert by_name["alignment_score"]["value"] == 0.91
        assert by_name["alignment_score"]["data_type"] == "NUMERIC"
        assert by_name["rubric_score"]["value"] == 0.83
        assert by_name["compliance_score"]["value"] == 0.97
        assert by_name["arena_winner"]["value"] == "new"
        assert by_name["arena_winner"]["data_type"] == "CATEGORICAL"  # AC3 点名
        # 四线之外的行字段不挂分(进 metadata);布尔不算数值分
        assert not {"case_pass", "new_rule_score", "old_rule_score"} & set(by_name)
        target = by_name["arena_winner"]
        span = fake.span_by_name("eval_run:jg_001")
        assert (target["trace_id"], target["observation_id"]) == (span.trace_id, span.id)
        assert target["environment"] == denv.EVAL_ENVIRONMENT

    def test_old_ab_data_lands_in_trace_metadata(self):
        """AC3:旧版 A/B 数据挂同 item trace 的 metadata(不是 score、不是另起 trace)。"""
        fake = boot()
        denv.mirror_eval_traces([JD_ROW_1], None)
        meta = fake.span_by_name("eval_run:jg_001").metadata()
        assert meta["old_output"] == "旧版全文"
        assert meta["old_rule_score"] == 0.71
        assert meta["old_format_pass"] is False
        assert meta["old_latency_s"] == 2.1
        assert "new_output" not in meta  # 走 output,不在 metadata 重复
        assert meta["eval_run"] == denv.eval_run_name()

    def test_none_scores_skipped(self):
        fake = boot()
        denv.mirror_eval_traces([JD_ROW_2], None)
        names = {s["name"]: s for s in fake.scores}
        assert "alignment_score" not in names  # None 不冒充 0 分
        assert names["arena_winner"]["value"] == "tie"

    def test_summary_scores_join_dataset_run(self):
        fake = boot()
        denv.mirror_eval_traces([JD_ROW_1], JD_SUMMARY)
        agg = [s for s in fake.scores if "dataset_run_id" in s]
        assert {s["name"] for s in agg} == set(denv._SUMMARY_SCORES[denv.DATASET_JD_GENERATE])
        align = next(s for s in agg if s["name"] == "avg_alignment")
        assert align["value"] == pytest.approx(0.91)
        assert align["data_type"] == "NUMERIC"
        assert align["dataset_run_id"] == denv._state["experiment_id"]
        assert align["environment"] == denv.EVAL_ENVIRONMENT
        assert "trace_id" not in align  # run 级分挂 dataset_run,不伪装成 case 级

    def test_live_trace_cross_reference(self):
        fake = boot()
        with denv.eval_trace("jg_001"):
            pass
        denv.mirror_eval_traces([JD_ROW_1], None)
        meta = fake.span_by_name("eval_run:jg_001").metadata()
        live_trace, _ = denv._state["traces"]["jg_001"]
        assert meta["live_trace_id"] == live_trace

    def test_mirrored_count_and_state_section(self):
        boot()
        denv.mirror_eval_traces([JD_ROW_1, JD_ROW_2], JD_SUMMARY)
        state = denv.eval_mirror_state()
        assert state["mirrored_cases"] == 2
        assert state["items"] == 2
        assert state["run_name"] == denv.eval_run_name()
        assert state["environment"] == "evaluation"


class TestMirrorSuiteMappings:
    def test_jd_parse_scores(self):
        fake = boot(dataset=denv.DATASET_JD_PARSE, items=[
            {"id": "jp_a", "input": "原文", "expected_output": {"job_title": {"eq": "工程师"}},
             "metadata": {"tags": ["core"]}},
        ])
        row = {
            "case_id": "jp_a", "case_pass": True, "rule_score": 0.8,
            "judge_scores": [0.9, 0.7, 0.8], "fallback_hits": 2,
            "format_violations": [], "raw_len_avg": 640, "llm_ms_avg": 3100.0,
        }
        assert denv.mirror_eval_traces([row], {"executed": 1, "pass_rate": 1.0}) is None
        by_name = {s["name"]: s for s in fake.scores}
        assert by_name["rule_score"]["value"] == 0.8
        assert by_name["judge_score"]["value"] == pytest.approx(0.8)
        assert by_name["judge_score"]["data_type"] == "NUMERIC"
        assert by_name["case_pass"]["data_type"] == "BOOLEAN"
        assert by_name["fallback_hits"]["value"] == 2

    def test_dify_scores_include_rule_breakdown_and_outcome(self):
        fake = boot(dataset=denv.DATASET_DIFY_DEEPEVAL, items=[
            {"id": "jd_001", "input": {"query": "q", "inputs": {}},
             "expected_output": {"expected_keywords": ["k"]}, "metadata": {"tags": []}},
        ])
        row = {
            "case_id": "jd_001", "outcome": "passed", "judge_score": 0.85,
            "rule_scores": {"format": 1.0, "keywords": 0.5}, "duration_seconds": 4.2,
        }
        assert denv.mirror_eval_traces([row], {"pass_rate": 1.0, "executed_cases": 1}) is None
        by_name = {s["name"]: s for s in fake.scores if "dataset_run_id" not in s}
        assert by_name["judge_score"]["value"] == 0.85
        assert by_name["format"]["value"] == 1.0
        assert by_name["keywords"]["value"] == 0.5
        assert by_name["outcome"]["value"] == "passed"
        assert by_name["outcome"]["data_type"] == "CATEGORICAL"
        # dataset 无 item 的行(如自检出备用例)不镜像,但记错误不抛
        err = denv.mirror_eval_traces([{"case_id": "ghost"}], None)
        assert err and "ghost" in err


class TestBoolNotNumeric:
    """bool 是 int 子类:True 混进 NUMERIC 就是 1.0 假分数——三个面同口径排除。"""

    def test_jd_generate_bool_field_skipped(self):
        fake = boot(items=JD_ITEMS)
        denv.mirror_eval_traces(
            [dict(JD_ROW_1, alignment_score=True, rubric_score=False)], None
        )
        names = {s["name"]: s for s in fake.scores}
        assert "alignment_score" not in names and "rubric_score" not in names
        assert names["compliance_score"]["value"] == 0.97  # 其余数值分不受影响
        assert names["arena_winner"]["value"] == "new"  # 四线仍在

    def test_jd_parse_bool_excluded_from_judge_mean(self):
        fake = boot(dataset=denv.DATASET_JD_PARSE, items=[
            {"id": "jp_b", "input": "原文", "expected_output": None, "metadata": {}},
        ])
        denv.mirror_eval_traces(
            [{"case_id": "jp_b", "case_pass": True, "rule_score": 0.8,
              "judge_scores": [True, 0.8]}],
            None,
        )
        by_name = {s["name"]: s for s in fake.scores}
        assert by_name["judge_score"]["value"] == pytest.approx(0.8)  # 不含 True→1.0

    def test_dify_rule_bool_excluded(self):
        fake = boot(dataset=denv.DATASET_DIFY_DEEPEVAL, items=[
            {"id": "jd_002", "input": {"query": "q", "inputs": {}},
             "expected_output": None, "metadata": {}},
        ])
        denv.mirror_eval_traces(
            [{"case_id": "jd_002", "rule_scores": {"complete": True, "hit": 0.5}}], None
        )
        names = {s["name"] for s in fake.scores}
        assert "complete" not in names and "hit" in names

    def test_summary_bool_value_skipped(self):
        """summary 面同口径:True 冒充 case_pass_rate=1.0 必须被跳过,其余 run 级分不受累。"""
        fake = boot(items=JD_ITEMS)
        denv.mirror_eval_traces([JD_ROW_1], dict(JD_SUMMARY, case_pass_rate=True))
        agg = {s["name"] for s in fake.scores if "dataset_run_id" in s}
        assert "case_pass_rate" not in agg
        assert "avg_alignment" in agg


class TestMirrorStampLine:
    """三套件 conftest 共用的盖章行(print_mirror_summary 单源):只盖已验证的事实。"""

    def test_active_stamp(self, capsys):
        denv.print_mirror_summary(
            {"dataset": "jd-parse", "run_name": "jd-parse-live-20261211_000000",
             "mirrored_cases": 3, "items": 19},
            None,
        )
        assert (
            "[langfuse mirror] evaluation｜dataset=jd-parse"
            "｜run=jd-parse-live-20261211_000000｜镜像 3/19 条"
        ) in capsys.readouterr().out

    def test_error_warn_line_without_fabricated_stamp(self, capsys):
        denv.print_mirror_summary(None, "平台失联")
        out = capsys.readouterr().out
        assert "[warn] langfuse mirror:平台失联" in out
        assert "[langfuse mirror]" not in out

    def test_quiet_when_nothing_to_say(self, capsys):
        denv.print_mirror_summary(None, None)
        assert capsys.readouterr().out == ""


class TestFaultInjection:
    """AC4:平台失联/写入失败 → 记 mirror_error,门禁照跑不误——镜像函数永不抛。"""

    def test_inactive_mirror_is_silent_none(self):
        assert denv.mirror_eval_traces([JD_ROW_1], JD_SUMMARY) is None
        assert denv.mirror_error() is None

    def test_score_write_failure_recorded_not_raised(self):
        fake = boot()
        fake.arm("create_score", ConnectionError("写入失败"))
        err = denv.mirror_eval_traces([JD_ROW_1], JD_SUMMARY)
        assert err and "ConnectionError" in err
        assert "ConnectionError" in denv.mirror_error()

    def test_trace_failure_does_not_kill_case_loop(self):
        fake = boot()
        fake.arm_after("start_as_current_observation", OSError("平台中途失联"), succeed_first=1)
        err = denv.mirror_eval_traces([JD_ROW_1, JD_ROW_2], None)
        assert err and "jg_002" in err
        assert denv._state["mirrored"] == 1  # 第一条已镜像,第二条失联不连坐
        # 已成的 case 分数仍挂上
        assert any(s["name"] == "alignment_score" for s in fake.scores)

    def test_flush_failure_after_mirror_recorded(self):
        fake = boot()
        denv.mirror_eval_traces([JD_ROW_1], None)
        fake.arm("flush", OSError("queue 挂了"))
        assert denv.mirror_eval_traces([], {"executed": 2}) is None  # 无 case 无 summary 分失败
        err = denv.flush_eval_traces()
        assert err and "OSError" in err and "OSError" in denv.mirror_error()

    def test_missing_span_privates_recorded_not_raised(self, monkeypatch):
        """SDK 私有耦合断链(假 span 没有 _otel_span):记错、跳过该 case,不炸门禁。"""
        fake = boot()

        class _NoPrivates:
            id = "obs-x"
            trace_id = "trace-x"

        import contextlib

        @contextlib.contextmanager
        def _fake_saco(**kw):
            yield _NoPrivates()

        monkeypatch.setattr(fake, "start_as_current_observation", _fake_saco)
        err = denv.mirror_eval_traces([JD_ROW_1], None)
        assert err and "_otel_span" in err
        assert denv._state["mirrored"] == 0

    def test_mirror_error_survives_init_partial_failure(self):
        """init 里个别 item 失败:镜像照常激活,个别失败进 mirror_error(不冒充全绿)。"""
        fake = FakeLangfuse()
        fake.arm_times("create_dataset_item", RuntimeError("单条被平台拒"), times=1)
        err = denv.init_eval_langfuse(
            dataset=denv.DATASET_JD_GENERATE, items=JD_ITEMS, label="canary", client=fake
        )
        assert err is None and denv.eval_langfuse_active() is True
        assert "写入失败" in denv.mirror_error()

    def test_failed_init_retry_does_not_taint_healthy_mirror(self):
        """init 失败后换好 client 重试成功:残留 init_error 不得毒化健康镜像(假红)。"""
        bad = FakeLangfuse()
        bad.arm("auth_check", ConnectionError("平台失联"))
        err = denv.init_eval_langfuse(
            dataset=denv.DATASET_JD_GENERATE, items=JD_ITEMS, label="canary", client=bad
        )
        assert err and "失联" in err and not denv.eval_langfuse_active()
        good = boot()  # 同一数据集重试,init 成功
        assert denv.eval_langfuse_active() is True
        assert denv.mirror_error() is None  # 修复前:早先失败被抄进新态 → 假红
        assert good.items_written

    def test_gate_semantics_mirror_never_raises(self):
        """终极形状断言:任何注入组合下 mirror/flush/eval_trace 都只回值,不抛。"""
        fake = boot()
        for method in (
            "create_score",
            "start_as_current_observation",
            "flush",
        ):
            fake.arm(method, ConnectionError(f"{method} down"))
            with pytest.raises(ZeroDivisionError):  # 用例异常必须原样穿过 eval_trace
                with denv.eval_trace("jg_001"):
                    1 / 0
            denv.mirror_eval_traces([JD_ROW_1, JD_ROW_2], JD_SUMMARY)
            denv.flush_eval_traces()
            fake.fail.clear()
        assert denv.mirror_error()
