"""试卷后台链的 prompt 宿主文案(T8,ADR 0001/0003)。

四个宿主,全部登记为单条 user message——它们是代码侧发给 Dify 工作流的 query
文本(wf5 出题/wf6 阅卷),没有独立的 system 往返:

- ``exam.generate_query``:文档驱动的常规出题;
- ``exam.generate_query_with_plan``:面试方案导向出题。与常规出题是**两个宿主**
  而不是一个模板的两个分支——ADR 0003 不做模板内分支,且迁移前两条文案字节
  已各自定型(判据见 prompt_render_diff 的 `exam.generate_query*.query` 键);
- ``exam.repair_query``:补题请求的 special_requirements 装配(core 补题链产出,
  再作为数据块经 `{{requirements}}` 进入出题宿主);
- ``exam.grade_answer``:逐题阅卷文本(送 wf6;选择题直接比答案,不走本宿主)。

数据块(ADR 0003):科目、题型/题量/分值等配置行由调用点序列化后填
``{{requirements}}``/``{{count_lines}}``(可选段整段走块值,空则空串);
参考文档与面试方案全文经 Dify additional_inputs 传递,不在模板内。

输出格式尾块在两个出题宿主同文:Git 侧以 ``_EXAM_OUTPUT_FORMAT`` 单点定义
杜绝源头漂移;注册表里两条模板各含一份烘焙副本(同 chat 宿主的 memory_section
组合先例——registry 管的是宿主渲染形状)。

docs/prompt-inventory.md 记的 exam 内部双句式归一属 Phase 3 文案优化,
T8 只迁移不改写(spec Out-of-Scope),两变体逐字节维持原样。
"""
from __future__ import annotations

# 出题输出格式尾块:常规/方案两宿主共享的单点定义(拼进模板即成烘焙副本)
_EXAM_OUTPUT_FORMAT = (
    "请严格按以下结构化格式输出，每题之间用 *** 分隔，每题只占一条记录：\n"
    "题干|题型|选项|正确答案|分值|解析\n"
    "题型只能使用中文：单选题、多选题、简答题。不要输出 single_choice、multiple_choice、short_answer。\n"
    "单选题/多选题的选项用中文分号；分隔，例如：选项A；选项B；选项C；选项D。选项文本中不要再带 A.、B.、C.、D. 前缀。\n"
    "正确答案只填写选项字母或简答题要点，例如：A、AC、略。\n"
    "不要输出 Markdown 标题、编号列表或额外说明。"
)

# 常规出题(T8):原文自 app/services/exam_service.py `generate_exam` 逐字搬移;
# title/description/题型/题量/总分/分值表/特殊要求等配置行是序列化数据块,整段走
# {{requirements}}(调用点补前导换行,无配置行时为空串——模板无分支,ADR 0003)。
EXAM_GENERATE_QUERY_USER = (
    "请基于以下文档内容生成一份{{subject}}试卷\n"
    + _EXAM_OUTPUT_FORMAT
    + "{{requirements}}"
)

# 面试方案导向出题(T8):原文同上函数的 plan 分支;``{{count_lines}}`` 承载
# "本次共 N 题…" 行(含行尾换行,无题量配置时为空串)。
EXAM_GENERATE_QUERY_WITH_PLAN_USER = (
    "请基于下方【参考文档】生成一份{{subject}}笔试试卷，并参考【面试方案】调整出题重点。\n"
    "题目来源配比必须接近 8:2：约 80% 题目来自【参考文档】知识点，约 20% 题目来自【面试方案】中的能力验证点、风险点或追问方向。\n"
    "如果总题数较少，至少生成 1 道面试方案导向题，其余题目来自参考文档。\n"
    "参考文档题：题干、选项、参考答案和解析必须主要依据【参考文档】。\n"
    "面试方案导向题：可以围绕面试方案中的能力短板、风险点、追问方向设计情境题/简答题，但仍应尽量结合参考文档中的业务或知识背景。\n"
    "禁止把面试流程、面试安排、候选人评价原文直接改写成试题。\n"
    "{{count_lines}}"
    + _EXAM_OUTPUT_FORMAT
    + "{{requirements}}"
)

# 补题装配(T8):原文自 app/agent/chains/core.py `_generate_missing_exam_questions`
# 的 join+strip;``{{base_requirements}}`` 承载原卷特殊要求(含行尾换行,清洗后
# 为空时为空串),``{{existing_content}}`` 是已生成题目前 3000 字(数据块)。
# 渲染后整串 strip 的收尾形状留在调用点(与迁移前一致)。
EXAM_REPAIR_QUERY_USER = (
    "{{base_requirements}}这是补题请求。只生成缺失题目，不要重复已生成题目。\n"
    "已生成题目如下，请避开相同题干和知识点：\n"
    "{{existing_content}}"
)

# 逐题阅卷(T8):原文自 exam_service.py `submit_exam` 的 per_query 装配;
# ``{{options_section}}`` 整段走块值("选项：…"行含行尾换行,简答等无选项时为空串)。
EXAM_GRADE_ANSWER_USER = (
    "请对以下试题进行评分，仅返回该题的得分(数字即可)：\n"
    "题目类型：{{question_type}}\n"
    "题目内容：{{question_content}}\n"
    "{{options_section}}标准答案：{{correct_answer}}\n"
    "解析：{{explanation}}\n"
    "分值（满分）：{{max_score}}\n"
    "考生答案：{{student_answer}}\n"
    "请严格返回纯数字（可为小数），不要包含其他文字、单位或标点。如果用户没有作答，必须判0分，否则会收到惩罚！"
)
