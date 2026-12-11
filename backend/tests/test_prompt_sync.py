"""接缝 ① 单测:同步引擎的幂等、git_sha tag(Issue #3)与漂移校验(Issue #7)。

fake registry 以内存字典 + monkeypatch ``mlflow.genai`` 边界注入,不连真实 server;
真实环境的 sync 双向验证(重复跑不产生新版本)记录在 issue #3 与 runbook;
真实 registry 的红绿演练见 test_prompt_consistency.py 与 scripts/test_mlflow_p6_deepeval_ab.py。
"""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.prompts.catalog import GLOBAL_SYSTEM, PROMPTS
from app.prompts.sync import (
    ACTION_REGISTER,
    ACTION_SKIP,
    STATUS_DRIFTED,
    STATUS_IN_SYNC,
    STATUS_MISSING,
    GitInfo,
    RegistryLatest,
    build_tags,
    check_drift,
    drift_reason,
    git_info_for,
    plan_sync,
    run_check,
    run_sync,
    template_sha256,
)


class TestContentHash:
    def test_hash_stable_across_dict_key_order(self):
        a = template_sha256([{"role": "system", "content": "s", "x": 1}])
        b = template_sha256([{"content": "s", "x": 1, "role": "system"}])
        assert a == b

    def test_hash_differs_on_content_change(self):
        assert template_sha256("旧文案") != template_sha256("新文案")

    def test_build_tags_contains_content_sha_and_git(self):
        spec = PROMPTS[GLOBAL_SYSTEM]
        tags = build_tags(spec, GitInfo(sha="abc", author="dev", message="msg"))
        assert tags["content_sha"] == template_sha256(spec.template)
        assert tags == {
            "content_sha": tags["content_sha"],
            "git_sha": "abc",
            "git_author": "dev",
            "git_message": "msg",
            "source_path": "app/prompts/catalog.py",
        }


class TestPlanSync:
    def test_missing_in_registry_registers(self):
        actions = plan_sync(PROMPTS, {})
        assert [a.action for a in actions] == [ACTION_REGISTER] * len(PROMPTS)

    def test_identical_content_skips(self):
        latest = {
            name: RegistryLatest(version=3, template=spec.template)
            for name, spec in PROMPTS.items()
        }
        actions = plan_sync(PROMPTS, latest)
        assert [a.action for a in actions] == [ACTION_SKIP] * len(PROMPTS)
        assert all(a.version == 3 for a in actions)

    def test_drift_registers_new_version(self):
        name = GLOBAL_SYSTEM
        latest = {n: RegistryLatest(version=1, template=PROMPTS[n].template) for n in PROMPTS}
        latest[name] = RegistryLatest(version=1, template=[{"role": "system", "content": "漂了"}])
        actions = {a.name: a for a in plan_sync(PROMPTS, latest)}
        assert actions[name].action == ACTION_REGISTER
        assert [a.action for n, a in actions.items() if n != name] == [ACTION_SKIP] * (len(PROMPTS) - 1)


def _all_latest(**overrides):
    """registry 基线 = 当前 catalog 全量同内容,可按名字覆写制造漂移。"""
    latest = {n: RegistryLatest(version=1, template=spec.template) for n, spec in PROMPTS.items()}
    for name, value in overrides.items():
        latest[name] = value
    return latest


class TestCheckDrift:
    """漂移校验纯函数(T6):事实源 ↔ registry 同一把尺子,plan_sync 由它派生。"""

    def test_empty_registry_all_missing_stable_order(self):
        findings = check_drift(PROMPTS, {})
        assert [f.name for f in findings] == sorted(PROMPTS)
        assert all(f.status == STATUS_MISSING and f.registry_version is None
                   and f.registry_sha is None for f in findings)

    def test_identical_content_in_sync_with_shas(self):
        findings = check_drift(PROMPTS, _all_latest())
        assert all(f.status == STATUS_IN_SYNC and f.catalog_sha == f.registry_sha
                   for f in findings)

    def test_source_change_without_sync_red_after_sync_green(self):
        """AC2 机制:事实源改了没 sync → drifted;sync 把 registry 对齐后 → in_sync。"""
        changed = replace(PROMPTS[GLOBAL_SYSTEM],
                          template=[{"role": "system", "content": "改了没同步"}])
        catalog = {**PROMPTS, GLOBAL_SYSTEM: changed}
        f = {x.name: x for x in check_drift(catalog, _all_latest())}[GLOBAL_SYSTEM]
        assert f.status == STATUS_DRIFTED
        assert f.catalog_sha == template_sha256(changed.template)
        assert f.registry_sha == template_sha256(PROMPTS[GLOBAL_SYSTEM].template)
        synced = _all_latest(**{GLOBAL_SYSTEM: RegistryLatest(2, changed.template)})
        assert {x.name: x for x in check_drift(catalog, synced)}[GLOBAL_SYSTEM].status == STATUS_IN_SYNC

    def test_ui_hand_edit_equally_drifted(self):
        """反方向(UI 直改 registry)同一判据暴露,版本号照常报出;其余名字不受牵连。"""
        latest = _all_latest(**{GLOBAL_SYSTEM: RegistryLatest(3, [{"role": "system", "content": "UI 手改"}])})
        f = {x.name: x for x in check_drift(PROMPTS, latest)}
        assert f[GLOBAL_SYSTEM].status == STATUS_DRIFTED
        assert f[GLOBAL_SYSTEM].registry_version == 3
        assert all(x.status == STATUS_IN_SYNC for x in f.values() if x.name != GLOBAL_SYSTEM)

    def test_key_order_and_shape_noise_no_false_positive(self):
        """registry 回读常带键序差异:canonical hash 视为同内容(无假漂移)。"""
        latest = {}
        for n, spec in PROMPTS.items():
            if isinstance(spec.template, str):
                latest[n] = RegistryLatest(1, spec.template)
            else:
                latest[n] = RegistryLatest(1, [{"content": m["content"], "role": m["role"]}
                                               for m in spec.template])
        assert all(f.status == STATUS_IN_SYNC for f in check_drift(PROMPTS, latest))

    def test_plan_sync_is_view_of_check_drift(self):
        """AC3:sync 计划与漂移校验共用同一实现——逐名字决策一致,无第二套判据。"""
        latest = _all_latest()
        latest.pop(GLOBAL_SYSTEM)  # 一个未注册
        other = sorted(PROMPTS)[1] if sorted(PROMPTS)[0] == GLOBAL_SYSTEM else sorted(PROMPTS)[0]
        latest[other] = RegistryLatest(7, [{"role": "system", "content": "漂"}])  # 一个漂移
        fmap = {f.name: f for f in check_drift(PROMPTS, latest)}
        for a in plan_sync(PROMPTS, latest):
            f = fmap[a.name]
            want = ACTION_SKIP if f.status == STATUS_IN_SYNC else ACTION_REGISTER
            assert a.action == want
            assert a.version == (f.registry_version if want == ACTION_SKIP else None)

    def test_drift_reason_readable(self):
        fmap = {f.name: f for f in check_drift(PROMPTS, _all_latest(**{
            GLOBAL_SYSTEM: RegistryLatest(4, [{"role": "system", "content": "漂"}])}))}
        text = drift_reason(fmap[GLOBAL_SYSTEM])
        assert GLOBAL_SYSTEM in text and "v4" in text
        assert "未注册" in drift_reason(check_drift(PROMPTS, {})[0])
        assert "一致" in drift_reason(check_drift(PROMPTS, _all_latest())[0])


class TestRunCheck:
    """run_check:对真实 registry 边界的只读漂移判定(CLI --check 与一致性测试共用)。"""

    def test_empty_registry_reports_missing_without_writing(self, fake_mlflow):
        findings = run_check()
        assert all(f.status == STATUS_MISSING for f in findings)
        assert fake_mlflow.store == {}  # 只读,绝不注册

    def test_after_sync_all_in_sync(self, fake_mlflow):
        run_sync()
        assert all(f.status == STATUS_IN_SYNC for f in run_check())

    def test_ui_drift_detected_no_write_names_scoped(self, fake_mlflow):
        run_sync()
        fake_mlflow.store[GLOBAL_SYSTEM].append(
            SimpleNamespace(version=2, template=[{"role": "system", "content": "UI 手改"}], tags={})
        )
        findings = run_check(names=[GLOBAL_SYSTEM])
        assert [f.status for f in findings] == [STATUS_DRIFTED]
        assert len(fake_mlflow.store[GLOBAL_SYSTEM]) == 2  # 检查不改 registry

    def test_server_unreachable_raises(self, fake_mlflow, monkeypatch):
        """失联显性炸(发布/体检纪律与 run_sync 一致,不是运行时的静默回退)。"""
        import mlflow.genai

        def _boom(*a, **k):
            raise ConnectionError("mlflow server down")

        monkeypatch.setattr(mlflow.genai, "load_prompt", _boom)
        with pytest.raises(ConnectionError):
            run_check()

    def test_unknown_name_rejected(self, fake_mlflow):
        with pytest.raises(KeyError, match="catalog"):
            run_check(names=["no.such"])


class TestGitInfo:
    def test_committed_source_file(self):
        info = git_info_for("app/prompts/fragments.py")  # T1 已提交
        assert len(info.sha) == 40 and all(c in "0123456789abcdef" for c in info.sha)
        assert info.author and info.message

    def test_untracked_file_falls_back_to_head(self):
        info = git_info_for("app/prompts/no_such_file.py")
        assert info.sha != "unknown"  # 回退仓库 HEAD
        assert "尚未提交" in info.message


class FakeRegistry:
    """内存 registry:mlflow.genai.load_prompt / register_prompt 的替身。"""

    def __init__(self):
        self.store: dict = {}  # name → list[SimpleNamespace(version, template, tags)]

    def load(self, name, version=None, **kwargs):
        versions = self.store.get(name)
        if not versions:
            raise PromptNotFound(name)
        return versions[-1]

    def register(self, name, template, commit_message=None, tags=None):
        versions = self.store.setdefault(name, [])
        pv = SimpleNamespace(version=len(versions) + 1, template=template, tags=tags or {})
        versions.append(pv)
        return pv


class PromptNotFound(Exception):
    """仿 mlflow 的"未注册"异常形态(3.18 实测 error_code)。"""

    error_code = "RESOURCE_DOES_NOT_EXIST"


@pytest.fixture
def fake_mlflow(monkeypatch):
    import mlflow
    import mlflow.genai

    reg = FakeRegistry()
    monkeypatch.setattr(mlflow.genai, "load_prompt", reg.load)
    monkeypatch.setattr(mlflow.genai, "register_prompt", reg.register)
    monkeypatch.setattr(mlflow, "set_tracking_uri", lambda uri: None)
    # sync 会显式 set_experiment(避免注册关联落进 Default),fake 一并拦下
    monkeypatch.setattr(mlflow, "set_experiment", lambda name: None)
    return reg


class TestRunSync:
    def test_idempotent_double_run(self, fake_mlflow):
        """AC4:内容未变重复跑不产生新版本;首跑注册全量 catalog。"""
        first = run_sync()
        assert all(a.action == ACTION_REGISTER for a in first)
        assert {a.name for a in first} == set(PROMPTS)
        assert all(a.version == 1 for a in first)
        assert {n: len(v) for n, v in fake_mlflow.store.items()} == {n: 1 for n in PROMPTS}

        second = run_sync()
        assert all(a.action == ACTION_SKIP for a in second)
        assert all(len(v) == 1 for v in fake_mlflow.store.values())  # 无新版本

    def test_new_version_carries_git_sha_tag(self, fake_mlflow):
        run_sync(names=[GLOBAL_SYSTEM])
        tags = fake_mlflow.store[GLOBAL_SYSTEM][0].tags
        assert len(tags["git_sha"]) == 40 and tags["git_author"]
        assert tags["content_sha"] == template_sha256(PROMPTS[GLOBAL_SYSTEM].template)
        assert tags["source_path"] == "app/prompts/catalog.py"

    def test_drifted_registry_gets_new_version_not_duplicate(self, fake_mlflow):
        run_sync(names=[GLOBAL_SYSTEM])
        # 模拟 registry 内容被改漂(UI 直改 = 制造漂移,ADR 0001 禁止但必须检测)
        fake_mlflow.store[GLOBAL_SYSTEM].append(
            SimpleNamespace(version=2, template=[{"role": "system", "content": "漂了"}], tags={})
        )
        actions = run_sync(names=[GLOBAL_SYSTEM])
        assert actions[0].action == ACTION_REGISTER
        assert actions[0].version == 3
        assert fake_mlflow.store[GLOBAL_SYSTEM][2].template == PROMPTS[GLOBAL_SYSTEM].template

    def test_dry_run_writes_nothing(self, fake_mlflow):
        actions = run_sync(dry_run=True)
        assert fake_mlflow.store == {}
        assert all(a.action == ACTION_REGISTER and a.version is None for a in actions)

    def test_unknown_name_rejected(self, fake_mlflow):
        with pytest.raises(KeyError, match="catalog"):
            run_sync(names=["no.such"])

    def test_server_unreachable_raises_not_silent(self, fake_mlflow, monkeypatch):
        """sync 是发布动作:失联必须炸(与运行时回退纪律相反)。"""
        import mlflow.genai

        def _boom(*a, **k):
            raise ConnectionError("mlflow server down")

        monkeypatch.setattr(mlflow.genai, "load_prompt", _boom)
        with pytest.raises(ConnectionError):
            run_sync(names=[GLOBAL_SYSTEM])

    def test_not_found_both_error_codes_recognized(self):
        """回归:mlflow 3.18 实测抛 RESOURCE_DOES_NOT_EXIST,历史文档见 FOUND——两者都算未注册。"""
        from app.prompts.sync import _is_not_found

        for code in ("RESOURCE_DOES_NOT_EXIST", "RESOURCE_DOES_NOT_FOUND"):
            exc = Exception(code)
            exc.error_code = code  # type: ignore[attr-defined]
            assert _is_not_found(exc)
        other = Exception("boom")
        other.error_code = "INTERNAL_ERROR"  # type: ignore[attr-defined]
        assert not _is_not_found(other)
