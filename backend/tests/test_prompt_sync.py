"""接缝 ① 单测:同步引擎的幂等与 git_sha tag(Issue #3,ADR 0001)。

fake registry 以内存字典 + monkeypatch ``mlflow.genai`` 边界注入,不连真实 server;
真实环境的 sync 双向验证(重复跑不产生新版本)记录在 issue #3 与 runbook。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.prompts.catalog import GLOBAL_SYSTEM, PROMPTS
from app.prompts.sync import (
    ACTION_REGISTER,
    ACTION_SKIP,
    GitInfo,
    RegistryLatest,
    build_tags,
    git_info_for,
    plan_sync,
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
