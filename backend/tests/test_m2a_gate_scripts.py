"""M-2a 离线验证闸脚本(#55)的纯函数单测。

脚本本体(`scripts/extraction_dual_run.py` / `scripts/wf3_drift_gate.py`)的
价值在**裁决口径**:三断言怎么数、停线阈值卡在哪条边、Δ/档位翻转怎么算、
哨兵 60 怎么剔。这些纯函数在本文件钉死;真实跑(金标准双跑、wf3 实调)是
脚本 main 的事,不进 CI(CI 不调外部服务、不烧 credits)。

脚本不是包模块,按文件路径 importlib 装载(与 scripts/ 惯例一致)。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

BACKEND = Path(__file__).resolve().parent.parent


def _load_script(name: str):
    path = BACKEND / "scripts" / f"{name}.py"
    assert path.exists(), f"闸脚本缺失:{path}"
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# ================================================================ 双跑闸


class TestDualRunMetrics:
    @classmethod
    def setup_class(cls):
        cls.d = _load_script("extraction_dual_run")

    # ---- 造数据小工具 -------------------------------------------------
    @staticmethod
    def _quality_case(cid="c", *, quality="ok", pages=((0, "ok"),), skills=None,
                      key_sections=(), absent_sections=()):
        return {
            "id": cid, "group": "g0", "file": f"cases/{cid}.bin",
            "declared_mime": "application/pdf",
            "expected": {
                "outcome": "quality", "quality": quality,
                "pages": [{"index": i, "quality": q} for i, q in pages],
            },
            "expected_skill_hits": dict(skills or {}),
            "key_sections": list(key_sections),
            "absent_sections": list(absent_sections),
        }

    @staticmethod
    def _error_case(cid="c", *, error="CorruptedSource", message="文件损坏,无法解析"):
        return {
            "id": cid, "group": "g0", "file": f"cases/{cid}.bin",
            "declared_mime": "application/pdf",
            "expected": {"outcome": "error", "error": error, "message": message},
            "expected_skill_hits": {},
        }

    @staticmethod
    def _old(chars: int):
        return {"text": "T" * chars, "chars": chars, "error": None}

    @staticmethod
    def _new(*, raised=False, error_type=None, error_msg=None, quality="ok",
             pages=((0, "ok"),), body_chars=100, text="大数据开发 Spark"):
        return {"raised": raised, "error_type": error_type, "error_msg": error_msg,
                "quality": None if raised else quality,
                "pages": [] if raised else list(pages),
                "text": "" if raised else text,
                "body_chars": 0 if raised else body_chars,
                "sniffed_type": None if raised else "pdf"}

    def _score(self, case, old, new, hits_new: Dict[str, Optional[bool]]):
        return self.d.score_case(case, old, new, {k: None for k in hits_new}, hits_new)

    # ---- 断言②误杀 / 救援方向 ----------------------------------------
    def test_new_rejects_file_old_had_text_is_doc_kill(self):
        r = self._score(self._quality_case(skills={"大数据开发": True}),
                        self._old(100), self._new(raised=True, error_type="UnsupportedFormat",
                                                   error_msg="暂不支持该类型"),
                        {"大数据开发": None})
        assert r["doc_kill_new"] is True
        assert any("误杀(文件级)" in n for n in r["notes"])

    def test_new_empty_body_is_also_doc_kill(self):
        r = self._score(self._quality_case(), self._old(50), self._new(body_chars=0, text=""), {})
        assert r["doc_kill_new"] is True

    def test_rescue_direction_is_not_kill(self):
        """旧线空 + 新包出正文 = 救援(T2-3 治愈),不许算进误杀。"""
        r = self._score(self._quality_case(), self._old(0), self._new(), {})
        assert r["rescued"] is True and r["doc_kill_new"] is False

    def test_both_empty_no_text_case_is_neither_kill_nor_rescue(self):
        """扫描件:期望 no_text、两侧皆空正文——方向正确,两计数都不加。"""
        case = self._quality_case(quality="no_text", pages=((0, "no_text"),))
        r = self._score(case, self._old(0), self._new(quality="no_text",
                                                      pages=((0, "no_text"),),
                                                      body_chars=0, text="<<<page:0>>>"), {})
        assert r["doc_kill_new"] is False and r["rescued"] is False
        assert r["quality_match"] is True  # 三态一致(no_text 也是判对)

    # ---- 断言③三态:聚合+逐页必须全一致 --------------------------------
    def test_tristate_requires_per_page_match_too(self):
        case = self._quality_case(quality="ok", pages=((0, "ok"), (1, "ok")))
        r = self._score(case, self._old(100),
                        self._new(quality="ok", pages=((0, "ok"), (1, "degraded"))), {})
        assert r["quality_match"] is False

    # ---- 断言①技能:None ≠ 误杀;False 才是 ----------------------------
    def test_skill_none_is_miss_not_kill(self):
        r = self._score(self._quality_case(skills={"Go": True}), self._old(10),
                        self._new(text="无关正文"), {"Go": None})
        assert any("期望命中" in n for n in r["notes"])
        assert not any("误杀(技能级)" in n for n in r["notes"])

    def test_skill_false_is_kill(self):
        r = self._score(self._quality_case(skills={"大数据开发": True}), self._old(10),
                        self._new(text="无关正文"), {"大数据开发": False})
        assert any("误杀(技能级)" in n for n in r["notes"])

    # ---- 错误合同:类型+文案逐字 --------------------------------------
    def test_error_contract_hit(self):
        case = self._error_case()
        r = self._score(case, self._old(0),
                        self._new(raised=True, error_type="CorruptedSource",
                                  error_msg="文件损坏,无法解析"), {})
        assert r["error_contract_match"] is True

    def test_error_contract_message_mismatch(self):
        case = self._error_case(message="文件损坏,无法解析")
        r = self._score(case, self._old(0),
                        self._new(raised=True, error_type="CorruptedSource",
                                  error_msg="文件坏了"), {})
        assert r["error_contract_match"] is False

    def test_error_contract_no_raise(self):
        case = self._error_case()
        r = self._score(case, self._old(0), self._new(), {})
        assert r["error_contract_match"] is False

    # ---- sections 合同(大小写不敏感)---------------------------------
    def test_section_violations(self):
        case = self._quality_case(key_sections=["大数据开发", "MISSING_KEY"],
                                  absent_sections=["Spark"])
        r = self._score(case, self._old(100), self._new(), {})
        assert any("MISSING_KEY" in v for v in r["section_violations"])
        assert any("Spark" in v for v in r["section_violations"])

    # ---- aggregate:阈值边界钉死(§8 裁决数字)-------------------------
    def _batch(self, n_total: int, n_ok: int):
        """n_total 个 quality 件,前 n_ok 个三态全一致,其余逐页错位。"""
        recs = []
        for i in range(n_total):
            pages_new = ((0, "ok"),) if i < n_ok else ((0, "degraded"),)
            recs.append(self._score(self._quality_case(cid=f"c{i}"),
                                    self._old(100), self._new(pages=pages_new), {}))
        return recs

    def test_tristate_boundary_23_of_24_pass_22_fail(self):
        assert self.d.aggregate(self._batch(24, 23))["assertions"]["tristate"]["pass"] is True
        assert self.d.aggregate(self._batch(24, 22))["assertions"]["tristate"]["pass"] is False

    def test_skill_hit_must_be_perfect(self):
        recs = [self._score(self._quality_case(cid="c0"), self._old(10), self._new(), {})]
        for i in range(1, 16):
            got = None if i == 5 else True  # 恰一件未命中(判 None,不算误杀)
            recs.append(self._score(self._quality_case(cid=f"c{i}", skills={"大数据开发": True}),
                                    self._old(10), self._new(), {"大数据开发": got}))
        agg = self.d.aggregate(recs)  # 15/16 命中
        assert agg["assertions"]["skill_hit"]["pass"] is False
        assert agg["gate_pass"] is False

    def test_one_kill_stops_gate(self):
        recs = self._batch(3, 3)
        recs.append(self._score(self._quality_case(cid="kill"), self._old(100),
                                self._new(raised=True, error_type="CorruptedSource",
                                          error_msg="x"), {}))
        assert self.d.aggregate(recs)["assertions"]["false_kill"]["pass"] is False

    def test_gate_pass_needs_all_clean(self):
        recs = self._batch(4, 4) + [
            self._score(self._error_case(cid="e0"), self._old(0),
                        self._new(raised=True, error_type="CorruptedSource",
                                  error_msg="文件损坏,无法解析"), {})]
        agg = self.d.aggregate(recs)
        assert agg["gate_pass"] is True
        assert agg["assertions"]["error_contract"]["detail"] == "1/1"

    def test_skill_mismatch_is_reference_not_gate(self):
        """期望 False 实测 None:记参考不符,不动三断言。"""
        recs = self._batch(2, 2)
        recs.append(self._score(self._quality_case(cid="x", skills={"Go": False}),
                                self._old(10), self._new(), {"Go": None}))
        agg = self.d.aggregate(recs)
        assert agg["skill_mismatches"] == 1
        assert agg["assertions"]["skill_hit"]["measured"] == 1.0  # 无 True 标注 → 空真
        assert agg["gate_pass"] is True

    # ---- 报告渲染含硬钉阈值与结论 ------------------------------------
    def test_report_states_thresholds_and_ruling(self):
        manifest = {"version": 1, "cases": []}
        recs = self._batch(24, 23)
        agg = self.d.aggregate(recs)
        meta = {"generated_at": "now", "cases_dir": "d", "n_cases": 24,
                "extraction_version": "1", "pypdf2_version": "x"}
        md = self.d.render_markdown(manifest, recs, agg, meta)
        assert "硬钉" in md and "100.00%" in md and "95.00%" in md
        assert "✅" in md
        bad = self.d.aggregate(self._batch(24, 22))
        md2 = self.d.render_markdown(manifest, recs, bad, meta)
        assert "停线" in md2 and "人工裁决" in md2

    def test_skill_fields_all_required(self):
        case = self._quality_case(skills={"A": True, "B": False})
        f = self.d.skill_fields(case)
        assert f == {"skills_detail": [{"name": "A", "required": True},
                                       {"name": "B", "required": True}]}

    def test_csv_renders_all_cases(self):
        recs = [self._score(self._quality_case(cid="a"), self._old(10), self._new(), {})]
        csv_text = self.d.render_case_csv(recs)
        assert csv_text.splitlines()[0].startswith("id,group")
        assert "a" in csv_text


# ================================================================ wf3 漂移闸


class TestDriftGate:
    @classmethod
    def setup_class(cls):
        cls.g = _load_script("wf3_drift_gate")
        cases_dir = BACKEND / "evals" / "extraction_cases"
        import json as _json
        cls.manifest = _json.loads((cases_dir / "extraction_cases.json").read_text(encoding="utf-8"))
        cls.cases_dir = cases_dir

    # ---- 选样 ---------------------------------------------------------
    def test_gold_selection_is_18_with_rationale(self):
        sel = self.g.build_gold_selection(self.manifest, self.cases_dir)
        items = sel["items"]
        assert len(items) == 18
        by_group: Dict[str, int] = {}
        for it in items:
            by_group[it["group"]] = by_group.get(it["group"], 0) + 1
            assert it["reason"] and it["case_file"]
        assert by_group == {"wps_fragment": 5, "encoding": 6, "docx": 5, "corrupt": 2}
        assert "构造样本" in sel["disclaimer"] and "from-db" in sel["disclaimer"]
        # corrupt 组只取 2 件 quality(假扩展名接管件),error 件不入漂移闸
        ids = {it["case_id"] for it in items}
        assert "ex_g5_fake_doc_is_docx_002" in ids and "ex_g5_fake_txt_is_pdf_004" in ids
        assert not any("truncated" in i or "real_doc" in i for i in ids)

    def test_job_name_mapping(self):
        assert self.g._skill_to_job_name({"expected_skill_hits": {"大数据开发": True}}) == "大数据开发工程师"
        assert self.g._skill_to_job_name({"expected_skill_hits": {"Java": True}}) == "Java后端开发工程师"
        assert self.g._skill_to_job_name({"expected_skill_hits": {"React": True}}) == "前端开发工程师"
        # 只有 False 标注不算方向信号
        assert self.g._skill_to_job_name({"expected_skill_hits": {"Java": False}}) == "软件工程师"
        assert self.g._skill_to_job_name({}) == "软件工程师"

    def _row(self, i, score, *, fpath=None, created="2026-01-01T00:00:00", name=None):
        return {
            "id": f"row{i}", "original_filename": name or f"{i}.pdf",
            "file_path": fpath if fpath is not None else f"/uploads/{i}.pdf",
            "candidate_position": "后端工程师", "total_score": score, "created_at": created,
        }

    def test_db_selection_nearline_dedup_and_floor(self):
        rows = [self._row(i, 60 + (i % 9) + 1) for i in range(20)]
        # 重复档案:最新记录(61)让位取代旧记录(88,贴线半径外)
        dup_path = rows[2]["file_path"]
        rows.append(self._row(90, 88, fpath=dup_path, created="2020-01-01"))
        rows.append(self._row(91, 61, fpath=dup_path, created="2026-06-01", name="dup"))
        rows.append(self._row(92, 30, fpath=None))          # 无档案文件,出局
        out = self.g.select_db_rows(rows)
        assert len(out) <= self.g.SELECT_MAX
        margins = [it["saved_margin"] for it in out]
        assert margins == sorted(margins)                       # 贴线升序
        assert all(m <= self.g.NEAR_LINE_MARGIN for m in margins)
        dup = [it for it in out if it["file_path"] == dup_path]
        assert len(dup) == 1 and dup[0]["saved_score"] == 61.0  # 取最新一条,旧的不重出
        assert out[0]["case_id"].startswith("db_")

    def test_db_selection_insufficient_refuses(self):
        with pytest.raises(ValueError, match="不足"):
            self.g.select_db_rows([self._row(i, 61) for i in range(5)])

    # ---- 分类/统计 ----------------------------------------------------
    def test_classify_directions(self):
        c = self.g.classify_case("", "新正文", {}, {"ok": True}, None, 70, None, None)
        assert c["class"] == "rescue" and c["new_score"] == 70 and c["old_score"] is None
        c = self.g.classify_case("旧正文", "新正文", {"ok": True}, {"ok": True}, 70, 72, None, None)
        assert c["class"] == "paired"
        c = self.g.classify_case("旧正文", "", {"ok": True}, {}, 70, None, None, "CorruptedSource")
        assert c["class"] == "regress"
        c = self.g.classify_case("", "", {}, {}, None, None, None, None)
        assert c["class"] == "unscorable"

    def test_parse_fail_sentinel_detection(self):
        from types import SimpleNamespace as NS
        hit = NS(evaluation_metrics=[NS(reason=self.g.PARSE_FAIL_REASON, name="综合评价")])
        clean = NS(evaluation_metrics=[NS(reason="学历符合", name="学历")])
        assert self.g.is_parse_failed(hit) is True
        assert self.g.is_parse_failed(clean) is False

    def _paired(self, cid, old, new):
        return {"item": {"case_id": cid}, "class": "paired", "old_score": old, "new_score": new,
                "old_chars": 300, "new_chars": 300}

    def test_stats_mean_and_flip(self):
        st = self.g.compute_stats([self._paired("a", 70.0, 72.0), self._paired("b", 65.0, 67.0)])
        assert st["n_paired"] == 2 and st["mean_delta"] == 2.0 and st["n_flips"] == 0

    def test_stop_line_strict_boundaries(self):
        # |Δ均值| = 5.0 恰线 → 不停;>5 → 停
        ok = self.g.compute_stats([self._paired("a", 70.0, 75.0), self._paired("b", 66.0, 71.0)])
        assert self.g.drift_verdict(ok)[0] == "PASS"
        bad = self.g.compute_stats([self._paired("a", 70.0, 75.1)])
        assert self.g.drift_verdict(bad)[0] == "STOP"
        # 翻转率:1/50 = 2.0% 恰线 → 不停;1/40 = 2.5% → 停
        edge = [self._paired("p", 70.0, 70.0) for _ in range(49)]
        assert self.g.drift_verdict(self.g.compute_stats(edge + [self._paired("f", 61.0, 59.0)]))[0] == "PASS"
        edge2 = [self._paired("p", 70.0, 70.0) for _ in range(39)]
        v = self.g.drift_verdict(self.g.compute_stats(edge2 + [self._paired("f", 61.0, 59.0)]))
        assert v[0] == "STOP" and any("翻转率" in r for r in v[1])

    def test_zero_paired_inconclusive(self):
        v = self.g.drift_verdict(self.g.compute_stats([
            {"item": {"case_id": "x"}, "class": "rescue", "old_score": None, "new_score": 70}]))
        assert v[0] == "INCONCLUSIVE"

    def test_regress_counts_as_stop(self):
        st = self.g.compute_stats([self._paired("a", 70.0, 70.0),
                                   {"item": {"case_id": "r"}, "class": "regress",
                                    "old_score": None, "new_score": None}])
        v = self.g.drift_verdict(st)
        assert v[0] == "STOP" and any("regress" in r for r in v[1])

    # ---- 前置闸与报告 -------------------------------------------------
    def test_prereq_requires_dual_run_pass(self, tmp_path):
        ok, msg = self.g.check_dual_run_prereq(tmp_path)
        assert ok is False and "先跑" in msg
        (tmp_path / "extraction_dual_run_1.json").write_text(
            json.dumps({"aggregate": {"gate_pass": True}}), encoding="utf-8")
        assert self.g.check_dual_run_prereq(tmp_path)[0] is True
        (tmp_path / "extraction_dual_run_2.json").write_text(
            json.dumps({"aggregate": {"gate_pass": False}}), encoding="utf-8")
        ok2, msg2 = self.g.check_dual_run_prereq(tmp_path)
        assert ok2 is False and "gate_pass=False" in msg2

    def test_report_states_hardcoded_lines(self):
        sel = self.g.build_gold_selection(self.manifest, self.cases_dir)
        cases = [self._paired("c", 70.0, 71.0) for _ in range(3)]
        stats = self.g.compute_stats(cases)
        meta = {"generated_at": "now", "concurrency": 3, "dry_run": False,
                "selection_path": "s.json", "prereq": "ok", "prompt_name": "resume.evaluate_model",
                "prompt_source": "langfuse", "prompt_chars": 123}
        md = self.g.render_markdown(sel, cases, stats, ("PASS", []), meta)
        assert "硬钉" in md and "构造样本" in md and "| 件 | 类 |" in md
        assert "5.0" in md and "2%" in md  # 两条停线阈值回显
        md2 = self.g.render_markdown(sel, cases, stats, ("STOP", ["档位翻转率超标"]), meta)
        assert "停线" in md2 and "人工裁决" in md2

    def test_sentinel_flags_surface_for_exclusion(self):
        """旧侧解析失败兜底 60(判合格)、新侧真评 20(不合格)——若无哨兵标记,
        这就是一条假翻转。classify_case 必须把 old_parse_fail 透出来,供 run_live 降级。"""
        cls = self.g.classify_case("旧正文", "新正文",
                                   {"parse_failed": True}, {"parse_failed": False},
                                   60.0, 20.0, None, None)
        assert cls["old_parse_fail"] is True and cls["new_parse_fail"] is False
        # run_live 正是据此把该件 class 改 unscorable,drift_verdict 便不再数它的翻转
        cls["class"] = "unscorable"  # 模拟 run_live 的降级
        st = self.g.compute_stats([{**cls, "item": {"case_id": "x"},
                                    "old_chars": 10, "new_chars": 10}])
        assert st["n_paired"] == 0 and st["n_flips"] == 0
        assert self.g.drift_verdict(st)[0] == "INCONCLUSIVE"  # 无成对样本→交人工,不误判通过

    def test_replay_roundtrip(self, tmp_path):
        sel = self.g.build_gold_selection(self.manifest, self.cases_dir)
        # 造 run 落盘的 JSON(schema 与 _emit 一致),再 replay 复原
        cases = [{k: v for k, v in self._paired(it["case_id"], 70.0, 71.0).items() if k != "item"}
                 | {"case_id": it["case_id"]} for it in sel["items"]]
        results = {"kind": "wf3_drift", "issue": "#55",
                   "meta": {"selection_path": str(tmp_path / "sel.json"), "generated_at": "g"},
                   "stats": self.g.compute_stats([self._paired(it["case_id"], 70.0, 71.0)
                                                  for it in sel["items"]]),
                   "cases": cases}
        (tmp_path / "sel.json").write_text(json.dumps(sel, ensure_ascii=False), encoding="utf-8")
        rp = tmp_path / "res.json"
        rp.write_text(json.dumps(results, ensure_ascii=False), encoding="utf-8")
        sel2, cases2, stats2, meta2 = self.g.replay_results(rp)
        assert len(cases2) == 18
        assert all("item" in c and "case_id" in c for c in cases2)
        assert stats2["n_paired"] > 0
