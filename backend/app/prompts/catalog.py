"""名字登记与兜底常量(ADR 0001 的"名字登记"、ADR 0002 的"兜底常量")。

本模块是 prompt 名字与事实源内容的唯一登记处:

- 名字常量是引用入口(如 ``GLOBAL_SYSTEM = "global.system"``),调用点只引用常量,
  不允许裸字符串拼名——名字须全局可 grep(ADR 0003,名字为不可变标识符);
- ``template`` 即事实源内容:文本(片段)或 chat messages(system + user 骨架),
  同时充当加载器的兜底常量与 sync 的注册载荷——同一处定义,不存在双事实源;
- 数据块(简历全文、候选人列表等)由调用方运行时序列化填入 ``{{slot}}`` 槽位,
  永不进 catalog(ADR 0003)。

Phase 1(T2 tracer bullet)先登记 global.system 与 fragments.memory_header 走通
端到端;T3 补对话主链 router.react_decision 与 chat.answer_with_memory(宿主模板留
``{{memory_section}}`` 槽组合片段)。其余名字按 docs/prompt-inventory.md 的分组在
Phase 2/3 逐组进表(rag→T4、interview→T5、editing/resources→T7、exam/resume/email→T8、
端点旁路→T9)。邮件草稿、JD/评分 query 的事实源仍是带运行时参数的 builder
(``skill_email.py``/``dify_queries.py``),messages 模板化后进表;它们的记忆块
经 ``build_memory_section`` 组合,片段自 T3 起同样走 registry。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Mapping, Union

from app.prompts.fragments import MEMORY_HEADER

# ---- 名字登记(`<分组>.<角色>`,不可变标识符) ----

GLOBAL_SYSTEM = "global.system"
FRAGMENTS_MEMORY_HEADER = "fragments.memory_header"
ROUTER_REACT_DECISION = "router.react_decision"
CHAT_ANSWER_WITH_MEMORY = "chat.answer_with_memory"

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

# ReAct 路由器完整往返(T3):system 骨架 + human 消息框架。工具清单({{tools}})与
# intent 枚举({{intents}})是数据块,由 routing_agent 运行时序列化填入——路由器动态
# 注入的工具清单走数据块槽(ADR 0003)。原文自 app/agent/routing_agent.py `_system_prompt`
# 与 run_router_agent 内联 human 框架逐字搬移(判据见 prompt_render_diff 的
# `router.react_decision.*` 两键,接入前后字节不变)。
ROUTER_REACT_DECISION_SYSTEM = """你是 HR Agent 的 ReAct 路由器。你只负责选择下一步动作，不执行任何写操作；删除、发送、落库由后续确定性链路执行。

你可以调用只读工具 search_resources 查询当前用户/当前对话最近的资源。当用户说“刚才、上次、这个、那个、前面的”等指代时，先调用工具观察，再决策。

可用业务工具：
{{tools}}

动作空间：
- chat: 普通对话、打招呼、解释能力边界，不调用业务工具。
- use_tool: 用户明确要执行 HR 任务，选择一个业务工具 intent。
- ask_user: 目标明确但缺少关键前置条件，选择对应 intent，由业务链路追问。

决策规则：
1. 不确定时优先 chat，避免误触发工具。
2. 生成/修改 JD、修改评分标准、简历筛选、面试计划、试卷生成、邮件草稿选择对应工具。
3. 缺少附件、JD、候选人、考试配置等前置条件时，选择 ask_user 或 use_tool；后续工具链会生成表单/选择器。
4. 邮件只能生成草稿，不允许自动发送。
5. intent 只能是这些值之一：{{intents}}。
6. 删除类请求只有在工具观察到明确目标时才选择 resource_delete；不要臆造名称或 ID。
7. mode 与 action 必须一致：action=chat 时 mode=chat，其余 mode=tool。
8. thought 只写一句简短推理摘要，不要展开内部推理。
"""

ROUTER_REACT_DECISION_USER = (
    "用户消息：{{message}}\n"
    "附件：{{attachments}}\n"
    "当前线程已累积产物数：{{artifact_count}}"
)

# 闲聊兜底宿主的记忆组合骨架(T3):UI 预览只见 {{memory_section}}/{{message}} 占位,
# 渲染成品完整——{{memory_section}} 槽的值即 fragments.memory_header 渲染出的片段
# 加记忆原文,由各宿主组合(ADR 0003)。原文自
# app/agent/chains/core.py `_build_memory_augmented_prompt` 逐字搬移;记忆为空的
# 短路行为留在调用方(无记忆时本模板不参与渲染,与迁移前一致)。
CHAT_ANSWER_WITH_MEMORY_TEXT = (
    "请结合以下历史对话记忆回答当前用户消息。"
    "如果用户使用“继续、这个、刚才、上一个”等指代，请从历史中解析；"
    "如果历史无关，不要强行引用。\n\n"
    "{{memory_section}}\n\n"
    "当前用户消息：{{message}}"
)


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
        PromptSpec(
            name=ROUTER_REACT_DECISION,
            # 观察型 ReAct 路由的一个往返:system 骨架 + human 消息框架,
            # 工具清单/intent 枚举/消息/附件/产物数全部走数据块槽(ADR 0003)
            template=[
                {"role": "system", "content": ROUTER_REACT_DECISION_SYSTEM},
                {"role": "user", "content": ROUTER_REACT_DECISION_USER},
            ],
            source_path="app/prompts/catalog.py",
        ),
        PromptSpec(
            name=CHAT_ANSWER_WITH_MEMORY,
            # 单条 user 消息骨架(与 global.system 的单条 system 同款登记形状,
            # ADR 0003):渲染成品直接送 LLMService 的 message 位,默认 system
            # 由 global.system 承载,故只登记一条;宿主经 message_text_safe 取文本
            template=[{"role": "user", "content": CHAT_ANSWER_WITH_MEMORY_TEXT}],
            source_path="app/prompts/catalog.py",
        ),
    )
}
