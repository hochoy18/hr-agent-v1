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
``{{memory_section}}`` 槽组合片段);T4 补知识库问答 rag.answer / rag.general_answer /
rag.kb_routing / rag.query_enhance 四段(LangChain prompt 模板载体自此退役,全项目
唯一使用者);T5 补面试链 interview.speaker_role / interview.qa_judge /
interview.analysis 三宿主(模板在 interview.py,rules 渲染的档位文本按数据块槽走)
与评估裁判 judge.dify_eval;T6 起评估 harness 经 PROMPT 钉注入做同链 A/B(loader);
T8 补试卷后台链 exam.generate_query / exam.generate_query_with_plan /
exam.repair_query / exam.grade_answer、简历链 resume.jd_auto_match /
resume.evaluate_model 与邮件草稿宿主 email.skill_draft——七个单 user 宿主,
模板即代码侧送 Dify/LLM 的整串 query,配置行与题目数据走数据块槽
(模板分别在 exam.py/resume.py/skill_email.py);T7 补编辑链 editing.jd_request_parse /
editing.criteria_request_parse / editing.jd_rewrite / editing.criteria_rewrite、
资源链 resources.delete_request_parse、需求提取 jd.parse_requirements、面试链
interview.plan_query / interview.candidate_resolve 与 Dify 生成 query
jd.generate_query / criteria.generate_query——十个单 user 宿主(模板分别在
editing.py/resources.py/interview.py/dify_queries.py;两个生成 query 由 agent 链
与 REST 端点共用 builder,同名注册、无第二户头,Issue #8 AC2);T9 扫尾补低频旁路六
宿主 global.context_wrap / global.suggestions / router.intent_classify(单 user,
模板在本文件)+ exam.intent_parse(exam.py)+ kb.document_select /
docs.semantic_split(system+user 完整往返,kb_docs.py)——端点 wf1/wf4 两处近重复
按归一取舍并入既有链侧宿主 jd.parse_requirements / interview.plan_query(wf5 逐字
进新宿主 exam.intent_parse),core 的 8:2 规则句删除、唯一文案源归
exam.generate_query_with_plan;至此全仓已无游离于中心模块之外的 prompt 文本
(兜底常量与数据块序列化器除外),判据见 docs/prompt-inventory.md T9 节。
邮件草稿 builder(skill_email.py)自 T8 起经 loader 取模板渲染,SKILL.md 全文
始终走 ``{{skill_markdown}}`` 数据块槽;JD/评分 query 的带运行时参数 builder
(``dify_queries.py``)自 T7 起内部经 loader 取模板,标签行走 ``{{label_lines}}``
数据块槽;各宿主的记忆块由调用方 ``_format_memory_for_prompt`` 整段填入
``{{memory_section}}``,其内嵌的 fragments.memory_header 片段自 T3 起同样走 registry。
票 #40(JD 解析统一下游接线)加 resume.evaluate_model_structured 单 user 宿主
(wf3 结构化维度 query,模板在 resume.py,维度 JSON 走数据块槽;名册 35→36,
计数核对见 docs/prompt-inventory.md 第八节)。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Mapping, Union

from app.prompts.dify_queries import (
    CRITERIA_GENERATE_QUERY_USER,
    JD_GENERATE_QUERY_USER,
)
from app.prompts.editing import (
    EDITING_CRITERIA_REQUEST_PARSE_USER,
    EDITING_CRITERIA_REWRITE_USER,
    EDITING_JD_REQUEST_PARSE_USER,
    EDITING_JD_REWRITE_USER,
)
from app.prompts.exam import (
    EXAM_GENERATE_QUERY_USER,
    EXAM_GENERATE_QUERY_WITH_PLAN_USER,
    EXAM_GRADE_ANSWER_USER,
    EXAM_INTENT_PARSE_USER,
    EXAM_REPAIR_QUERY_USER,
)
from app.prompts.fragments import MEMORY_HEADER
from app.prompts.interview import (
    ANALYSIS_SYSTEM,
    ANALYSIS_USER,
    INTERVIEW_CANDIDATE_RESOLVE_USER,
    INTERVIEW_PLAN_QUERY_USER,
    QA_JUDGE_SYSTEM,
    QA_JUDGE_USER,
    SPEAKER_ROLE_SYSTEM,
    SPEAKER_ROLE_USER,
)
from app.prompts.kb_docs import (
    DOCS_SEMANTIC_SPLIT_SYSTEM,
    DOCS_SEMANTIC_SPLIT_USER,
    KB_DOCUMENT_SELECT_SYSTEM,
    KB_DOCUMENT_SELECT_USER,
)
from app.prompts.resources import (
    JD_PARSE_REQUIREMENTS_USER,
    RESOURCES_DELETE_REQUEST_PARSE_USER,
)
from app.prompts.resume import (
    RESUME_EVALUATE_MODEL_STRUCTURED_USER,
    RESUME_EVALUATE_MODEL_USER,
    RESUME_JD_AUTO_MATCH_USER,
)
from app.prompts.skill_email import EMAIL_SKILL_DRAFT_USER

# ---- 名字登记(`<分组>.<角色>`,不可变标识符) ----

GLOBAL_SYSTEM = "global.system"
FRAGMENTS_MEMORY_HEADER = "fragments.memory_header"
ROUTER_REACT_DECISION = "router.react_decision"
CHAT_ANSWER_WITH_MEMORY = "chat.answer_with_memory"
RAG_ANSWER = "rag.answer"
RAG_GENERAL_ANSWER = "rag.general_answer"
RAG_KB_ROUTING = "rag.kb_routing"
RAG_QUERY_ENHANCE = "rag.query_enhance"
INTERVIEW_SPEAKER_ROLE = "interview.speaker_role"
INTERVIEW_QA_JUDGE = "interview.qa_judge"
INTERVIEW_ANALYSIS = "interview.analysis"
JUDGE_DIFY_EVAL = "judge.dify_eval"
EXAM_GENERATE_QUERY = "exam.generate_query"
EXAM_GENERATE_QUERY_WITH_PLAN = "exam.generate_query_with_plan"
EXAM_REPAIR_QUERY = "exam.repair_query"
EXAM_GRADE_ANSWER = "exam.grade_answer"
RESUME_JD_AUTO_MATCH = "resume.jd_auto_match"
RESUME_EVALUATE_MODEL = "resume.evaluate_model"
RESUME_EVALUATE_MODEL_STRUCTURED = "resume.evaluate_model_structured"
EMAIL_SKILL_DRAFT = "email.skill_draft"
EDITING_JD_REQUEST_PARSE = "editing.jd_request_parse"
EDITING_CRITERIA_REQUEST_PARSE = "editing.criteria_request_parse"
EDITING_JD_REWRITE = "editing.jd_rewrite"
EDITING_CRITERIA_REWRITE = "editing.criteria_rewrite"
RESOURCES_DELETE_REQUEST_PARSE = "resources.delete_request_parse"
JD_PARSE_REQUIREMENTS = "jd.parse_requirements"
JD_GENERATE_QUERY = "jd.generate_query"
CRITERIA_GENERATE_QUERY = "criteria.generate_query"
INTERVIEW_PLAN_QUERY = "interview.plan_query"
INTERVIEW_CANDIDATE_RESOLVE = "interview.candidate_resolve"
GLOBAL_CONTEXT_WRAP = "global.context_wrap"
GLOBAL_SUGGESTIONS = "global.suggestions"
ROUTER_INTENT_CLASSIFY = "router.intent_classify"
EXAM_INTENT_PARSE = "exam.intent_parse"
KB_DOCUMENT_SELECT = "kb.document_select"
DOCS_SEMANTIC_SPLIT = "docs.semantic_split"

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

# 上下文包装句(T9):generate/stream_response 注入检索上下文时对 user 消息的包装,
# 迁移前在 llm_service.py 两个方法里**逐字双写**——合并为单一定义处即本宿主(AC1,
# 判据见 prompt_render_diff 的 `global.context_wrap.generate/stream` 两键同值)。
# 单条 user 骨架(默认 system 仍由 global.system 承载,同 chat 宿主先例);"无上下文
# 直通原句"的短路留在调用方。
GLOBAL_CONTEXT_WRAP_USER = "相关上下文: {{context}}\n\n用户问题: {{message}}"

# 追问建议(T9):迁移前内联在 llm_service.py `generate_suggestions` 的 f-string,
# 单条 user 宿主(该调用本就不带 system)。查询/上下文是数据块槽。
GLOBAL_SUGGESTIONS_USER = (
    "基于以下HR相关查询，建议5个用户可能想要询问的相关问题：\n"
    "\n"
    "查询: {{query}}\n"
    "上下文: {{context}}\n"
    "\n"
    "提供5个简短、相关的问题（每行一个）："
)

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

# 遗留路由分类器(T9):intent_service 关键词兜不住时的 LLM 单跳分类——router 分组内
# 与 react_decision 并立的**第二个户头**(迁移前内联在
# ``app/services/intent_service.py`` ``classify_intent_with_llm``)。渲染成品是整串
# 分类指令,经 llm_service.generate_response 送默认 system 的 user 位,故登记为
# 单条 user 宿主;意图枚举与输出约束是骨架,待分类输入走 ``{{query}}``。
ROUTER_INTENT_CLASSIFY_USER = (
    "你是HR系统的路由分类器。根据用户输入在以下意图中选择一个，并只返回对应标签：\n"
    "- jd: 生成/撰写职位JD\n"
    "- resume_screening: 上传/筛选/评价/评分候选人简历\n"
    "- interview_plan: 生成面试方案/流程/题目\n"
    "- exam_generate: 生成考试试卷/出题/考试管理\n"
    "- email_notification: 生成候选人邮件通知/面试邀约/考试邀请\n"
    "- kb_qa: 基于知识库的问答/查询文档\n\n"
    "用户输入：{{query}}\n\n"
    "输出：仅返回上述六个标签之一，不要解释。"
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


# RAG 有上下文回答(T4):system 骨架含 {{context}} 数据块槽(检索文档正文由调用方
# 拼接后填入,原文里的 24 空格缩进行逐字节保留),human 仅 {{question}}。原文自
# app/services/rag_service.py `_kb_answer_messages` 的 ChatPromptTemplate 逐字搬移;
# LangChain f-string 的 {slot} 单花括号在此换成 loader 的 {{slot}}(判据见
# prompt_render_diff 的 `rag.answer.messages` 键,接入前后字节不变)。
RAG_ANSWER_SYSTEM = (
    "你是一个智能助手，基于提供的上下文信息回答用户问题。\n"
    "\n"
    "                        上下文信息：\n"
    "                        {{context}}\n"
    "                        \n"
    "                        请根据上下文信息回答用户的问题。如果上下文信息不足以回答问题，请诚实地说明。\n"
    "                        保持回答准确、有用且简洁。"
)

# 闲聊变体(T4):KB 意图判为 GENERAL、或 KB 无命中时走这条,不注入任何检索上下文。
# 原文自 rag_service.py `_general_chat_messages` 逐字搬移。
RAG_GENERAL_ANSWER_SYSTEM = (
    "你是一个智能助手。直接根据用户问题进行回答，不使用任何知识库上下文。"
    "保持回答准确、简洁、有帮助。"
)

# KB-GENERAL 意图分类(T4):单条 user 消息形状(同 chat.answer_with_memory 先例),
# 渲染成品直接 invoke 给确定性分类器。原文自 rag_service.py `_kb_routing_prompt`
# 的 f-string 逐字搬移,待分类问题换 {{question}} 槽。
RAG_KB_ROUTING_TEXT = (
    "你是一个分类器。判断该问题是否需要基于知识库内容回答还是由大模型自主回答。\n"
    "只有用户在明显是闲聊的内容才输出GENERAL。\n"
    "其他情况都输出KB\n"
    "示例：\n"
    "问：讲个笑话\n答：GENERAL\n"
    "问：你好\n答：GENERAL\n"
    "问：你是谁\n答：GENERAL\n"
    "问：作首诗\n答：GENERAL\n"
    "而其他情况或者判断不准的时候，都输出KB\n"
    "重要规则：你只需要输出一个词。只能回答KB或者GENERAL。不要解释，不要说其他任何话。\n"
    "问：{{question}}\n"
    "答："
)

# 查询改写(T4,KB_QUERY_ENHANCE_ENABLED 门控):system 里的 JSON 示例在 LangChain
# 载体时代写作双花括号 {{ }} 转义(渲染后为单花括号字面);loader 不做转义,
# 事实源直接登记渲染成品形状——单花括号对不匹配 {{slot}} 槽位正则,原样输出。
# 原文自 rag_service.py `_query_enhance_messages` 逐字搬移。
RAG_QUERY_ENHANCE_SYSTEM = (
    "你是一个检索查询增强器。\n"
    "通过对上下文理解，理解用户真实意图，输出更清晰的检索查询和若干关键术语扩展。\n"
    '返回严格的 JSON 对象：{"rewritten_query": "...", "expanded_keywords": ["..."]}。\n'
    "注意：扩展术语需短而准，避免过长句子。"
)

RAG_QUERY_ENHANCE_USER = "原始查询：{{question}}\n请返回 JSON 格式结果"


# 评估裁判(T5):deepeval GEval 的 system 稳态约束,单条 system message 形状
# (同 global.system 登记先例)。原文自 tests/dify_deepeval/dify_eval_judge.py
# `_messages` 内联字面逐字搬移(判据见 prompt_render_diff 的 `judge.dify_eval.system`);
# 评估套件离线纪律:白名单不含 judge 分组时经 loader 直通兜底,零网络。
JUDGE_DIFY_EVAL_SYSTEM = "你是严格的评估裁判，只输出 JSON，不输出解释。"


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
        PromptSpec(
            name=RAG_ANSWER,
            # KB 命中回答:检索文档正文走 {{context}} 数据块、问题走 {{question}};
            # 对话历史是消息数据由调用方组装在两条之间,不进模板(ADR 0003)
            template=[
                {"role": "system", "content": RAG_ANSWER_SYSTEM},
                {"role": "user", "content": "{{question}}"},
            ],
            source_path="app/prompts/catalog.py",
        ),
        PromptSpec(
            name=RAG_GENERAL_ANSWER,
            # 闲聊变体(意图 GENERAL/无命中直答):system 固定文案 + {{question}}
            template=[
                {"role": "system", "content": RAG_GENERAL_ANSWER_SYSTEM},
                {"role": "user", "content": "{{question}}"},
            ],
            source_path="app/prompts/catalog.py",
        ),
        PromptSpec(
            name=RAG_KB_ROUTING,
            # KB-GENERAL 分类:单条 user 消息骨架,渲染成品直接 invoke 分类器
            template=[{"role": "user", "content": RAG_KB_ROUTING_TEXT}],
            source_path="app/prompts/catalog.py",
        ),
        PromptSpec(
            name=RAG_QUERY_ENHANCE,
            # 查询改写(KB_QUERY_ENHANCE_ENABLED 门控):system 骨架(含 JSON 示例
            # 字面)+ human 原始查询槽;历史同样由调用方组装
            template=[
                {"role": "system", "content": RAG_QUERY_ENHANCE_SYSTEM},
                {"role": "user", "content": RAG_QUERY_ENHANCE_USER},
            ],
            source_path="app/prompts/catalog.py",
        ),
        PromptSpec(
            name=INTERVIEW_SPEAKER_ROLE,
            # 角色标注(T5):姓名对不上转写标签时的单选题;转写节选/说话人名单走数据块槽
            template=[
                {"role": "system", "content": SPEAKER_ROLE_SYSTEM},
                {"role": "user", "content": SPEAKER_ROLE_USER},
            ],
            source_path="app/prompts/interview.py",
        ),
        PromptSpec(
            name=INTERVIEW_QA_JUDGE,
            # 逐组判定(T5):问答组走 {{groups}} 槽;档位口径走 {{rule_header}}/
            # {{field_definitions}} 槽,由规则文件逐请求渲染,不随宿主版本冻结
            template=[
                {"role": "system", "content": QA_JUDGE_SYSTEM},
                {"role": "user", "content": QA_JUDGE_USER},
            ],
            source_path="app/prompts/interview.py",
        ),
        PromptSpec(
            name=INTERVIEW_ANALYSIS,
            # 四维打分(T5):正常/兜底两变体共用一套槽,可选段整段走块值(模板无分支);
            # 算分档位口径走 {{scoring_rules}} 槽(规则文件渲染)
            template=[
                {"role": "system", "content": ANALYSIS_SYSTEM},
                {"role": "user", "content": ANALYSIS_USER},
            ],
            source_path="app/prompts/interview.py",
        ),
        PromptSpec(
            name=JUDGE_DIFY_EVAL,
            # 评估裁判(T5):单条 system,同 global.system 登记形状;按名字可被
            # 评估套件引用(dify_eval_judge._messages 经 system_prompt_text 取用)
            template=[{"role": "system", "content": JUDGE_DIFY_EVAL_SYSTEM}],
            source_path="app/prompts/catalog.py",
        ),
        PromptSpec(
            name=EXAM_GENERATE_QUERY,
            # 常规出题(T8):送 Dify wf5 的 query;科目走 {{subject}},
            # 标题/题型/题量/分值表/特殊要求等配置行整段走 {{requirements}}
            template=[{"role": "user", "content": EXAM_GENERATE_QUERY_USER}],
            source_path="app/prompts/exam.py",
        ),
        PromptSpec(
            name=EXAM_GENERATE_QUERY_WITH_PLAN,
            # 面试方案导向出题(T8):与常规出题分列两宿主(ADR 0003 不做模板
            # 内分支);配比规则恒定在模板,"本次共 N 题…"行走 {{count_lines}}
            template=[{"role": "user", "content": EXAM_GENERATE_QUERY_WITH_PLAN_USER}],
            source_path="app/prompts/exam.py",
        ),
        PromptSpec(
            name=EXAM_REPAIR_QUERY,
            # 补题装配(T8):core 补题链生成 special_requirements 后进出题宿主;
            # 原卷特殊要求走 {{base_requirements}},已生成题目走 {{existing_content}}
            template=[{"role": "user", "content": EXAM_REPAIR_QUERY_USER}],
            source_path="app/prompts/exam.py",
        ),
        PromptSpec(
            name=EXAM_GRADE_ANSWER,
            # 逐题阅卷(T8):送 Dify wf6;题目/答案各走槽,选项行整段走
            # {{options_section}}(无选项时空串——选择题直接比答案不走本宿主)
            template=[{"role": "user", "content": EXAM_GRADE_ANSWER_USER}],
            source_path="app/prompts/exam.py",
        ),
        PromptSpec(
            name=RESUME_JD_AUTO_MATCH,
            # JD 自动匹配(T8):通用 LLM 单次调用,默认 system 由 global.system
            # 承载;主题/简历/JD 列表 JSON 全走数据块槽
            template=[{"role": "user", "content": RESUME_JD_AUTO_MATCH_USER}],
            source_path="app/prompts/resume.py",
        ),
        PromptSpec(
            name=RESUME_EVALUATE_MODEL,
            # 评分标准默认文案(T8):零槽静态文本;远程 scoring-criteria 有配置
            # 时整体覆盖(覆盖逻辑在调用方,registry 只管默认值)
            template=[{"role": "user", "content": RESUME_EVALUATE_MODEL_USER}],
            source_path="app/prompts/resume.py",
        ),
        PromptSpec(
            name=RESUME_EVALUATE_MODEL_STRUCTURED,
            # wf3 结构化评分 query(票 #40):仅当 job_requirements 有 confirmed
            # 版本时替换自由文本 criteria;维度对象数组走 {{scoring_dimensions}}
            # 数据块槽(resume_prescreen.build_scoring_dimensions 推导,ADR 0003)
            template=[{"role": "user", "content": RESUME_EVALUATE_MODEL_STRUCTURED_USER}],
            source_path="app/prompts/resume.py",
        ),
        PromptSpec(
            name=EMAIL_SKILL_DRAFT,
            # 邮件草稿宿主(T8):builder 经 message_text_safe 取文本;SKILL.md
            # 全文走 {{skill_markdown}} 数据块槽,永不进注册表(AC3)
            template=[{"role": "user", "content": EMAIL_SKILL_DRAFT_USER}],
            source_path="app/prompts/skill_email.py",
        ),
        PromptSpec(
            name=EDITING_JD_REQUEST_PARSE,
            # JD 修改请求解析(T7):用户消息与记忆块(_format_memory_for_prompt
            # 整段成品)走槽;返回格式示例的 JSON 单括号字面保留
            template=[{"role": "user", "content": EDITING_JD_REQUEST_PARSE_USER}],
            source_path="app/prompts/editing.py",
        ),
        PromptSpec(
            name=EDITING_CRITERIA_REQUEST_PARSE,
            # 评分标准修改请求解析(T7):同上,keyword/changes 两字段
            template=[{"role": "user", "content": EDITING_CRITERIA_REQUEST_PARSE_USER}],
            source_path="app/prompts/editing.py",
        ),
        PromptSpec(
            name=EDITING_JD_REWRITE,
            # JD 正文重写(T7):原 JD 与用户修改要求都是数据块槽,骨架只有编辑约束
            template=[{"role": "user", "content": EDITING_JD_REWRITE_USER}],
            source_path="app/prompts/editing.py",
        ),
        PromptSpec(
            name=EDITING_CRITERIA_REWRITE,
            # 评分标准重写(T7):含总分口径约束;重写正文回填在调用方
            template=[{"role": "user", "content": EDITING_CRITERIA_REWRITE_USER}],
            source_path="app/prompts/editing.py",
        ),
        PromptSpec(
            name=RESOURCES_DELETE_REQUEST_PARSE,
            # 删除请求解析(T7):用户消息走 {{message}};类型枚举/指代规则在骨架
            template=[{"role": "user", "content": RESOURCES_DELETE_REQUEST_PARSE_USER}],
            source_path="app/prompts/resources.py",
        ),
        PromptSpec(
            name=JD_PARSE_REQUIREMENTS,
            # 招聘需求提取(T7,wf1 第一段):需求文本与记忆块走槽;T9 端点 wf1
            # 旧措辞归并入本宿主(端点无记忆,{{memory_section}} 填空串)
            template=[{"role": "user", "content": JD_PARSE_REQUIREMENTS_USER}],
            source_path="app/prompts/resources.py",
        ),
        PromptSpec(
            name=JD_GENERATE_QUERY,
            # JD 生成 query(T7):送 Dify wf1 的骨架;agent 链与 REST 端点共用
            # builder(dify_queries.build_jd_query),同名注册、无第二户头(AC2);
            # 需求文本与"标签：值"行整段走 {{requirements}}/{{label_lines}}
            template=[{"role": "user", "content": JD_GENERATE_QUERY_USER}],
            source_path="app/prompts/dify_queries.py",
        ),
        PromptSpec(
            name=CRITERIA_GENERATE_QUERY,
            # 评分标准生成 query(T7):送 Dify wf2;JD 全文走 {{jd_content}}、
            # 标签行走 {{label_lines}},链/端点同户头
            template=[{"role": "user", "content": CRITERIA_GENERATE_QUERY_USER}],
            source_path="app/prompts/dify_queries.py",
        ),
        PromptSpec(
            name=INTERVIEW_PLAN_QUERY,
            # 面试计划 query(T7):零槽静态指令,简历/JD/评分走 additional_inputs
            # (wf4);T9 端点 wf4 旧措辞归并入本宿主(旧文案退出端点文件)
            template=[{"role": "user", "content": INTERVIEW_PLAN_QUERY_USER}],
            source_path="app/prompts/interview.py",
        ),
        PromptSpec(
            name=INTERVIEW_CANDIDATE_RESOLVE,
            # 面试候选解析(T7):已评分候选人列表由调用方序列化走 {{candidate_list}}
            # (空列表="无已评分候选人"占位),记忆块/用户消息走槽
            template=[{"role": "user", "content": INTERVIEW_CANDIDATE_RESOLVE_USER}],
            source_path="app/prompts/interview.py",
        ),
        PromptSpec(
            name=GLOBAL_CONTEXT_WRAP,
            # 上下文包装句(T9):llm_service generate/stream 双写合并的单条 user
            # 宿主;无上下文短路留在调用方(渲染字节判据 global.context_wrap.* 两键)
            template=[{"role": "user", "content": GLOBAL_CONTEXT_WRAP_USER}],
            source_path="app/prompts/catalog.py",
        ),
        PromptSpec(
            name=GLOBAL_SUGGESTIONS,
            # 追问建议(T9):单条 user 宿主(迁移前该调用只发一条 user 消息,
            # 无 system;解析行逻辑留在调用方)
            template=[{"role": "user", "content": GLOBAL_SUGGESTIONS_USER}],
            source_path="app/prompts/catalog.py",
        ),
        PromptSpec(
            name=ROUTER_INTENT_CLASSIFY,
            # 遗留路由分类(T9):单条 user 宿主,渲染成品经 generate_response 的
            # user 位(默认 system 归 global.system 承载)
            template=[{"role": "user", "content": ROUTER_INTENT_CLASSIFY_USER}],
            source_path="app/prompts/catalog.py",
        ),
        PromptSpec(
            name=EXAM_INTENT_PARSE,
            # 试卷意图解析(T9,wf5 端点旁路):逐字骨架化,JSON 示例单括号字面保留,
            # 需求文本走 {{text}};端点与宿主同字节(无归一,判据
            # endpoint.papers-parse-intent.query 键接入前后不变)
            template=[{"role": "user", "content": EXAM_INTENT_PARSE_USER}],
            source_path="app/prompts/exam.py",
        ),
        PromptSpec(
            name=KB_DOCUMENT_SELECT,
            # 知识库文档选择器(T9):system+user 完整往返;候选列表(compact+
            # json.dumps 成品)整段走 {{documents}} 数据块槽
            template=[
                {"role": "system", "content": KB_DOCUMENT_SELECT_SYSTEM},
                {"role": "user", "content": KB_DOCUMENT_SELECT_USER},
            ],
            source_path="app/prompts/kb_docs.py",
        ),
        PromptSpec(
            name=DOCS_SEMANTIC_SPLIT,
            # 文档语义分割(T9):system+user 完整往返;正文截断成品走 {{content}}
            # (截断是数据序列化,留在调用点)
            template=[
                {"role": "system", "content": DOCS_SEMANTIC_SPLIT_SYSTEM},
                {"role": "user", "content": DOCS_SEMANTIC_SPLIT_USER},
            ],
            source_path="app/prompts/kb_docs.py",
        ),
    )
}
