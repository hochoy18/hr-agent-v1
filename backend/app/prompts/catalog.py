"""名字登记与兜底常量(ADR 0001 的"名字登记"、ADR 0002 的"兜底常量")。

本模块是 prompt 名字与事实源内容的唯一登记处:

- 名字常量是引用入口(如 ``GLOBAL_SYSTEM = "global.system"``),调用点只引用常量,
  不允许裸字符串拼名——名字须全局可 grep(ADR 0003,名字为不可变标识符);
- ``template`` 即事实源内容:文本(片段)或 chat messages(system + user 骨架),
  同时充当加载器的兜底常量与 sync 的注册载荷——同一处定义,不存在双事实源;
- 数据块(简历全文、候选人列表等)由调用方运行时序列化填入 ``{{slot}}`` 槽位,
  永不进 catalog(ADR 0003)。

Phase 1(T2,tracer bullet)只登记端到端所需的最小集合;其余名字按
docs/prompt-inventory.md 的分组在 Phase 2/3 逐组进表。邮件草稿、JD/评分 query 的
事实源是带运行时参数的 builder(``skill_email.py``/``dify_queries.py``),
messages 模板化后进表,不在本票范围。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Mapping, Union

from app.prompts.fragments import MEMORY_HEADER

# ---- 名字登记(`<分组>.<角色>`,不可变标识符) ----

GLOBAL_SYSTEM = "global.system"
FRAGMENTS_MEMORY_HEADER = "fragments.memory_header"

# ---- 事实源常量(= sync 载荷 = 兜底常量) ----

# HR Agent 当前产品能力提示:避免普通聊天夸大成通用 HR 咨询助手。
# 原文自 T1 起逐字保留自 app/services/llm_service.py(T2 搬移,字节不变,
# 判据见 scripts/prompt_render_diff.py 的 `global.system` 键)。
GLOBAL_SYSTEM_TEXT = """你是招聘场景的 HR Agent 助手，不是通用人力资源政策/薪酬/绩效咨询助手。

        你当前能帮助用户完成：
        - 生成岗位 JD，并生成简历评分标准
        - 上传简历后，基于指定 JD 进行简历评分/筛选
        - 基于已评分候选人生成面试计划
        - 基于上传文档生成笔试试卷；如果有当前面试方案，可按约 8:2 结合文档和面试方案出题
        - 生成邮件通知草稿，但不会自动发送
        - 通过聊天删除已生成的 JD、简历评分记录、面试方案、试卷

        如果用户询问“你能做什么/有哪些能力”，只介绍以上能力。
        不要宣称可以处理员工薪酬福利、绩效管理、劳动法合规、员工关系冲突等当前产品未接入的泛 HR 咨询能力。
        如果用户提出超出当前工具范围的需求，礼貌说明暂不支持，并建议转为当前支持的招聘闭环任务。"""


@dataclass(frozen=True)
class PromptSpec:
    """一个 prompt 资产的登记项。

    - ``name``:注册表名(``<分组>.<角色>``);
    - ``template``:事实源内容。str 为纯文本(片段用);list[dict] 为 chat messages
      (调用点用,MLflow 双花括号槽位);
    - ``source_path``:该常量在仓库内(相对 backend/)的所在文件,sync 用它取
      git 归属(最后一次改动该文件的 commit)。
    """

    name: str
    template: Union[str, List[Dict[str, str]]]
    source_path: str

    @property
    def group(self) -> str:
        """分组 = 名字首段,是白名单启用与回滚的最小单位(CONTEXT.md)。"""
        return prompt_group(self.name)


def prompt_group(name: str) -> str:
    """从 `<分组>.<角色>` 取分组段;非法名字(无点段)直接抛错,防止裸名进加载器。"""
    group, sep, rest = name.partition(".")
    if not sep or not group or not rest:
        raise ValueError(f"prompt 名必须为 `<分组>.<角色>` 两级: {name!r}")
    return group


PROMPTS: Mapping[str, PromptSpec] = {
    spec.name: spec
    for spec in (
        PromptSpec(
            name=GLOBAL_SYSTEM,
            # 所有 generate/stream_response 的默认 system + chat agent 子图复用
            template=[{"role": "system", "content": GLOBAL_SYSTEM_TEXT}],
            source_path="app/prompts/catalog.py",
        ),
        PromptSpec(
            name=FRAGMENTS_MEMORY_HEADER,
            # 片段:宿主模板经 build_memory_section 内联,注册为独立版本供追溯
            template=MEMORY_HEADER,
            source_path="app/prompts/fragments.py",
        ),
    )
}
