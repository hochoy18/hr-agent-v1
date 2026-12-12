"""SDK 契约哨兵(Issue #19 教训固化):把"我们真正调用的 Langfuse API 面"钉成离线测试。

为什么存在:live 验收脚本 / platform / sync 调的都是**真实 SDK 对象**,而 pytest 主体跑在
fake client 上——写一个平台根本没有的方法(如把 v2/v3 的 ``start_as_current_span`` 当成 5.x
API)在离线单测里**永远绿**,只有 live 才炸。本测试不联网、不建连接,纯用 ``inspect`` 核对:

  1. Langfuse 类上,我们调用的方法**存在**且**接受我们传的关键字参数**;
  2. REST 子客户端(observations.get_many / prompts.list)同样;
  3. 已知的"v2/v3 遗留便捷法"在 5.x 上**确实不存在**——反向钉死,防止有人又想当然用回去。

这是"离线可验证的就必须离线验证"纪律的机器化:换 SDK 大版本、或谁再凭记忆写平台调用,
这里先红,而不是留到 live 配额窗口里才发现。锚点:scripts/test_langfuse_p2_prompts.py、
app/prompts/platform.py、app/prompts/sync.py 里全部 ``client.*`` 调用面。
"""
from __future__ import annotations

import inspect
import re

import pytest

from langfuse import Langfuse


def _params(fn) -> set:
    return set(inspect.signature(fn).parameters)


# ---- 1 + 2:我们真实调用的每个方法,方法名 + 关键 kw 都要在 ----

# (方法名, 我们实际传/依赖的关键字参数子集)
SDK_CONTRACT = [
    ("start_as_current_observation", {"name", "as_type", "prompt", "trace_context", "input", "model", "metadata", "output"}),
    ("get_prompt", {"name", "version", "label", "cache_ttl_seconds"}),
    ("create_prompt", {"name", "prompt", "labels", "tags", "type", "commit_message"}),
    ("update_prompt", {"name", "version", "new_labels"}),
    ("flush", set()),
    ("auth_check", set()),
    # Issue #20 评估镜像面(dify_eval_env shim 调用点):
    ("create_dataset", {"name", "description"}),
    ("get_dataset", {"name"}),
    ("create_dataset_item", {"dataset_name", "id", "input", "expected_output", "metadata"}),
    ("create_score", {"name", "value", "data_type", "trace_id", "observation_id",
                      "dataset_run_id", "environment", "comment"}),
    # 注:langfuse 模块级 get_client() 是 SDK 单例入口;本仓不用它——client 构造在
    # app/prompts/platform.get_client 自建(见其 docstring),故不入本契约。
    # ⚠️ 私有耦合(shim 标了注释,失联即退稳定兜底 id,不炸门禁):
    ("_create_experiment_id", {"project_id", "dataset_id", "run_name"}),
    ("_get_project_id", set()),
]


class TestExperimentAttributeContract:
    """镜像 run 关联靠 OTel 属性直写——属性常量名与服务端合成口径必须对得上。"""

    def test_experiment_constants_values(self):
        from langfuse import LangfuseOtelSpanAttributes as A

        assert A.EXPERIMENT_ID == "langfuse.experiment.id"
        assert A.EXPERIMENT_NAME == "langfuse.experiment.name"
        assert A.EXPERIMENT_DATASET_ID == "langfuse.experiment.dataset.id"
        assert A.EXPERIMENT_ITEM_ID == "langfuse.experiment.item.id"
        assert A.EXPERIMENT_ITEM_EXPECTED_OUTPUT == "langfuse.experiment.item.expected_output"
        assert A.EXPERIMENT_ITEM_METADATA == "langfuse.experiment.item.metadata"
        assert A.EXPERIMENT_METADATA == "langfuse.experiment.metadata"
        assert A.EXPERIMENT_ITEM_ROOT_OBSERVATION_ID == "langfuse.experiment.item.root_observation_id"
        assert A.ENVIRONMENT == "langfuse.environment"

    def test_score_and_dataset_rest_surface(self):
        """v5 已无 dataset_run_items REST(实测)——run 只能经 trace 属性合成;
        若哪天平台加回 create_run_item,这里先红,提示镜像路径可以简化。"""
        from langfuse.api.datasets.client import DatasetsClient

        assert not hasattr(DatasetsClient, "create_run_item"), (
            "DatasetsClient 出现了 create_run_item:复核 Issue #20 镜像是否改用显式 run 写入"
        )
        methods = {m for m in dir(DatasetsClient) if not m.startswith("_")}
        assert {"create", "get", "list"} <= methods


class TestLangfuseSurfaceContract:
    @pytest.mark.parametrize("name,kwargs", SDK_CONTRACT)
    def test_method_and_kwargs_exist(self, name, kwargs):
        fn = getattr(Langfuse, name, None)
        assert fn is not None, f"SDK 无 Langfuse.{name}(调用方会 AttributeError,见本文件 docstring)"
        have = _params(fn)
        missing = kwargs - have
        assert not missing, f"Langfuse.{name} 不收关键字 {sorted(missing)}(实际参数集样例:{sorted(have)[:12]})"

    def test_removed_v2_span_helper_absent(self):
        """反向钉死:5.x 已删除 start_as_current_span 便捷法(我们踩过的坑)。
        若哪天平台又加回来,这里红——提醒门 4 可以简化,而不是继续用 as_type='span'。"""
        assert not hasattr(Langfuse, "start_as_current_span"), (
            "Langfuse 5.x 本不应有 start_as_current_span;若重新出现,"
            "同步复核 scripts/test_langfuse_p2_prompts.py 门 4 的 as_type='span' 写法是否可简化"
        )

    def test_rest_observations_get_many_contract(self):
        from langfuse.api.observations.client import ObservationsClient

        have = _params(ObservationsClient.get_many)
        assert {"session_id", "fields", "limit"} <= have, f"observations.get_many 缺参: {sorted({'session_id','fields','limit'} - have)}"

    def test_rest_prompts_list_contract(self):
        from langfuse.api.prompts.client import PromptsClient

        have = _params(PromptsClient.list)
        assert {"page", "limit", "tag"} <= have, f"prompts.list 缺参: {sorted({'page','limit','tag'} - have)}"


class TestCallSitesMatchContract:
    """扫描我们代码里对真实 client 的方法调用,确保每个都落在 SDK_CONTRACT 白名单里——
    新调一个平台方法,先加进 SDK_CONTRACT(=调研一遍语义),否则本测试红。防止契约测试
    与真实调用点悄悄脱节(契约只钉已知,调用点扫描保证"没有未知")。"""

    WHITELIST = {name for name, _ in SDK_CONTRACT} | {"api"}  # api 是子客户端入口属性

    # 独立标识符 `client`(Langfuse 实例)才扫;`svc.client`(假 OpenAI client)等前缀
    # 限定的不算——(?<![.\w]) 要求 client 前不接点/词字符,排掉 obj.client 形式。
    PAT = re.compile(r"(?<![.\w])client\.([a-z_]+)[.(]")

    def _client_calls(self, rel_path: str) -> set:
        import re  # noqa: F401  (PAT 用模块级 re,此处保 pytest 独立可读)
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        src = (root / rel_path).read_text(encoding="utf-8")
        return {m for m in self.PAT.findall(src)}

    @pytest.mark.parametrize("rel_path", [
        "scripts/test_langfuse_p2_prompts.py",
        "app/prompts/platform.py",
        "app/prompts/sync.py",
        # Issue #20 评估镜像:shim 是评估侧唯一的 client 触点(三套件都经它)
        "tests/dify_deepeval/dify_eval_env.py",
    ])
    def test_no_uncontracted_client_calls(self, rel_path):
        calls = self._client_calls(rel_path)
        unknown = calls - self.WHITELIST
        assert not unknown, (
            f"{rel_path} 调了未入契约的 client 方法 {sorted(unknown)};"
            " 先调研其 SDK 语义,再加进 SDK_CONTRACT(本文件)"
        )
