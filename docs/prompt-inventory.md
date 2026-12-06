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
| `global.context_wrap` | `app/services/llm_service.py` `generate_response`/`stream_response` 内 "相关上下文: {context}\n\n用户问题: {message}" | LLMService 两处 | 近重复(两处同句,Phase 1 合并为一) |
| `global.suggestions` | `app/services/llm_service.py` `generate_suggestions` | chat_service.py:266 ← endpoints/chat.py | 活跃 |
| `router.react_decision` | `app/agent/routing_agent.py:62`(system)+ `:137`(human 消息框架) | run_router_agent(观察型 ReAct) | 活跃(system+human 一个往返形状) |
| `router.intent_classify` | `app/services/intent_service.py:73` | classify_intent_with_llm ← endpoints/intent_router.py | 活跃 |
| `chat.answer_with_memory` | `app/agent/chains/core.py` `_build_memory_augmented_prompt` | nodes/legacy.py:108(chat 兜底) | 活跃 |

### jd / criteria / editing / resources

| 名字 | 事实源位置 | 调用点 | 状态/备注 |
| --- | --- | --- | --- |
| `jd.generate_query` | `app/prompts/dify_queries.py` `JD_GENERATE_QUERY_USER` + loader 化 `build_jd_query`(迁移前:dify_queries 内联组装) | resources.py wf1(同步/流式)、endpoints/hr_workflows.py generate-jd | P0 → T7 已迁 registry(builder 接缝,**AC2:端点与链两处调用共用同名户头,无第二户头——端点零改动即被治理**);需求标签行整段走 `{{label_lines}}` 块值 |
| `jd.parse_requirements` | `app/prompts/resources.py` `JD_PARSE_REQUIREMENTS_USER`(迁移前:`app/agent/chains/resources.py` `_parse_requirements` 内联) | nodes/jd.py、core.py jd 链 | 近重复(vs `endpoint.requirements_parse`)→ T7 已迁 registry(链侧骨架;端点副本归 Phase 3 归一);记忆段走 `{{memory_section}}` 块值 |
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
| `exam.intent_parse` | `app/api/v1/endpoints/hr_workflows.py` 试卷意图解析 prompt(wf5 task=parse_exam_intent) | endpoints/hr_workflows.py | 活跃 |
| `exam.generate_query` | `app/prompts/exam.py` `EXAM_GENERATE_QUERY_USER`(迁移前:`app/services/exam_service.py` `generate_exam` 内联组装,常规模板;`chains/core.py` `_build_exam_special_requirements` 注入保留) | wf5(exam_service、endpoints) | T8 已迁 registry(`_build_exam_generate_query` 接缝);标题/题量/分值等配置行留在调用点序列化,走 `{{requirements}}` 槽。core 特需句(8:2 配比)与面试方案分支句式近重复,**归一 deferred 到 Phase 3**——迁移只收编不改写,保与迁移前逐字节一致 |
| `exam.generate_query_with_plan` | `app/prompts/exam.py` `EXAM_GENERATE_QUERY_WITH_PLAN_USER`(迁移前:exam_service `generate_exam` 面试方案分支内联) | wf5 方案分支 | T8 已迁 registry;两分支=两宿主(ADR 0003 不做模板分支),8:2 配比句与题数行(`本次共 N 题…`)分走骨架与 `{{count_lines}}` 数据块槽 |
| `exam.repair_query` | `app/prompts/exam.py` `EXAM_REPAIR_QUERY_USER`(迁移前:`app/agent/chains/core.py` `_generate_missing_exam_questions` 内联) | 补题 → exam_service.generate_exam | T8 已迁 registry(`_build_exam_repair_requirements` 接缝);渲染成品再作为 `{{requirements}}` 数据块进出题宿主,补题指令本身只此一处 |
| `exam.grade_answer` | `app/prompts/exam.py` `EXAM_GRADE_ANSWER_USER`(迁移前:exam_service `submit_exam` 逐题内联) | wf6 逐题阅卷 | T8 已迁 registry(`_build_exam_grade_query` 接缝);可选"选项："行整段走 `{{options_section}}` 块值;选择题直接判分路径不触本宿主 |
| `email.skill_draft` | `app/prompts/skill_email.py` `EMAIL_SKILL_DRAFT_USER` + loader 化 `build_skill_email_draft_prompt` | core.py 流式、`skills/hr-agent-email/scripts/email_workflow.py` | P0 → T8 已迁 registry(两调用点签名不变、零改动);SKILL.md 全文经 `{{skill_markdown}}` 数据块槽注入,不进 registry(ADR 0003,T8 测试含结构性断言) |
| `resume.jd_auto_match` | `app/prompts/resume.py` `RESUME_JD_AUTO_MATCH_USER`(迁移前:`resume_evaluation_service.py` `_match_best_jd` 内联) | 邮件收件自动匹配 | T8 已迁 registry(`_match_best_jd` 接缝);主题/简历/JD JSON 走槽,8000/12000 截断与尾部 `"\n\n "` 遗留拼接留在调用点 |
| `resume.evaluate_model` | `app/prompts/resume.py` `RESUME_EVALUATE_MODEL_USER`(迁移前:`resume_evaluation_service.py` `_get_default_evaluation_model` 返回内联文本) | wf3 query 载荷(`_call_dify_evaluation`) | T8 已迁 registry(零槽静态宿主);**远程 scoring-criteria 存在时 `_get_evaluation_model` 整体覆盖默认文案,该路径不经过 loader**(AC2 原样保留,registry 只管默认文案) |
| `rag.query_enhance` | `app/prompts/catalog.py`(迁移前:`rag_service.py` `_enhance_query_for_kb` 内 ChatPromptTemplate) | KB_QUERY_ENHANCE_ENABLED 门控 | T4 已迁 registry;改前为全项目唯一 LangChain 模板载体,载体自此退役 |
| `rag.answer` | `app/prompts/catalog.py`(迁移前:`rag_service.py` `_create_rag_chain_with_docs`) | RAG 有上下文回答 | T4 已迁 registry(`_kb_answer_messages` 接缝) |
| `rag.kb_routing` | `app/prompts/catalog.py`(迁移前:`rag_service.py` `_should_use_knowledge_base` f-string 内联) | 知识库路由分类 | T4 已迁 registry(`_kb_routing_prompt` 接缝) |
| `rag.general_answer` | `app/prompts/catalog.py`(迁移前:`rag_service.py` `_create_general_chat_chain`) | 无知识库直答 | T4 已迁 registry(`_general_chat_messages` 接缝) |
| `kb.document_select` | `app/services/kb_selection_service.py` `select_best_document`(英文 system) | 文档选择(试卷/意图链共用) | 活跃 |
| `docs.semantic_split` | `app/services/enhanced_document_service.py` `get_semantic_split_points` | 文档语义分割点 | 活跃 |

### endpoint 遗留(Phase 3 与各链归一)

| 名字 | 位置 | 归一方向 |
| --- | --- | --- |
| `endpoint.requirements_parse` | `app/api/v1/endpoints/hr_workflows.py:67` | 与 `jd.parse_requirements` 二选一 |
| `endpoint.plan_query` | `app/api/v1/endpoints/hr_workflows.py:414` | 与 `interview.plan_query` 二选一 |

## 三、计数核对

- 本清单具名资产 **37 个**(含 1 个 fragment、1 个测试侧 judge、2 个 endpoint 遗留、
  3 组近重复)。已进 registry 的户头:至 T7 为 **29 个**(catalog `PROMPTS` 全量,
  含 fragments 与测试侧 judge;endpoint 遗留与 kb/docs 等未收编宿主不在其列)。T8 把 exam 出题拆成常规模板与面试方案模板两行(两分支=两宿主,
  原为 1 行)故 +1。Phase 3 消解近重复(`jd.parse_requirements`↔端点、
  `interview.plan_query`↔端点、`global.context_wrap` 双写、exam 特需句↔方案分支
  8:2 句式)后约 **31 个**。
- 与 spec 里"约 25 个"的估算差 +5 左右:估算基于早期人工盘点,本次全量扫描把端点遗留、
  自动匹配、文档分割等小调用点显性化了。**建议后续票以本清单为准**;"~25" 视为同数量级估算。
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
