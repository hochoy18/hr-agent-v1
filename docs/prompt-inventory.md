# Prompt 骨架盘点清单(Phase 0 产出)

Issue #2(T1)的交付物:Phase 0 纯重构收口后,全项目静态 prompt 骨架的单一事实源
清单,名字按 `ADR 0003` 的 `<分组>.<角色>` 拟定,供后续迁移票(Phase 1-3)直接引用。

扫描范围:`backend/app/`、`backend/skills/`、`backend/scripts/`、`backend/tests/dify_deepeval/`
(`.venv`/`__pycache__` 除外);判据是"该文本会原样进入一次 LLM/Dify 往返的指令部分"。

- 事实源代码位置:`backend/app/prompts/`(ADR 0001 指定落点,Phase 1 在此补名字登记与
  registry 解析;Phase 0 只放合并出来的单一事实源定义)。
- 数据块(简历全文、候选人列表、SKILL.md 注入等)由调用方运行时序列化拼入,不是资产,
  不进本清单。

## 一、Phase 0 收口动作记录

### 1. 死 prompt 删除(2 处)

| 位置(删除前) | 文案 | 判据 |
| --- | --- | --- |
| `app/services/llm_service.py` `summarize_text`(原 178-200 行) | "请用不超过{N}个词提供以下文本的简洁摘要:" | 全仓 0 调用方(含 tests/scripts 扫描) |
| `app/services/resume_evaluation_service.py` `_build_evaluation_prompt`(原 1145-1172 行) | "职位信息:…请严格按照JSON格式返回评价结果。" | 全仓 0 调用方;活跃路径的等价 prompt 在 `_get_default_evaluation_model` |

回归保险:`tests/test_phase0_prompt_convergence.py::TestDeadPromptsRemoved` 断言两方法不再存在。

### 2. 重复集群合并(3 组)与措辞取舍

| 集群 | 合并前 | 合并后事实源 | 采纳版本 / 舍弃版本与理由 |
| --- | --- | --- | --- |
| 记忆注入前缀 | 4 处 2 种句式:`routing_agent.py:135`、`nodes/chat_agent.py:75,96`(句式 B"供理解当前消息参考");`chains/core.py _format_memory_for_prompt`(句式 A"仅用于理解上下文和指代,不要逐字复述",扇出至 editing/core/resources 共 5 个调用点) | `app/prompts/fragments.py`(`fragments.memory_header`,即 `MEMORY_HEADER` + `build_memory_section`) | **采纳 A**。A 约束更完整(额外禁止逐字复述),且面试/编辑/解析链的渲染文本因此字节不变(满足 AC 的高风险链路零 diff);B 被替换,routing/chat 前缀文案变化是有记录的预期差异 |
| 邮件草稿 prompt | 2 处双胞胎:`chains/core.py _build_skill_email_draft_prompt`(流式路径,精简版) vs `skills/hr-agent-email/scripts/email_workflow.py run_draft_phase`(内联,超集版) | `app/prompts/skill_email.py` `build_skill_email_draft_prompt`;两处调用同一函数 | **采纳 skill 版**。它是非流式主生成路径,且为超集:角色句"你是专业 HR。"、主题/正文结构提示、"不要把具体的面试题目发给候选人"防泄漏条款。流式路径自此获得同样约束;两路径行为一致是本集群的目的 |
| JD/评分标准生成 query | 2 套:`chains/resources.py _build_jd_query/_build_scoring_criteria_query`(agent 链) vs `api/v1/endpoints/hr_workflows.py` generate-jd/generate-scoring-criteria 内联(REST 端点) | `app/prompts/dify_queries.py` `build_jd_query` / `build_scoring_criteria_query`;链与端点各传自己的数据块与标签字段 | **采纳 agent 链版**。端点评分句式的固定权重 40/30/15/15 与产品"总分100分"口径(resume total_score、远端 scoring-criteria)冲突;端点 JD 引导句"请基于给定要求"信息量低于链版。端点渲染文本变化是预期差异;链版字节不变 |

邮件 prompt 中原第三种记忆标号"历史上下文:"(2 处)随宿主合并统一改走
`fragments.memory_header`,不再存在第三种句式。

被舍弃的端点文案原文存档(取自 git `2d1cd08:backend/app/api/v1/endpoints/hr_workflows.py`,
仅作记录,代码中已不存在;`dify_queries.py` docstring 所指的记录即本段):

```text
# generate-jd 旧引导句(其后"岗位名称：/部门：/经验要求："标签行版式与共享 builder 相同)
请基于给定要求，生成岗位JD。要求如下：{requirements}

# generate-scoring-criteria 旧骨架(固定权重版;\n 表示原串中的显式换行符)
请基于以下JD内容，生成详细的简历评分标准：\n{jd_content}
\n请生成包含以下维度的评分标准：
1. 技能匹配度（40%）
2. 工作经验匹配度（30%）
3. 教育背景匹配度（15%）
4. 项目经验匹配度（15%）
\n每个维度请提供具体的评分细则和分数区间。
(再追加 岗位名称/经验要求/学历要求/技能要求 标签行)
```

### 3. 渲染文本 diff 证据(一次性 golden 对比,接缝 ② 的补充判据)

合并前后各渲染一次同一组调用点(相同样例输入:记忆文本、用户需求、SKILL.md 占位、
JD 样例),对比 13 个渲染键:

- **字节一致(7)**:`core._format_memory_for_prompt`(空/非空)——面试候选解析、
  编辑链、指代消解等 5 个调用点的记忆块;**`_build_memory_augmented_prompt`(空/非空)**;
  **`resources._build_jd_query`**;**`resources._build_scoring_criteria_query`**(agent 链
  Dify query);`email_workflow.run_draft_phase.prompt(nomem)`。
  → 高风险链路(面试)与非合并路径零 diff,AC"非预期差异为零"成立。
- **预期差异(6)**:`core` 邮件 builder(取超集文案)、`email_workflow.run_draft_phase.prompt`
  (仅记忆标号改 canonical 头句)、`endpoint.generate-jd.query`、
  `endpoint.generate-scoring-criteria.query`(含 minimal 变体)——全部对应上表取舍记录,
  逐行 diff 与记录一致,无第三类差异。

`interview_prompts.py`、`interview_service.py`、`app/rules/` 在本票中未改动,面试评估
三个 system prompt 与其渲染档位文本天然零 diff;面试链唯一被触碰的接缝是候选解析 prompt
里的记忆块(上表字节一致项)。

## 二、骨架清单(名字 = `<分组>.<角色>`,迁移票引用锚点)

状态:`P0` = 本票已收口为单一事实源;`活跃` = 单一位置待 Phase 1 登记;
`近重复` = Phase 3 前允许并存、迁移时二选一(备注列指明对象);`测试侧` = deepeval judge。

### fragments / global / router / chat(Phase 1 核心分组)

| 名字 | 事实源位置(现状) | 调用点 | 状态/备注 |
| --- | --- | --- | --- |
| `fragments.memory_header` | `app/prompts/fragments.py` | routing_agent、chat_agent×2、core 记忆块扇出(editing×2、core×2、resources×1)、email 宿主 | P0 |
| `global.system` | `app/services/llm_service.py:42`(`LLMService.system_prompt`) | 所有 generate/stream_response 默认 system;`nodes/chat_agent.py` create_agent 复用 | 活跃 |
| `global.context_wrap` | `app/prompts/catalog.py` `GLOBAL_CONTEXT_WRAP_USER`(迁移前:`llm_service.py` generate/stream 两处 "相关上下文: {context}…" 双写) | `llm_service._build_context_message` ← generate_response/stream_response | T9 已迁 registry(双写归一为单宿主,两条路径渲染同字节;`message_text_safe` 单消息形状护栏) |
| `global.suggestions` | `app/prompts/catalog.py` `GLOBAL_SUGGESTIONS_USER`(迁移前:`llm_service.py` `generate_suggestions` 内联 f-string) | `llm_service._build_suggestions_prompt` ← chat_service.py:266 | T9 已迁 registry(骨架化逐字;query/context 走数据块槽) |
| `router.react_decision` | `app/agent/routing_agent.py:62`(system)+ `:137`(human 消息框架) | run_router_agent(观察型 ReAct) | 活跃(system+human 一个往返形状) |
| `router.intent_classify` | `app/prompts/catalog.py` `ROUTER_INTENT_CLASSIFY_USER`(迁移前:`app/services/intent_service.py:73` 内联) | `_build_intent_classify_prompt` ← classify_intent_with_llm ← endpoints/intent_router.py | T9 已迁 registry(遗留分类器收编进 router 分组;骨架化逐字,query 走槽) |
| `chat.answer_with_memory` | `app/agent/chains/core.py` `_build_memory_augmented_prompt` | nodes/legacy.py:108(chat 兜底) | 活跃 |

### jd / criteria / editing / resources

| 名字 | 事实源位置 | 调用点 | 状态/备注 |
| --- | --- | --- | --- |
| `jd.generate_query` | `app/prompts/dify_queries.py` `JD_GENERATE_QUERY_USER` + loader 化 `build_jd_query`(迁移前:dify_queries 内联组装) | resources.py wf1(同步/流式)、endpoints/hr_workflows.py generate-jd | P0 → T7 已迁 registry(builder 接缝,**AC2:端点与链两处调用共用同名户头,无第二户头——端点零改动即被治理**);需求标签行整段走 `{{label_lines}}` 块值 |
| `jd.parse_requirements` | `app/prompts/resources.py` `JD_PARSE_REQUIREMENTS_USER`(迁移前:`app/agent/chains/resources.py` `_parse_requirements` 内联) | nodes/jd.py、core.py jd 链 | 近重复(vs `endpoint.requirements_parse`)→ T7 已迁 registry(链侧骨架;端点副本归 Phase 3 归一);记忆段走 `{{memory_section}}` 块值;**R1 改写票**(Issue #14)见本文五节;**#39 语义扩展改写**见七节(registry v2 已晋升 @production) |
| `criteria.generate_query` | `app/prompts/dify_queries.py` `CRITERIA_GENERATE_QUERY_USER` + loader 化 `build_scoring_criteria_query`(迁移前:dify_queries 内联组装) | resources.py wf2(同步/流式)、endpoints/hr_workflows.py generate-scoring-criteria | P0 → T7 已迁 registry(同 `jd.generate_query` 接缝,端点/链共用一个户头);可选标签行走 `{{label_lines}}` 块值,`jd_content` 为空时 `\n\n` 邻接保持 |
| `editing.jd_request_parse` | `app/prompts/editing.py` `EDITING_JD_REQUEST_PARSE_USER`(迁移前:`app/agent/chains/editing.py:47` 内联) | nodes/editing.py | T7 已迁 registry(`build_jd_request_parse_prompt` 接缝);JSON 单花括号字面量原样留在模板,记忆段走 `{{memory_section}}` |
| `editing.criteria_request_parse` | `app/prompts/editing.py` `EDITING_CRITERIA_REQUEST_PARSE_USER`(迁移前:editing.py:117 内联) | nodes/editing.py | T7 已迁 registry(`build_criteria_request_parse_prompt` 接缝);同左 |
| `editing.jd_rewrite` | `app/prompts/editing.py` `EDITING_JD_REWRITE_USER`(迁移前:`_rewrite_jd_content` 内联) | nodes/editing.py | T7 已迁 registry(`build_jd_rewrite_prompt` 接缝);原 JD/修改要求走槽 |
| `editing.criteria_rewrite` | `app/prompts/editing.py` `EDITING_CRITERIA_REWRITE_USER`(迁移前:`_rewrite_criteria_content` 内联) | nodes/editing.py | T7 已迁 registry(`build_criteria_rewrite_prompt` 接缝) |
| `resources.delete_request_parse` | `app/prompts/resources.py` `RESOURCES_DELETE_REQUEST_PARSE_USER`(迁移前:`app/agent/chains/resources.py:49` 内联) | nodes/resources.py | T7 已迁 registry(`build_delete_request_parse_prompt` 接缝) |

### interview(Phase 2 分组)+ judge

| 名字 | 事实源位置 | 调用点 | 状态/备注 |
| --- | --- | --- | --- |
| `interview.plan_query` | `app/prompts/interview.py` `INTERVIEW_PLAN_QUERY_USER`(迁移前:`app/agent/chains/resources.py` `_build_interview_plan_query` 内联,wf4) | resources.py 同步/流式 | 近重复(vs `endpoint.plan_query`)→ T7 已迁 registry(零槽静态骨架;interview 组本就在白名单,随 sync+晋升自动生效);端点副本归 Phase 3 归一 |
| `interview.candidate_resolve` | `app/prompts/interview.py` `INTERVIEW_CANDIDATE_RESOLVE_USER`(迁移前:`app/agent/chains/core.py` `_resolve_interview_candidate` 内联) | agent_service.py:223 | T7 已迁 registry(`build_candidate_resolve_prompt` 接缝);候选人列表整段走 `{{candidate_list}}` 块值("无已评分候选人"兜底串在调用点),记忆块经 fragments |
| `interview.speaker_role` | `app/prompts/interview.py` `SPEAKER_ROLE_SYSTEM`+`SPEAKER_ROLE_USER`(迁移前:`app/services/interview_prompts.py` + interview_service 内联 user 框架;载体模块 T5 退役) | generate_structured(候选人说话人指认) | T5 已迁 registry(`speaker_role_messages` 接缝);转写节选/说话人列表走数据块槽 |
| `interview.qa_judge` | `app/prompts/interview.py` `QA_JUDGE_SYSTEM`+`QA_JUDGE_USER`(迁移前:同上载体) | 逐组判定 | T5 已迁 registry(`qa_judge_messages` 接缝);`app/rules/interview_rules_v1.json` + `app/rules/render.py` 渲染的档位文本经 `{{rule_header}}`/`{{field_definitions}}` 数据块槽注入,每次随当前规则文件,不单独立户(AC2) |
| `interview.analysis` | `app/prompts/interview.py` `ANALYSIS_SYSTEM`+`ANALYSIS_USER`(迁移前:同上载体 + `_build_user_prompt` 两变体;两变体差 T5 起为槽值,骨架唯一) | 打分调用 | T5 已迁 registry(`analysis_messages` 接缝);derivation 档位表走 `{{scoring_rules}}` 槽,同判据;自研版本常量 `v3.5-rule-scored` 退役,evaluation.prompt_version 记 `interview.analysis@vN`/`@fallback`(AC4) |
| `judge.dify_eval` | `app/prompts/catalog.py` `JUDGE_DIFY_EVAL_SYSTEM`(迁移前:`tests/dify_deepeval/dify_eval_judge.py` 内联"你是严格的评估裁判…") | deepeval 裁判 | T5 已登记(`dify_eval_judge._messages` 按名字引用,AC3);`judge` 不在白名单时直通兜底常量、零网络(测试离线纪律);T6 起评估套件用 `PROMPT=judge.dify_eval@vN` 钉注入做 A/B(版本证据进 trace 与报告 `_meta.prompt`) |

### exam / email / resume / rag / kb / docs(Phase 3 扫尾)

| 名字 | 事实源位置 | 调用点 | 状态/备注 |
| --- | --- | --- | --- |
| `exam.intent_parse` | `app/prompts/exam.py` `EXAM_INTENT_PARSE_USER`(迁移前:`app/api/v1/endpoints/hr_workflows.py` 试卷意图解析 prompt,wf5 task=parse_exam_intent 内联) | `build_exam_intent_parse_prompt` ← endpoints/hr_workflows.py | T9 已迁 registry(端点旁路逐字收编为骨架;JSON 单括号字面原样保留在模板,`{{text}}` 走数据块槽) |
| `exam.generate_query` | `app/prompts/exam.py` `EXAM_GENERATE_QUERY_USER`(迁移前:`app/services/exam_service.py` `generate_exam` 内联组装,常规模板;`chains/core.py` `_build_exam_special_requirements` 注入保留) | wf5(exam_service、endpoints) | T8 已迁 registry(`_build_exam_generate_query` 接缝);标题/题量/分值等配置行留在调用点序列化,走 `{{requirements}}` 槽。core 特需句(8:2 配比)与面试方案分支句式近重复,**归一 deferred 到 Phase 3**——迁移只收编不改写,保与迁移前逐字节一致。**T9 收口**:core `_build_exam_special_requirements` 的 8:2 规则句删除,唯一文案源=`exam.generate_query_with_plan` 骨架(见下节归一记录) |
| `exam.generate_query_with_plan` | `app/prompts/exam.py` `EXAM_GENERATE_QUERY_WITH_PLAN_USER`(迁移前:exam_service `generate_exam` 面试方案分支内联) | wf5 方案分支 | T8 已迁 registry;两分支=两宿主(ADR 0003 不做模板分支),8:2 配比句与题数行(`本次共 N 题…`)分走骨架与 `{{count_lines}}` 数据块槽 |
| `exam.repair_query` | `app/prompts/exam.py` `EXAM_REPAIR_QUERY_USER`(迁移前:`app/agent/chains/core.py` `_generate_missing_exam_questions` 内联) | 补题 → exam_service.generate_exam | T8 已迁 registry(`_build_exam_repair_requirements` 接缝);渲染成品再作为 `{{requirements}}` 数据块进出题宿主,补题指令本身只此一处 |
| `exam.grade_answer` | `app/prompts/exam.py` `EXAM_GRADE_ANSWER_USER`(迁移前:exam_service `submit_exam` 逐题内联) | wf6 逐题阅卷 | T8 已迁 registry(`_build_exam_grade_query` 接缝);可选"选项："行整段走 `{{options_section}}` 块值;选择题直接判分路径不触本宿主 |
| `email.skill_draft` | `app/prompts/skill_email.py` `EMAIL_SKILL_DRAFT_USER` + loader 化 `build_skill_email_draft_prompt` | core.py 流式、`skills/hr-agent-email/scripts/email_workflow.py` | P0 → T8 已迁 registry(两调用点签名不变、零改动);SKILL.md 全文经 `{{skill_markdown}}` 数据块槽注入,不进 registry(ADR 0003,T8 测试含结构性断言) |
| `resume.jd_auto_match` | `app/prompts/resume.py` `RESUME_JD_AUTO_MATCH_USER`(迁移前:`resume_evaluation_service.py` `_match_best_jd` 内联) | 邮件收件自动匹配 | T8 已迁 registry(`_match_best_jd` 接缝);主题/简历/JD JSON 走槽,8000/12000 截断与尾部 `"\n\n "` 遗留拼接留在调用点 |
| `resume.evaluate_model` | `app/prompts/resume.py` `RESUME_EVALUATE_MODEL_USER`(迁移前:`resume_evaluation_service.py` `_get_default_evaluation_model` 返回内联文本) | wf3 query 载荷(`_call_dify_evaluation`) | T8 已迁 registry(零槽静态宿主);**远程 scoring-criteria 存在时 `_get_evaluation_model` 整体覆盖默认文案,该路径不经过 loader**(AC2 原样保留,registry 只管默认文案) |
| `resume.evaluate_model_structured` | `app/prompts/resume.py` `RESUME_EVALUATE_MODEL_STRUCTURED_USER`(票 #40 新建) | wf3 query 载荷(有 confirmed 版本时,`render_scoring_dimensions_query` ← `resume_prescreen.py`) | 票 #40 已迁 registry;单槽宿主 `{{scoring_dimensions}}` 走数据块(维度 JSON,`build_scoring_dimensions` 从 confirmed 推导);骨架与 `resume.evaluate_model` 同形(提取字段清单/输出 JSON 契约逐字沿用),`_parse_ai_response` 零回退 |
| `rag.query_enhance` | `app/prompts/catalog.py`(迁移前:`rag_service.py` `_enhance_query_for_kb` 内 ChatPromptTemplate) | KB_QUERY_ENHANCE_ENABLED 门控 | T4 已迁 registry;改前为全项目唯一 LangChain 模板载体,载体自此退役 |
| `rag.answer` | `app/prompts/catalog.py`(迁移前:`rag_service.py` `_create_rag_chain_with_docs`) | RAG 有上下文回答 | T4 已迁 registry(`_kb_answer_messages` 接缝) |
| `rag.kb_routing` | `app/prompts/catalog.py`(迁移前:`rag_service.py` `_should_use_knowledge_base` f-string 内联) | 知识库路由分类 | T4 已迁 registry(`_kb_routing_prompt` 接缝) |
| `rag.general_answer` | `app/prompts/catalog.py`(迁移前:`rag_service.py` `_create_general_chat_chain`) | 无知识库直答 | T4 已迁 registry(`_general_chat_messages` 接缝) |
| `kb.document_select` | `app/prompts/kb_docs.py` `KB_DOCUMENT_SELECT_SYSTEM`+`KB_DOCUMENT_SELECT_USER`(迁移前:`app/services/kb_selection_service.py` `select_best_document` 英文 system + user 内联) | `build_kb_document_select_messages` ← 文档选择(试卷/意图链共用) | T9 已迁 registry(system+user 完整往返两槽宿主,`render_messages_safe` roles=(system,user) 护栏;候选文档 `json.dumps(compact)` 走 `{{documents}}` 数据块槽,不进 registry) |
| `docs.semantic_split` | `app/prompts/kb_docs.py` `DOCS_SEMANTIC_SPLIT_SYSTEM`+`DOCS_SEMANTIC_SPLIT_USER`(迁移前:`app/services/enhanced_document_service.py` `get_semantic_split_points` 内联) | `build_docs_semantic_split_messages` ← 文档语义分割点 | T9 已迁 registry(截断 `content[:10000]` 留在调用点,成品走 `{{content}}` 数据块槽;两槽 system+user 宿主) |

### endpoint 遗留(T9 已与各链归一)

| 名字 | 旧位置 | 归一结果(T9) |
| --- | --- | --- |
| `endpoint.requirements_parse` | `app/api/v1/endpoints/hr_workflows.py:67`(wf1 parse-requirements 内联 "你是一个招聘助手。请从以下中文需求中提取结构化字段…") | **已归一**:端点改走链侧 `app.prompts.resources.build_jd_parse_requirements_prompt("", request.text)`(户头 `jd.parse_requirements`,无记忆 → `{{memory_section}}` 填空串);旧文案退出端点文件。判据回归在 `test_prompt_t7` 的 `test_endpoint_legacy_wording_normalized_at_t9`(断旧措辞 NOT in 端点源码)。预期渲染差异见本文末"三、计数核对" |
| `endpoint.plan_query` | `app/api/v1/endpoints/hr_workflows.py:414`(wf4 generate-interview-plan 内联 "请根据简历和JD要求生成面试方案") | **已归一**:端点改走 `app.prompts.interview.build_interview_plan_query_prompt()`(户头 `interview.plan_query`,零槽静态宿主);旧措辞退出端点文件。渲染由旧 17 字符变宿主 32 字符,预期差异 |
| `endpoint.exam_intent_parse`(未单列) | 同上文件 wf5 | T9 收编为新宿主 `exam.intent_parse`(见 exam 节),非归并到既有链侧——端点试卷意图解析无链侧对应物,原文逐字骨架化 |

**归一三处逐字节差异(渲染 diff 基线复跑印证,见 `prompt_render_diff` T9 键)**:
`endpoint.parse-requirements.query`(旧端点文案 → 链侧宿主渲染,措辞由"你是一个招聘
助手"改"你是招聘助手…提取结构化字段"骨架,记忆段空);`endpoint.generate-interview-plan.query`
(17 → 32 字符);`exam.special_requirements.context/.context(empty)/.context(nobase)`
(core 特需 8:2 规则句删除,基句+方案包装逻辑不变,规则句唯一源回到
`exam.generate_query_with_plan` 骨架)。其余键(含 papers-parse-intent、router、kb、
docs、suggestions、context_wrap、noctx)与迁移前逐字节一致——白名单关闭态捕获为证。

## 三、计数核对

- 本清单具名资产 **37 个**(含 1 个 fragment、1 个测试侧 judge、2 个 endpoint 遗留、
  3 组近重复)。已进 registry 的户头:至 T9 前(HEAD=T7/T8 收口后)为 **29 个**(catalog
  `PROMPTS` 全量,含 fragments 与测试侧 judge;endpoint 遗留与 kb/docs 等未收编宿主不在其列;
  T8 先落 19 户,T7 晚于 T8 落地再 +10,见 runbook §六一致性门注)。
- **T9 收口(全量迁移完成)**:catalog `PROMPTS` 现为 **35 个**,十六分组
  (global×3、fragments×1、router×2、chat×1、rag×4、interview×5、judge×1、exam×5、
  resume×2、email×1、jd×2、criteria×1、editing×4、resources×1、kb×1、docs×1)。
  较 T8 +6 = T9 六宿主(`global.context_wrap`/`global.suggestions`/
  `router.intent_classify`/`exam.intent_parse`/`kb.document_select`/`docs.semantic_split`)。
  原"37 具名/约 31"的口径已随之收敛:3 组近重复经 T7/T9 **归并不新立户头**
  (`jd.parse_requirements`、`interview.plan_query` 链侧宿主已存在,端点副本 T9 退出;
  `global.context_wrap` 双写收为单宿主;exam 特需 8:2 句删除回归 `generate_query_with_plan`
  骨架),2 个 endpoint 遗留不再是独立户头,`exam.intent_parse` 为端点旁路新立宿主。
- **判据(AC1)**:白名单列全部分组(见 runbook T9 节 16 组)后,仓内已无游离于
  `backend/app/prompts/` 之外的 prompt 指令文本——**兜底常量镜像**(`catalog.py`/各分组模块
  内与 registry 逐字同源的常量,sync/一致性测试防漂)与**数据块序列化器**
  (调用方 `json.dumps`/`content[:10000]` 截断/标签行拼装等,非指令骨架)除外;
  回归由 `test_prompt_t9_bypass_sweep_chain.py::TestStructuralLiterals` 的
  legacy-gone 扫描(`app/skills` 范围)+ owner 表钉死,`prompt_render_diff.py` T9 键的
  白名单关闭态捕获逐字节印证迁移前行为。
- **T10 验收收口(Issue #11)**:35 户口径不再只是本文记录,已由
  `backend/tests/test_prompt_t10_full_acceptance.py` 机械钉死——离线账本层(名册/分组
  账目/16 组白名单串与 `.env.example`、runbook 三处互钉)+ 活体审计层(registry==
  catalog 无游离、每户 @production=latest=与 Git 同 hash),常驻全量 pytest。治理闭环
  一次性演练(改文案→sync→晋升→回滚秒级→trace 版本关联→漂移报警→终态归位,23 项
  全绿)当时由 MLflow 时代的 p10 链演练脚本承担(已随 Issue #21 净退场删除,历史见
  git;证据记录在 Issue #11)。#19 换轨后等价验收面 = runbook §四 T10 节常驻门 +
  `scripts/test_langfuse_p2_prompts.py` 活体(幂等复跑/pin A/B/失联回退,全程不制造
  临时版本——平台无删版本 API,旧演练模式不再重跑)。
- **票 #40(JD 解析统一 03,新立户头)**:catalog `PROMPTS` 现为 **36 个**,resume 分组
  **×2→×3**——新立 `resume.evaluate_model_structured`(wf3 结构化维度 query 宿主,
  维度 JSON 走 `{{scoring_dimensions}}` 数据块槽,ADR 0003)。T10 名册与分组账目
  已随票改 36(`test_prompt_t10_full_acceptance.py`),registry 已 sync+@production
  晋升,一致性体检 36 项 0 异常;上方 35 户口径为 T9/T10 收口时点的历史记录。
- 与 spec 里"约 25 个"的估算,最终收口 **35 个**(差 +10):估算基于早期人工盘点,
  本次全量扫描把端点遗留、自动匹配、文档分割等小调用点显性化了。**后续票以本清单
  为准**;"~25" 视为同数量级估算,T10 验收(AC1)即按 35 户盘账通过,此尾差就此关闭。
- 调用点侧(代码位置数):Phase 0 前约 39(spec 口径),收口后事实源定义数即本表,
  3 个 P0 集群的 8 个旧调用位置(4+2+2)已指向 3+1 处定义。

## 四、验证与约束

- 机械判据:全量 `pytest`(含 dify_deepeval 离线模式)绿 = 行为零 diff 的接缝 ②。
- 结构性不变量:`tests/test_phase0_prompt_convergence.py` 断言三集群"字面量只出现在
  事实源文件" + 死 prompt 已删,防再漂移;扫描范围为 `backend/app/`、`backend/skills/`、
  `backend/scripts/`(`backend/tests/` 因测试文件自带针脚字面量而按设计排除)。
- 渲染 diff 证据:见本文"一.3";对比工具已入库 `backend/scripts/prompt_render_diff.py`
  (capture/diff 两模式,基线可用 `git stash`/历史 checkout 复跑),证据可复现。
  清单与措辞取舍以本文为准。
- 本票未触碰任何 MLflow 能力;Phase 1 起 `app/prompts/` 常量即 sync 的事实源。

## 五、改写票记录

### R1 `jd.parse_requirements`(Issue #14,2026-12-07)

- **性质**:改写票——首次对已收编资产做措辞级重写(前 10 票均为迁移票,判据是
  "白名单关闭态字节不变";改写票的判据是"质量不比旧版差",见 Issue #14 通过线)。
- **冻结契约**:10 字段名(前后端协议)、槽位集 `{memory_section, text}`、末行骨架
  `{{memory_section}}用户需求：{{text}}` 逐字节不变;链侧
  (`_parse_requirements`/`_normalize_requirements`/`_fallback_parse`)与端点零代码改动。
- **预期差异(render_diff 关闭态恰 3 键翻转,零多余)**:
  `jd.parse_requirements.prompt`、`jd.parse_requirements.prompt(nomem)`、
  `endpoint.parse-requirements.query`——同一常量经两渲染变体 + T9 归一的端点 builder
  到达的三键;其余 70+ 键字节不变,即改写未越户头的机械证明。
- **内容变化(取舍)**:开头句式"你是招聘助手"→"你是招聘需求解析器"(角色收窄);
  新增 10 字段逐条规则(Q16 值域:education 大专/本科/硕士/博士/不限 归一、
  experience 区间修格式+开放表述透传、job_type 未提及必须 null、
  skills/benefits 必须字符串数组、location 纯城市名、salary X-YK/X-Y万/年+面议保留)、
  JSON 返回骨架、1 完整 1 稀疏两个 mini 示例;保留并强化"不推断默认/不回声原句/
  记忆指代以当前为准"纪律。旧版无归一化规则是 8 例基线失败的根因(见评测报告)。
- **质量验证(A/B)**:`backend/tests/jd_parse_deepeval`(19 例×3 遍+GEval 裁判,
  兜底命中=失败并披露)对 `@1`(旧)与新版本各跑一轮,
  `backend/scripts/jd_parse_gate.py` 按四线判定;报告落 `backend/evals/reports/`。
- **follow-up(Issue #14,2026-12-07)——补"原始输出格式纪律"评测线**:
  - 动机:改写票新增的"只输出裸 JSON / 无 ``` 围栏 / skills 必须字符串数组 / 恰好 10 键"
    等**格式指令**,原四线**测不到**——链侧 `_safe_json_loads` 会剥围栏、从散文抠 `{.*}`、
    `_normalize_requirements` 会把字符串 skills 拆成数组并补/丢键;清洗后的 `parsed`
    对违规完全不可见(兜底不命中,GEval 裁判拿的是 `json.dumps(parsed)`)。模型可在
    无视新格式指令的情况下仍拿 100%。
  - 判据:新增 `run_format_rules(原始响应)`(零 token、零网络),六项 `format.*` 并入每遍
    `rule_score` 与 `case_pass`;`test_jd_parse` 用 `capture["response"]`(清洗前原文)跑该线。
    离线 selfcheck 补 8 例钉死其松紧(围栏剥壳、散文包裹、缺/多/重复键、字符串数组、
    非字符串值、坏 JSON 不崩、静默修复对照)。
  - 哨兵:报告新增 `avg_raw_len`/`avg_llm_ms`(啰嗦/延迟哨兵,单发节点无 StepEfficiency 可言)。
  - 门禁:加线⑤"啰嗦软线"(after `avg_raw_len` > before×`--len-ratio` 默认 1.2 仅告警,不判红,
    缺 `avg_raw_len` 的旧报告自动跳过)。**口径提示**:因 `case_pass` 现含格式线,旧留档
    报告与新报告不可直接比①③;若要刷新基线,`@1`/新版本两侧皆需用新套件重跑。
- **中间态红灯(属预期,非回归)**:自本条 commit 起至 sync+晋升完成,
  `test_prompt_consistency` 与 t10 活体层 3 项红"@production 与 Git 不符"——
  漂移探测器的本职;晋升后自然归绿(终态判据)。
- **晋升与回滚**:sync 生成新版本后,@production 移动由人工执行(治理约定);
  回滚 = 别名指回旧版本,秒级。

## 六、票 #38 记录(JD 解析统一——strict 通道接线、T9 钉测改写与 schema 活体修正)

- **接线与渲染单源**:`jd.parse_requirements` 宿主 builder 的渲染唯一发生在
  `app/services/requirement_parser.py::RequirementParser.parse`(通道分叉前);
  链侧 mixin `_parse_requirements` 与 REST parse 端点均薄委托(端点 Dify 退场,
  wf1 仅剩 JD 生成)。`prompt_render_diff.py` 的 `jd.parse_requirements.prompt`/
  `(nomem)`/`endpoint.parse-requirements.query` 三键**捕获接缝改为新接线的出口**
  (链侧=legacy 假 LLM 记录 prompt;端点=假 `LLMClient.complete_json` 捕
  `messages[0]["content"]`),键值与迁移前基线 64/64 字节全等,无变化项。
- **T9 钉测三处预期差异**(tests/test_prompt_t9_bypass_sweep_chain.py):
  断言对象从「endpoint→Dify query」改为「service→LLMClient payload」——
  `patch_endpoint_dify`+sink 换成 `patch_parser_egress`(假 complete_json 收
  messages),`call_parse_requirements_endpoint` 签名不变;bound-to-jd-host 与
  renders-registry-【v4】两例的字节/调用序判据原样成立。结构性字面量钉测
  (T7 `test_endpoint_legacy_wording_normalized_at_t9`)随之改写:
  `build_jd_parse_requirements_prompt` 从「须出现在 hr_workflows.py」翻转为
  「不得出现(渲染随迁 parser)+ 须出现在 requirement_parser.py(单源)」。
- **schema 取舍(活体修正,重要)**:初版 RequirementDraft 按 OpenAI strict 惯例
  「10 键非空 + 缺值 ""/[] 映射 None」——19 例活体评测 8 例判负,失败全为
  **必填压力下的常识编造**(默认「全职」、按岗位虚构薪资/福利/城市,
  「随便编一个」对抗样本整档编造;判负 8 例清单见报告
  `jd_parse_strict-channel_20261214_083739.json`,11/19)。实测 token-plan/dashscope 的 json_schema
  strict 接受 Pydantic `Optional[...]`(anyOf null)联合且键仍全 required
  (探针 `scripts/probe_token_plan_strict.py` P1–P5 ALL GREEN),故终版:
  **10 键全 required、值域含 null,schema 与 prompt「缺值输出 null」契约直陈一致**;
  normalize_requirements 的 ""/[]→None 映射保留作兜底。描述面(字段 description)
  加「仅原文明示/禁止默认全职/不按岗位估薪资」纪律,并配代码闸门
  `_NONE_WORD_RE` 整句清洗(「暂无额外福利」类否定句不落 benefits/
  additional_requirements)。prompt 字节冻结未动——**schema 描述面是 strict 通道
  唯一的逐字段矫正面**,这是本票最重要的机制发现。
- **三变量两极 A/B**(env 开关 `JD_PARSE_REQUIREMENTS_CHANNEL`/
  `JD_PARSE_TEMPERATURE`/`JD_PARSE_ENABLE_THINKING`,均 #38 临时、一版后删):
  | 极 | 通道/参数 | 结果(19 例×3,jd_parse_deepeval) |
  | --- | --- | --- |
  | 新(生产默认) | strict 直连 json_schema,temperature=0,enable_thinking=False | 18/19(case_pass 含裁判线;唯一红=jp_golden_jd_002 某遍 GEval 0.7 离群,单例复跑绿、裁判 reason 全文肯定)。**规则侧 19/19:rule_score 1.0、兜底命中 0/57、格式违规 0**;avg_judge 0.9947;avg_raw_len 205.1;avg_llm_ms **1330**。报告 `jd_parse_strict-nullable_20261214_085344.json`,复跑绿 `…-rerun002_20261214_085507.json`;Langfuse mirror 19 例(载体=#21 后的 Langfuse experiment) |
  | 思考对照 | 同上,enable_thinking=True | 19/19(规则线,裁判关);兜底 0、格式违规 0;avg_raw_len 199.4;avg_llm_ms **3928**(vs 关思考 1330,**2.95×**)——思考开并不破坏准确率(nullable+prompt 契约下照样全绿),关思考的收益是**延迟/成本**,非正确性。报告 `jd_parse_strict-thinkon_*.json` |
  | 旧 | legacy LLMService 直连,temperature=0.7,思考端点默认开 | 19/19(规则线,裁判关);兜底命中 **0**/57、格式违规 0——现 prompt 契约下模型自发吐合规 JSON,legacy 的"绿"靠模型纪律而非 wire 保证;avg_raw_len 198.8;avg_llm_ms **3937**(thinking 开致 2.96× 慢)。报告 `jd_parse_legacy-direct-temp07-thinkon_20261214_085419.json` |
  取舍结论:strict 极以 **wire 级形状保证(schema 强制,非运气)+ 硬失败语义 + 低延迟**
  胜出(旧→新 2.96× 提速,第三极归因:其中 ~2.95× 由关思考贡献,schema/temperature
  切换本身不增耗时);legacy 全绿恰说明其非确定性风险不可见(无 schema 兜底,下次模型/
  temperature 漂移即裸奔)。旧极 transport 已是直连(Dify 对 parse 已退场),「Dify
  transport」极不可复现,由迁移前评测封板数据佐证。**探针 P5 补充事实**:编造诱导样本走**单行
  精简消息**时照样编造(P5 初版红),换**生产 prompt 消息**后全落 null(绿)——
  抑制编造的是「冻结 prompt null 契约 + nullable schema」组合,schema 单独不背这个锅。
- **幽灵网关调查(票载交付 7)**:dev 机 `.env` 的
  `GATEWAY_BASE_URL=http://127.0.0.1:5000/gateway/mlflow/v1` 端口被 macOS
  ControlCenter(AirPlay Receiver)占用,POST 返回 HTTP 403(lsof/curl 实证)。
  结论:REST parse 端点迁移前走 DifyService(外网 dify.bananahochoy.online),
  **不经该网关,「一直静默失败」不成立于 REST 侧**;真正被网关打死的是**链侧**
  `_parse_requirements`(LLMService gateway 模式 `app/services/llm_service.py:62`)
  ——异常被旧 mixin 吞进 `_fallback_parse`,表现为「兜底命中率 100% 但无人察觉」,
  这正是 CONTEXT.md「兜底命中即判负」线存在的原因。REST 侧的历史静默点是
  Dify 返回非 JSON 时端点内联的正则兜底(与链侧 `_fallback_parse` 双实现漂移:
  城市表仅 11 城),本票随迁删除。#38 的 strict 通道固定 `mode="direct"` 绕网关,
  两个静默点同时消除。
- **探针裸 create 豁免留痕(code-review Standards 轴补记)**:`scripts/probe_token_plan_strict.py`
  直接 `chat.completions.create`,是「出口唯一化」的刻意例外——探针的存在意义即观测
  LLMClient 之下的裸 wire 端点行为(strict 支持/思考透传/nullable P1–P5),属计费测量仪
  而非产品调用点;`test_llm_call_whitelist.py` 扫描面=#37 设计的 `app/` 目录,scripts/ 不在
  其内(探针 import 生产 `RequirementDraft` 与 `LLMClient._strict_json_schema`,与生产 wire
  全等,副本漂移风险随 code-review 消除)。若后续要把 scripts/ 纳入收缩扫描面,另票处理。
- **两页冒烟记录(code-review Spec 轴要求留痕)**:playwright MCP 浏览器两次启动超时
  (环境级,非页面问题),:8000 上为用户 PyCharm 旧代码实例不可用,冒烟改以等效手段:
  ① `vite build` 全量编译两页 SFC 绿(仅既有 chunk-size warning);② `fillFormFromParsedData`
  以 SFC 源码真身 node 执行验证三形(字符串切分/数组直过/null 保留)全对、零 console.error;
  ③ 起当前树 :8010 真连 REST 活体解析:`200`,诱导样本零编造,
  `degraded:false + missing_fields:[location,salary,experience,education]` 字面落地 #38
  失败语义。HRAgent 页本票零改动,build 级验证。

## 七、票 #39 记录(JD 解析统一 02——skills 对象形语义扩展 + 后端推导门槛/权重)

- **预期差异清单(改写票三件套之一)**:`JD_PARSE_REQUIREMENTS_USER` 常量恰改
  **3 行**——①skills 规则行:名字数组 → `{name, required}` 对象数组,required 仅原文明示
  硬性要求为 true,并加「不得输出权重、分值或排序」;②格式骨架行:`"skills": [{"name": "…",
  "required": false}]`;③示例1:`[{"name":"Java","required":true},{"name":"Go","required":true}]`。
  difflib 实证 old(git ab684e8)vs new 仅此 3 对行,槽位(`{{resume_text}}` 等)与末行未动;`prompt_render_diff.py` 的捕获源走 registry@production(本环境 ENABLED),本地常量改动不进渲染面——旧渲染基线在 sync 前保持逐字节,常量级 diff 才是本票差异真凭(晋升后 registry 与 Git 同 hash 由 T10 内容审计门闭环);
  `REPAIR_INSTRUCTION` 同步 skills 段(字面大括号按 `.format` 规则双写)。min_degree/min_years/
  weights **不进 prompt**——后端从归一化串推导(学历序枚举取首个命中、年限区间取下界、
  「不限」→null),模型不碰,评测/兼容层也不向模型要。
- **registry 与 A/B 通道**:sync 前 `--check` 报漂移 1 项即本改动;`sync_prompts.py --names
  jd.parse_requirements` 出 **v2**(sha `1b61430dd2df`);sync 不自动晋升,A/B 定案通过后才
  `--promote` 把 @production 移到 v2(治理闭环由 T10 活体审计门钉「无待晋升滞留」)。A/B = `PROMPT=jd.parse_requirements@1` vs `@2` 各跑 19 例活体
  (repeats=1),格式线 `format.list_fields` 已按新契约改判(skills 对象形;旧名字数组在
  v2 下计违规、在 v1 下属预期形态——两票各自的格式分只对自己的指令集负责,对比看
  `case_pass`/judge 分与新增字段准确率)。
- **A/B 结果(活体定案轮,2026-12-15,repeats=1,judge on)**:v1 = 19/19,rule 1.0, judge 0.9947,fmtviol 0,avg_raw_len 216.3(`jd_parse_ab39r3_v1_20261215_030558.json`); v2 = 19/19,rule 1.0, judge **1.0**, fmtviol 0, avg_raw_len 216.7 (`jd_parse_ab39r3_v2_20261215_030829.json`)。判定:**不比旧版差,判官分反超**; fmtviol 两轮皆 0 系 strict schema 已强制对象形(通道兜住指令,双保险成立)。 前两轮暴露的两例判负均为评测资产陈旧(rubric 仍按旧 10 键契约把后端注入 weights 判虚构、一条措辞歧义),已随票修注『后端注入/推导不判虚构』后定案轮全绿—— 属改写票三件套之预期差异面,非模型回退。
- **取舍记录(改写票三件套之二,job_requirements 质询全档在 ADR-0007)**:
  ①调查项裁定——remote `scoring_criteria` 槽位**真存真吐**(活体 POST→GET 逐字→DELETE
  清探针),ADR-0007 理由②消除、裁定不变(见该 ADR 订正节);②兼容层一版定形:wire 仍保
  `skills` 名字数组(旧消费方 + remote `JobDescriptionCreate.skills` 零改动),`skills_detail`
  对象形并存;`RequirementDraft` 的 before-validator 把旧形字符串**一律升软**——不可考数据
  永不冒充硬条件;③schema 面:skills 项 `additionalProperties=False` + prompt「不得输出权重」
  + 评测闸 `_skill_item_ok`(恰 name/required 两键)三道锁,权重唯一来源是后端默认表
  `DEFAULT_SCORING_WEIGHTS`(40/25/20/15)+ HR 确认表单可改;④strict 通道零动 client.py:
  覆写面=`RequirementDraft.model_json_schema()`($defs 内联防 token-plan strict 对 $ref
  支持存疑)+ before-validator 归一,model_validate 天然走新形。
- **验证(改写票三件套之三,A/B 不比旧版差)**:静态 19 例基线全在 `jd_parse_cases.json`
  (expected ⊆ 旧 10 键契约,skills 判据用规范化后名字数组,**用例集零改动**);
  单测面:test_requirement_semantics(推导边界:空/「不限」/「3年以上」/区间/序外)、
  test_job_requirement_service(append-only 约束/重放去重/deprecated 回退,aiosqlite 内存库)、
  test_jd_nodes_requirement_persistence(draft/confirmed 写点+meta 副本+记账失败不中断)、
  test_rest_parse_requirements(REST 扩展键透出+draft 资产化不 500)。活体 A/B 见上条
  「A/B 结果(活体定案轮)」,无占位遗留。
- **REST「同步」定形**:票载④的 REST 侧同步按 **draft 资产化同步**落地——`/parse-requirements`
  有会话即记 draft 版本(记账失败不 500);`confirmed` 仅由链侧 jd_confirm 确认环节产出
  (REST 端点无确认环节,不冒充 confirmed)。写纪律收敛在共享安全写口
  `job_requirement_service.append_version_safe`(链侧 `_persist_job_requirement` 与 REST 侧
  `_persist_parse_draft` 双委托,first-pass code-review Duplicated Code 项的落实)。
- **rubric 修注逐条(评测资产随票更新,非模型面)**:①`jp_sparse_all_null` 与
  ②`jp_golden_jd_002`——判官按旧 10 键契约把后端注入的 weights/min_degree/min_years/
  skills_detail 判「虚构」,修注「此为后端注入或推导,非模型产出,不得据此判虚构」;
  ③`jp_none_word_clean`——「不得填入 null 文本」歧义致误判(模型输出本正确、rule 全过),
  改述为「应为 null,只要不是否定句原文或字符串 null 文本即合格」。
- **第一遍 code-review 修复清单**:same_status 三分支化简为 value 单值比较;re.split 三处
  (技能串/benefits/legacy 升软)收敛 `_split_names` 唯一实现;derive_min_years 上下界同现
  定形为 None(不判序抢救,宁无门槛不误杀)并补边界钉测;前端删 `weightEditorItems` 纯转发
  computed(`<script setup>` 顶层常量模板直引);「快照」措辞改「副本/同版本写入」
  (ADR-0007 里「快照形态」是被否替代方案,避免撞名;review-2 又扫出测试 docstring 漏改
  一处,连同 model 三处共四处已净,`test_requirement_parser.py`「行为快照」系通用义保留);
  review-1 委托化一度使 hr_workflows
  七条 dify 行号 −2(152 系),修 t9 暴露的 `current_user=None` 记账炸穿时补回早退,行号
  复原 154 系——白名单终钉与票内首钉同值,t9 双红已消(该红是 Review-1 修复引入的真实
  回归:委托版在 helper 入参处取 `current_user.id`,无会话请求也会被 None 炸穿;修复为
  先早退 conversation_id + `getattr(current_user, "id", None)`)。跨语言重复说明:前端 `normalizeSkillItems` 与后端 `_skill_items`
  形状同构属 TS/Vue 与 Py 必要重复,不收敛;`_inline_schema_refs` 返回值带版本号系 #40
  留痕用途,保留。
- **第二遍 code-review 复核(2026-12-15,双轴)**:Standards——轮 1 处置逐项确认等价
  (`_to_enum` 对不可散列脏值走 ValueError 亦经活体核验),新增三点已落:测试 docstring
  「快照」漏改一处已修;`derive_min_years` 区间先于上界的优先级补 docstring 定注并钉角测
  (「3-5年以内」→3);`append_version_safe`/`_to_enum` 类型自 `Any` 收窄为
  `Union[str, 枚举]`/`TypeVar(bound=Enum)`。Spec——票面五项交付逐轴确认未走样;「REST 同步
  定形 draft-only」判忠实非收窄;补 `current_user=None` 与 `db=None` 两条 REST 钉测
  (Spec(a②));deprecated 回退与下游版本号留 #40 接线与本票非目标自洽(票面只到
  library+单测);范围蔓延项 `ipykernel`/`decision_model.ipynb` 系会话前既有工作区改动,
  不入本票、交还用户处置。终验:全量 670 passed / 70 skipped / 0 failed,前端 build 绿。

## 八、票 #40 记录(JD 解析统一 03——下游接线:闸门/软分/wf4 消费 confirmed)

- **新立宿主 `resume.evaluate_model_structured`**(`app/prompts/resume.py`
  `RESUME_EVALUATE_MODEL_STRUCTURED_USER` + builder
  `build_evaluate_model_structured_query`):wf3 的 query 骨架——四评分维度
  (name/max/desc)整段 JSON 走 `{{scoring_dimensions}}` 数据块槽(ADR 0003,
  维度内容永不进 catalog);骨架静态部分的提取字段清单与输出 JSON 契约逐字
  沿用 `resume.evaluate_model` 形状,保证 `_parse_ai_response`/`_normalize_total_score`
  零回退(两条 query 同输出契约)。计数核对随之 35→36(resume 组 2→3),
  T10 名册/账目同票更新,registry sync+晋升完成(见上节)。
- **维度推导不在 prompt 面**:`build_scoring_dimensions`/`render_scoring_dimensions_query`/
  `render_interview_requirement_payload` 等数据装配逻辑住
  `app/services/resume_prescreen.py`(纯 Python,零 LLM/Dify 出口,匹配链调查结论与
  闸门纪律记于该模块 docstring 与 ADR-0007「#40 接线纪要」)。wf4 的「jd」输入是
  **confirmed JSON 载荷**(宿主 `interview.plan_query` 不动,改的是喂进
  `additional_inputs["jd"]` 的数据块——下游不再重读 JD 文案;无 confirmed 回退原文)。
- **wf3/wf4 宿主未被本票改写的说明**:`resume.evaluate_model` 保持默认兜底链
  (无 confirmed → 远程 content → 该宿主,T8/AC2 覆盖逻辑一字未动);
  `interview.plan_query` 零改动。LLM 出口白名单只同步了行号漂移
  (`hr_workflows.py` 154 系→155 系、`resume_evaluation_service.py` 537→740,
  因接线插行与 code review 修复补注),无新增 dify_call 出口——与 ADR-0006
  收缩纪律一致。
