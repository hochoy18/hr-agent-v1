"""接缝 ① 单测:同步引擎的幂等、label 源标记、git tag 与漂移校验(Issue #3/#7 → #19 换轨)。

fake registry 以内存对象替换 ``sync._get_client`` 接缝(不连真实平台):fake 的
get/create/update 姿势照 Langfuse SDK 5.3.0 语义写——版本自增不可指定、
``latest`` 是伪 label、不带 version/label 读取落 production、label 跨版本唯一
(update 全量替换)。**chat 读回故意带 SDK 的 ``{"type":"message",…}`` 多余键**,
sync 后仍 in_sync 即证明形状归一在真实代码路径上生效(防假漂移回归)。

真实环境的 sync 双向验证(重复跑不产生新版本)记录在 issue #3 与 runbook;
真实 registry 的红绿演练见 test_prompt_consistency.py 与 scripts/test_langfuse_p2_prompts.py。
"""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.prompts.catalog import FRAGMENTS_MEMORY_HEADER, GLOBAL_SYSTEM, PROMPTS
from app.prompts.sync import (
    ACTION_REGISTER,
    ACTION_SKIP,
    SOURCE_MARKER_LABEL,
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
    registry_roster,
    run_check,
    run_promote,
    run_sync,
    sync_tags,
    template_sha256,
)
from app.prompts import sync as sync_mod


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

    def test_sync_tags_shape_group_and_key_values(self):
        """平台 tags 是 List[str]:首项分组名,其余 key=value 排序、值截长。"""
        out = sync_tags(GLOBAL_SYSTEM, {"git_sha": "a" * 300, "content_sha": "cs"})
        assert out == ["global", "content_sha=cs", f"git_sha={'a' * 120}"]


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


class FakePrompt:
    """SDK PromptClient 替身。chat 载荷存储时加回 "type":"message" 多余键,
    模拟 5.3.0 真实读回形状(sync 读侧必须归一,否则假漂移)。"""

    def __init__(self, name, version, prompt, labels, tags, ptype, commit_message=None):
        self.name = name
        self.version = version
        self.prompt = prompt
        self.labels = list(labels)
        self.tags = list(tags)
        self.type = ptype
        self.commit_message = commit_message


class PromptNotFound(Exception):
    """Langfuse NotFoundError 形态(ApiError 子类按 status_code 识别)。"""

    status_code = 404


class FakeLangfuse:
    """内存 registry:get_prompt / create_prompt / update_prompt 的替身。

    语义对齐 SDK 5.3.0 文档:
    - 版本自增不可指定;
    - get_prompt 不带 version/label → production label(不是最新!);
    - "latest" 是伪 label,恒指向最大版本;且读回最新版时服务端会在 labels 里
      回显 `latest`(见 ``_echo_latest``,live 晋升 400 实测);
    - update_prompt 的 new_labels 全量替换,且 label 跨版本唯一(移标即摘旧版);
    - tags 是 **prompt 级**:create_prompt 传入值按名字去重累积并回填既有全部
      版本(SDK 5.3.0 文档原话 "applied to all versions")——逐版本溯源在
      labels/commit_message,不在 tags。
    """

    def __init__(self):
        self.store: dict = {}  # name → list[FakePrompt](版本升序)
        self.prompt_tags: dict = {}  # name → 累积 tag 列表(prompt 级账本)
        self.updates: list = []

    def get_prompt(self, name, *, version=None, label=None, cache_ttl_seconds=None):
        assert cache_ttl_seconds == 0, "platform 边界必须旁路 SDK 缓存(AC1)"
        return self._resolve(name, version=version, label=label)

    def peek(self, name, *, version=None, label=None):
        """测试断言用的读回(不经 platform 边界,故不校验 cache_ttl 钉法)。"""
        return self._resolve(name, version=version, label=label)

    def _resolve(self, name, *, version=None, label=None):
        rows = self.store.get(name)
        if not rows:
            raise PromptNotFound(name)
        if version is not None:
            for r in rows:
                if r.version == version:
                    return self._echo_latest(r, rows)
            raise PromptNotFound(f"{name}@v{version}")
        want = label or "production"
        if want == "latest":
            return self._echo_latest(rows[-1], rows)
        for r in reversed(rows):
            if want in r.labels:
                return self._echo_latest(r, rows)
        raise PromptNotFound(f"{name}@{want}")

    @staticmethod
    def _echo_latest(r, rows):
        """服务端回显(live 晋升 400 实测复现):目标行恰是最新版时,读回视图的
        labels 里会带上伪 label `latest`——库内真实数据不动,仅回显层。
        run_promote 并集前须滤掉它(newLabels 拒收保留字)。"""
        if r is not rows[-1]:
            return r
        return FakePrompt(r.name, r.version, r.prompt,
                          sorted(set(r.labels) | {"latest"}), r.tags, r.type,
                          r.commit_message)

    def create_prompt(self, *, name, prompt, labels=(), tags=None, type="text", commit_message=None):
        stored = prompt
        if isinstance(prompt, list):  # 模拟服务端 chat 读回形状
            stored = [{"type": "message", "role": m["role"], "content": m["content"]} for m in prompt]
        rows = self.store.setdefault(name, [])
        fp = FakePrompt(name, len(rows) + 1, stored, list(labels),
                        list(tags or []), type, commit_message)
        rows.append(fp)
        # tags 挂 prompt 级:去重累积、回填全部版本(与 SDK 语义对齐)
        acc = self.prompt_tags.setdefault(name, [])
        for t in tags or []:
            if t not in acc:
                acc.append(t)
        for r in rows:
            r.tags = list(acc)
        return fp

    def update_prompt(self, *, name, version, new_labels):
        self.updates.append((name, version, list(new_labels)))
        rows = self.store.get(name, [])
        for r in rows:
            if r.version == version:
                r.labels = list(new_labels)  # 全量替换
            else:  # 平台约束:label 跨版本唯一——挂到本版即从他版摘走
                r.labels = [l for l in r.labels if l not in new_labels]
        for r in rows:
            if r.version == version:
                return r
        raise PromptNotFound(f"{name}@v{version}")

    def force_version(self, name, prompt):
        """演练 UI 手改:直接追加一个新版本(带 type 噪声的读回形状)。"""
        rows = self.store.setdefault(name, [])
        stored = [{"type": "message", **m} for m in prompt] if isinstance(prompt, list) else prompt
        fp = FakePrompt(name, len(rows) + 1, stored, [], [], "chat" if isinstance(prompt, list) else "text")
        rows.append(fp)
        return fp


@pytest.fixture
def fake_langfuse(monkeypatch):
    reg = FakeLangfuse()
    monkeypatch.setattr(sync_mod, "_get_client", lambda: reg)
    return reg


class TestRunCheck:
    """run_check:对真实 registry 边界的只读漂移判定(CLI --check 与一致性测试共用)。"""

    def test_empty_registry_reports_missing_without_writing(self, fake_langfuse):
        findings = run_check()
        assert all(f.status == STATUS_MISSING for f in findings)
        assert fake_langfuse.store == {}  # 只读,绝不注册

    def test_after_sync_all_in_sync(self, fake_langfuse):
        """chat 读回形状含 SDK 多余键仍判 in_sync:形状归一在真实代码路径生效。"""
        run_sync()
        assert all(f.status == STATUS_IN_SYNC for f in run_check())

    def test_ui_drift_detected_no_write_names_scoped(self, fake_langfuse):
        run_sync(names=[GLOBAL_SYSTEM])
        fake_langfuse.force_version(GLOBAL_SYSTEM, [{"role": "system", "content": "UI 手改"}])
        findings = run_check(names=[GLOBAL_SYSTEM])
        assert [f.status for f in findings] == [STATUS_DRIFTED]
        assert findings[0].registry_version == 2
        assert len(fake_langfuse.store[GLOBAL_SYSTEM]) == 2  # 检查不改 registry

    def test_server_unreachable_raises(self, fake_langfuse, monkeypatch):
        """失联显性炸(发布/体检纪律与 run_sync 一致,不是运行时的静默回退)。"""

        def _boom(*a, **k):
            raise ConnectionError("langfuse unreachable")

        monkeypatch.setattr(fake_langfuse, "get_prompt", _boom)
        with pytest.raises(ConnectionError):
            run_check()

    def test_unknown_name_rejected(self, fake_langfuse):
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


class TestRunSync:
    def test_idempotent_double_run(self, fake_langfuse):
        """AC4:与最新版内容比对定幂等;首跑注册全量,平台版本自增为 1。"""
        first = run_sync()
        assert all(a.action == ACTION_REGISTER for a in first)
        assert {a.name for a in first} == set(PROMPTS)
        assert all(a.version == 1 for a in first)
        assert {n: len(v) for n, v in fake_langfuse.store.items()} == {n: 1 for n in PROMPTS}

        second = run_sync()
        assert all(a.action == ACTION_SKIP for a in second)
        assert all(len(v) == 1 for v in fake_langfuse.store.values())  # 无新版本

    def test_new_version_carries_source_label_and_git_tags(self, fake_langfuse):
        """AC4:labels 带源标记;git 归属以 key=value 字符串 tags 进平台。"""
        run_sync(names=[GLOBAL_SYSTEM])
        created = fake_langfuse.store[GLOBAL_SYSTEM][0]
        assert created.labels == [SOURCE_MARKER_LABEL]
        assert created.tags[0] == "global"  # 分组 tag 在首位(ADR 0004 分组分析)
        joined = "\n".join(created.tags)
        assert any(t.startswith("git_sha=") and len(t) == 40 + 8 for t in created.tags)
        assert f"content_sha={template_sha256(PROMPTS[GLOBAL_SYSTEM].template)}" in created.tags
        assert "source_path=app/prompts/catalog.py" in created.tags
        assert "git_author=" in joined
        # 逐版本溯源的真实载体(SDK tags 是 prompt 级,不能按版本区分归属)
        assert created.commit_message and created.commit_message.startswith("sync from git")

    def test_tags_accumulate_prompt_level_across_versions(self, fake_langfuse, monkeypatch):
        """钉 SDK 5.3.0 事实:create_prompt 的 tags "applied to all versions"。

        第二次 sync 产生 v2 后,v1 的 tags 也被回填(累积账本),两版本读回
        完全一致——本仓不拿 tags 做逐版本溯源,那由 commit_message/labels 承担。
        """
        run_sync(names=[GLOBAL_SYSTEM])
        v1_snapshot = list(fake_langfuse.store[GLOBAL_SYSTEM][0].tags)
        edited = replace(PROMPTS[GLOBAL_SYSTEM],
                         template=[{"role": "system", "content": "二次改动"}])
        monkeypatch.setitem(PROMPTS, GLOBAL_SYSTEM, edited)
        actions = run_sync(names=[GLOBAL_SYSTEM])
        assert [a.action for a in actions] == [ACTION_REGISTER]
        rows = fake_langfuse.store[GLOBAL_SYSTEM]
        assert len(rows) == 2
        assert rows[1].tags == rows[0].tags  # 回填:两版本共享累积账本
        assert len(rows[1].tags) > len(v1_snapshot)  # 新 content_sha 入账
        assert rows[1].commit_message == rows[0].commit_message  # 同 git 提交

    def test_wire_type_follows_template_shape(self, fake_langfuse):
        run_sync(names=[GLOBAL_SYSTEM, FRAGMENTS_MEMORY_HEADER])
        types = {n: fake_langfuse.store[n][0].type for n in (GLOBAL_SYSTEM, FRAGMENTS_MEMORY_HEADER)}
        assert types == {GLOBAL_SYSTEM: "chat", FRAGMENTS_MEMORY_HEADER: "text"}
        # text 片段原样存 str
        assert isinstance(fake_langfuse.store[FRAGMENTS_MEMORY_HEADER][0].prompt, str)

    def test_drifted_registry_gets_new_version_not_duplicate(self, fake_langfuse):
        run_sync(names=[GLOBAL_SYSTEM])
        # 模拟 registry 内容被改漂(UI 直改 = 制造漂移,ADR 0001 禁止但必须检测)
        fake_langfuse.force_version(GLOBAL_SYSTEM, [{"role": "system", "content": "漂了"}])
        actions = run_sync(names=[GLOBAL_SYSTEM])
        assert actions[0].action == ACTION_REGISTER
        assert actions[0].version == 3
        assert (fake_langfuse.store[GLOBAL_SYSTEM][2].prompt
                == [{"type": "message", "role": "system",
                     "content": PROMPTS[GLOBAL_SYSTEM].template[0]["content"]}])

    def test_dry_run_writes_nothing(self, fake_langfuse):
        actions = run_sync(dry_run=True)
        assert fake_langfuse.store == {}
        assert all(a.action == ACTION_REGISTER and a.version is None for a in actions)

    def test_unknown_name_rejected(self, fake_langfuse):
        with pytest.raises(KeyError, match="catalog"):
            run_sync(names=["no.such"])

    def test_server_unreachable_raises_not_silent(self, fake_langfuse, monkeypatch):
        """sync 是发布动作:失联必须炸(与运行时回退纪律相反)。"""

        def _boom(*a, **k):
            raise ConnectionError("langfuse unreachable")

        monkeypatch.setattr(fake_langfuse, "get_prompt", _boom)
        with pytest.raises(ConnectionError):
            run_sync(names=[GLOBAL_SYSTEM])

    def test_not_found_recognized_by_status_code(self):
        """换轨回归:Langfuse 以 404 status_code 判"未注册";其余异常上抛不冒充。"""
        from app.prompts.sync import _is_not_found

        assert _is_not_found(PromptNotFound("x"))

        class E500(Exception):
            status_code = 500

        assert not _is_not_found(E500())
        assert not _is_not_found(ConnectionError("boom"))

    def test_malformed_catalog_name_rejected_before_network(self, fake_langfuse, monkeypatch):
        """AC4 形状闸门:即便名字混进 catalog,触网前即拒(测试里网络=断言炸)。"""
        import app.prompts.catalog as catalog

        bad = "bad|name"
        spec = catalog.PromptSpec(name=bad, template="x", source_path="app/prompts/catalog.py")
        monkeypatch.setitem(PROMPTS, bad, spec)
        with pytest.raises(ValueError, match="`|`"):
            run_sync(names=[bad])
        assert fake_langfuse.store == {}


class TestRunPromote:
    """晋升/回滚 = label 转移(Issue #19 AC4,取代 mlflow set_prompt_alias)。"""

    def test_promote_moves_label_to_latest(self, fake_langfuse):
        run_sync(names=[GLOBAL_SYSTEM])
        acts = run_promote(names=[GLOBAL_SYSTEM])
        assert len(acts) == 1 and acts[0].changed is True
        assert acts[0].version == 1 and acts[0].label == "production"
        assert fake_langfuse.updates == [(GLOBAL_SYSTEM, 1, ["production", SOURCE_MARKER_LABEL])]
        assert fake_langfuse.peek(GLOBAL_SYSTEM, label="production").version == 1

    def test_promote_strips_latest_echo_from_new_labels(self, fake_langfuse):
        """live 首轮晋升 400 回归:按 label=latest 读回会带伪 label `latest`
        回显,晋升写入的 new_labels 绝不能含它(服务端 newLabels 拒收保留字)。"""
        run_sync(names=[GLOBAL_SYSTEM])
        echo = fake_langfuse.peek(GLOBAL_SYSTEM, label="latest")
        assert "latest" in echo.labels  # fake 已对齐服务端回显
        assert "latest" not in fake_langfuse.store[GLOBAL_SYSTEM][0].labels  # 库内真实数据干净
        acts = run_promote(names=[GLOBAL_SYSTEM])
        sent = fake_langfuse.updates[0][2]
        assert sent == ["production", SOURCE_MARKER_LABEL]  # 无 latest,顺序钉死
        assert "latest" not in acts[0].labels_before and "latest" not in acts[0].labels_after

    def test_promote_is_noop_when_label_present(self, fake_langfuse):
        run_sync(names=[GLOBAL_SYSTEM])
        run_promote(names=[GLOBAL_SYSTEM])
        acts = run_promote(names=[GLOBAL_SYSTEM])  # 重复晋升
        assert acts[0].changed is False
        assert len(fake_langfuse.updates) == 1  # 不再发 update

    def test_rollback_moves_label_to_old_version(self, fake_langfuse):
        """回滚 = 同一动作:把 production 移回旧版本号(label 跨版本唯一,自动摘新版)。"""
        run_sync(names=[GLOBAL_SYSTEM])
        fake_langfuse.force_version(GLOBAL_SYSTEM, [{"role": "system", "content": "坏版本"}])
        run_promote(names=[GLOBAL_SYSTEM])  # 先晋升到 v2
        acts = run_promote(names=[GLOBAL_SYSTEM], version=1)
        assert acts[0].version == 1 and acts[0].changed is True
        assert fake_langfuse.peek(GLOBAL_SYSTEM, label="production").version == 1
        assert "production" not in fake_langfuse.store[GLOBAL_SYSTEM][1].labels

    def test_promote_preserves_existing_labels(self, fake_langfuse):
        """new_labels 是全量替换:合并旧标,绝不顺手删 synced-from-git。"""
        run_sync(names=[GLOBAL_SYSTEM])
        v1 = fake_langfuse.store[GLOBAL_SYSTEM][0]
        v1.labels = [SOURCE_MARKER_LABEL, "candidate"]
        acts = run_promote(names=[GLOBAL_SYSTEM])
        assert acts[0].labels_after == ["candidate", "production", SOURCE_MARKER_LABEL]

    def test_promote_dry_run_writes_nothing(self, fake_langfuse):
        run_sync(names=[GLOBAL_SYSTEM])
        acts = run_promote(names=[GLOBAL_SYSTEM], dry_run=True)
        assert acts[0].changed is True
        assert fake_langfuse.updates == []
        assert fake_langfuse.store[GLOBAL_SYSTEM][0].labels == [SOURCE_MARKER_LABEL]

    def test_promote_unregistered_raises_lookup(self, fake_langfuse):
        with pytest.raises(LookupError, match="global.system"):
            run_promote(names=[GLOBAL_SYSTEM])

    def test_promote_rejects_latest_pseudo_label(self, fake_langfuse):
        with pytest.raises(ValueError, match="latest"):
            run_promote(names=[GLOBAL_SYSTEM], label="latest")

    def test_promote_unreachable_raises(self, fake_langfuse, monkeypatch):
        run_sync(names=[GLOBAL_SYSTEM])

        def _boom(*a, **k):
            raise ConnectionError("langfuse unreachable")

        monkeypatch.setattr(fake_langfuse, "get_prompt", _boom)
        with pytest.raises(ConnectionError):
            run_promote(names=[GLOBAL_SYSTEM])


class TestRegistryRoster:
    def test_pages_until_short_page(self):
        names = [f"roster.item{i:04d}" for i in range(150)]

        def fake_list(*, page, limit, tag):
            rows = [SimpleNamespace(name=n) for n in sorted(names)[(page - 1) * limit: page * limit]]
            return SimpleNamespace(data=rows, meta=None)

        client = SimpleNamespace(api=SimpleNamespace(prompts=SimpleNamespace(list=fake_list)))
        roster = registry_roster(client)
        assert set(roster) == set(names)
        assert len(roster) == 150
