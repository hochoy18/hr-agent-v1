# Langfuse 运维手册(部署 · 健康检查 · Prompt 工作流)

> 适用范围:可观测(GenAI trace)+ Prompt Registry + 评估镜像(datasets)。
> 决策依据:`docs/adr/0001-0004`;迁移计划 `docs/plan-langfuse-migration.md`;
> 术语以 `CONTEXT.md` 为准(事实源/同步/晋升/回滚/漂移/兜底常量)。
> 载体历史:本手册由 `runbook-mlflow.md` 经 git mv 换载体重写(Issue #21 净退场),
> MLflow 时代的部署/演练细节见 git 历史与本仓 ADR-0004 的对照注记。

## 一、部署形态

观测平台是 **Langfuse Cloud(US region,`https://us.cloud.langfuse.com`)**,
单 project,无自建 server——没有容器要起停,没有数据库要迁。接入面三件套:

| 项 | 值 | 位置 |
|---|---|---|
| 平台 | Langfuse Cloud US(us.cloud.langfuse.com) | `backend/.env` 的 `LANGFUSE_BASE_URL` |
| 凭证 | `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY`(project API key) | `backend/.env`,不入库 |
| SDK | `langfuse>=5.3,<6`(5.3.0 已活体核验) | `backend/pyproject.toml` |

关键设计(ADR-0004 拍板,机器面已随 Issue #18/#19/#20 落地):

- **单 project + environment 属性隔离**:业务 trace 落
  `LANGFUSE_ENVIRONMENT`(默认 `development`);评估侧 trace/score 全部落
  `environment=evaluation`,互不混污。平台失联降级 no-op,绝不阻断业务。
- **脱敏与 Cloud 同批交付**(Q13=C):facade 挂 `mask_otel_spans`
  (手机/身份证/邮箱打码)——钩子若抛错会**静默丢弃整个导出批次**,门面带
  fail-open 哨兵;**真实简历数据接入以脱敏上线为前置门禁**。project
  retention 设 **90 天**(平台侧配置)。
- **分面切流,不双写**:trace 面(#18)→ registry 面(#19)→ 评估镜像面(#20)
  逐面切换;MLflow 依赖/配置/双写已随 #21 净退场。
- **旧 MLflow 容器退场姿态**:#21 合并起仓库外 compose 目录
  (`~/Desktop/AI/202607_智泊/直播/HR-Agent/mlflow/`)的 server 转**只读**,
  留两周历史对照窗口(AC7,不阻塞本票关账);窗口期满 `docker compose down`
  并归档 PG/MinIO 卷数据。

## 二、启动与停止

没有需要起停的观测服务。应用侧的"开关"是 `.env` 里两组互相独立的配置
(pydantic-settings 读入,改后重启 backend 生效):

```bash
# Trace 面(观测门面):false = 门面全 no-op,业务零影响
LANGFUSE_ENABLED=true
LANGFUSE_BASE_URL=https://us.cloud.langfuse.com
LANGFUSE_PUBLIC_KEY=pk-lf-…
LANGFUSE_SECRET_KEY=sk-lf-…
LANGFUSE_ENVIRONMENT=development

# Registry 面(运行时解析,ADR 0002/0004;与 trace 开关互不支配)
LANGFUSE_PROMPTS_ENABLED=false        # 总开关;false=全走兜底常量
LANGFUSE_PROMPTS_GROUPS=              # 分组白名单(启用最小单位),全量串见 §四
LANGFUSE_PROMPTS_LABEL=production     # 解析的 prompt label(人工晋升目标)
LANGFUSE_PROMPTS_CACHE_TTL_SECONDS=60 # 进程内 TTL 缓存;0=每请求直连
```

`.env.example` 是模板——`LANGFUSE_*` trace 凭证三键默认注释(不填 = 门面
no-op 纯离线);`MLFLOW_*` 三键与指向 MLflow 网关的样板块已随 #21 从模板
移除——`GATEWAY_*` 三键在场但语义换轨:现指通用 OpenAI 兼容网关(示例值
默认注释掉;留空 = `LLM_*` 直连,见 `app/core/config.py.chat_endpoint`)。

## 三、健康检查

平台侧健康看 Langfuse UI(Settings → API Keys 可验证连接);应用侧自检
(需 `.env` 有密钥、`LANGFUSE_ENABLED=true`;均为活体脚本,不并入离线 pytest):

```bash
cd backend
.venv/bin/python scripts/test_langfuse_p0.py             # trace 基线:接线/手工 span/会话绑定/脱敏,读回走平台 REST
.venv/bin/python scripts/test_langfuse_p1.py             # Dify 工作流 + RAG 全链 trace 形状
.venv/bin/python scripts/test_langfuse_p2_prompts.py     # registry 活体验收(六项见 §六)
.venv/bin/python scripts/test_langfuse_live_chains.py    # chat/jd 链 live trace(rag 由 p1 覆盖)
.venv/bin/python scripts/test_langfuse_p6_eval_mirror.py # 评估 datasets 镜像活体门
.venv/bin/python scripts/sync_prompts.py --check         # 漂移体检:失联/有漂移退出 1
```

UI:`https://us.cloud.langfuse.com` → 项目 → Tracing / Prompt Definitions /
Datasets / Scores。逐条 best-practices 自审:`.venv/bin/python scripts/langfuse_trace_audit.py <session_id>`。

## 四、Prompt Registry 工作流(ADR 0001-0003)

**方向永远是 Git → registry 单向同步;registry 里手改内容 = 漂移,禁止。**
事实源:`backend/app/prompts/`(catalog.py 登记名字与兜底常量,fragments.py 等存文案)。

```bash
cd backend
.venv/bin/python scripts/sync_prompts.py --dry-run   # 先看计划
.venv/bin/python scripts/sync_prompts.py             # 幂等同步全量 catalog
.venv/bin/python scripts/sync_prompts.py --names global.system
.venv/bin/python scripts/sync_prompts.py --check     # 只体检漂移不写;有异常/失联退出 1
```

- **一致性门(T6)**:`--check` 与 `tests/test_prompt_consistency.py` 是**同一实现**
  (`app.prompts.sync.check_drift`,唯一一份 hash 与比较逻辑;`plan_sync` 也只是它的
  sync 侧视图)。事实源改动没 sync 时跑测试即红、sync 后转绿;CI/本地全量 pytest 因此
  自带防漂门禁。平台不可达时一致性测试 skip(体检命令则显性报错)。

- **幂等**:内容 hash(content_sha)与 registry 最新版一致 → skip,不产生新版本;
  重复跑安全。有漂移(改了文案再 sync)→ `create_prompt` 注册新版本
  (**平台版本号自增、不可指定**——MLflow 时代"版本号对账"口径自此作废,
  旧 MLflow 版本号与 Langfuse 版本号无映射,盘点记录见 `app/prompts/sync.py` 头注)。
- **归属**:每个新版本自动带 `synced-from-git` label(逐版本)与
  `commit_message = "sync from git <sha>: <subject>"`(逐版本溯源);
  tags 带 git 归属(prompt 级账本,跨版本累积,字符串形态)。归属以**注册时刻**
  为准:注册时事实源未提交则标 "uncommitted",之后 sync 因内容未变 skip,不回头
  刷新。Langfuse **无删除 prompt 版本/标签的脚本 API**——写错的版本无法清场,
  纪律从"事后删演练版本"前移为"**不制造临时版本**"(活体验收脚本按此设计,
  见 §六 p2 条)。
- **环境隔离纪律**:业务 trace 落 `LANGFUSE_ENVIRONMENT`;评估镜像固定落
  `evaluation`(dataset run 名 `{dataset}-{label}-{UTC}`,三套件数据集
  `jd-generate-query` / `jd-parse` / `dify-deepeval`)。手写一次性脚本直连平台时,
  凭证从 `.env`/环境读,别把 trace 打进错误 environment 污染账目。
- **sync 失联必炸**:sync/promote 是发布动作,平台不可达时报错退出 1,不会静默
  (与运行时的"回退不阻断"纪律相反,勿混淆)。

**晋升 @production**(评估通过后,人工执行):

```bash
cd backend && .venv/bin/python scripts/sync_prompts.py --promote --names global.system
```

机器面 = `app.prompts.sync.run_promote` → SDK `update_prompt(name, version,
new_labels=[…])`:Langfuse label 跨版本唯一,把 label 挂到目标版本即从旧版本
**自动摘走**,并自动失效 SDK 本地缓存。`new_labels` 是**全量替换**,实现先读目标
版本现有 labels 再并集(绝不顺手删掉 `synced-from-git`),并滤掉服务端按
`label=latest` 读回时回显的伪 label `latest`(写入保留字会 400)。label 已在目标版
→ no-op 不发请求。权限注记:`production` 属 protected label,API 写标需 key scope
授权——首次晋升得 403 是权限问题不是代码问题(2026-12-11 live 首轮实测已过)。

**回滚**:把 @production 移回旧版本号即可,无需发版:

```bash
.venv/bin/python scripts/sync_prompts.py --promote --names global.system --version 1
```

**运行时解析**(ADR 0002,`app/prompts/loader.py`):
registry → 进程内 TTL 缓存(默认 60s)→ 兜底常量。
registry 失联/label 未晋升/内容形状不符 → WARNING + 兜底常量,**请求绝不中断**。
所有"看当前真相"的直读(门面 loader、sync 体检、审计脚本)统一走
`platform.get_prompt_raw` 的 `cache_ttl_seconds=0`——SDK 内建 60s SWR 缓存必须
旁路,否则读到旧值(应用侧自建 TTL 缓存是唯一权威)。

> **注意:"失联回退"≠"慢平台"**。平台失联(鉴权失败/网络拒连)会快速回退;
> 但平台**活着而响应慢**时,TTL 到期后的第一个请求会被 fetch 拖慢。保证不了
> 平台健康时,要么关 `LANGFUSE_PROMPTS_ENABLED`,要么把 TTL 调大;对话主链
> (router/chat)开灰后,慢平台窗口内受影响的不止单个户头。

```bash
# backend/.env 灰度开关(§二)——全量白名单串与验收门逐字符互钉:
LANGFUSE_PROMPTS_GROUPS=global,fragments,router,chat,rag,interview,judge,exam,resume,email,jd,criteria,editing,resources,kb,docs
# 分组是启用最小单位;清空白名单=整体回滚(T9 起全十六分组在场=全量迁移完成)
```

- 晋升后 ≤TTL 秒生效(label 移动本身还会即时失效 SDK 缓存);**chat agent 子图
  (langgraph)在构建时刻烘焙 prompt,该路径晋升/回滚需重启 backend 进程**才生效
  (LLMService 主路径无此限制)。
- 紧急回滚三板斧:label 移回旧版(≤TTL)→ 清空白名单分组(新请求立即走兜底
  常量)→ 重启进程(罩住烘焙路径)。

### Prompt 钉注入与 deepeval A/B(T6)

评估侧对同一 prompt 的两个版本做可比对 A/B,用 **`PROMPT` 环境变量钉注入**
(运行时解析路径内、进程级的临时指向,不动 @production、不影响其他进程):

```bash
cd backend
PROMPT=judge.dify_eval@12 .venv/bin/python -m pytest tests/dify_deepeval -k jd_001  # 钉版本号
PROMPT=judge.dify_eval@production …                                                  # 钉别名亦可,解析后记录实际版本号
PROMPT=global.system@3,chat.answer_with_memory@1 …                                   # 多名字逗号分隔
```

- **ref 语法**:版本号写**裸数字**(`@12`);`@v12` 会被当别名解析而失联回退。
  注入压过白名单与默认 label,也压过代码里显式传的 `alias="production"`
  (p2 脚本第 5 项钉死)。每个名字只允许一条——`judge.dify_eval@1,judge.dify_eval@2`
  显性报错而非静默 last-wins(A/B 的证据要求每名字版本唯一)。
- **版本证据三层一致**(#19 换轨后):observation 原生链接行
  (`prompt_name`/`prompt_version` == 解析结果)、span metadata 的 prompt 三件套
  (双轨兜底,接力轨在 generation 创建处消费 `prompt=` 成链)、报告
  `_meta.prompt.resolved_versions`(记录别名注入解析出的**实际数值版本**),
  外加 trace 标签 `eval_prompt_pin`。无注入也想开评估镜像时置
  `EVAL_LANGFUSE_TRACE=1`(#21 起旧 MLflow 时代名字已不兼容读)。
- **评估 trace 隔离**:两轮 A/B 的 trace/score 全部落 `environment=evaluation`
  并镜像成 dataset run(取代旧"评估专用实验"方案);本地 JSON 报告是门禁真源,
  平台镜像尽力而为。
- **失败语义分侧**:业务运行时对"钉的版本不可达"回退兜底常量 + WARNING
  (请求不破,`ResolvedPrompt.pinned=True` 留痕);评估 harness 反之——
  pytest_configure 预检(格式错/名字未登记/版本不可达一律 `pytest.UsageError`
  退出 4)。**评估绝不拿兜底冒充某版本的成绩**。预检硬红在前、镜像 init 软失败
  在后(#20 换轨纪律:顺序翻转是为 MLflow 实验关联服务的旧约束,Langfuse 预检
  独立)。

### 对话主链灰度状态(T3)

T3 把 `router.react_decision`、`chat.answer_with_memory`、`fragments.memory_header`
三个户头接入白名单,可开 `LANGFUSE_PROMPTS_GROUPS=global,fragments,router,chat` 让
**路由→闲聊→记忆**整条链走 registry。三条链的晋升时效不同,回滚要心里有数:

- **router(T3 起改为每请求解析)**:system 不再烘焙进编译图,而是作为输入消息首条
  注入,`_get_router_agent()` 退化为与 intents 无关的进程内单例。@production 移动
  **≤TTL 秒生效,无需重编译或重启**(默认 60s=最迟 60s;新进程/清缓存立即)。
- **chat 兜底宿主**(`_build_memory_augmented_prompt`):同样每请求经 loader 解析,
  ≤TTL 秒生效(与 router 同一条 label 解析路径)。
- **chat agent 子图**(`nodes/chat_agent.py` 的 `global.system`):仍是构建时刻烘焙,
  该路径晋升/回滚需重启进程——这是已知差异,非 T3 引入。

### 知识库问答链灰度状态(T4)

T4 把 `rag.kb_routing`、`rag.query_enhance`、`rag.answer`、`rag.general_answer`
四个户头接入白名单(`LANGFUSE_PROMPTS_GROUPS` 追加 `rag`),LangChain
`ChatPromptTemplate` 载体自此退役——rag 链模板与 router/chat 一样**每请求经
loader 解析,无烘焙路径**,晋升/回滚 ≤TTL 秒生效,重启进程不是必需动作。

- **查询改写开关**:`KB_QUERY_ENHANCE_ENABLED=false` 时在解析之前就短路(连
  loader 与模型都不触碰,白名单开着也一样),回滚 rag 分组不必关这个开关,反之亦然。
- **两级回滚语义**(离线机制钉在 `tests/test_prompt_t4_rag_chain.py`;真实环境
  演练原由 MLflow 时代 p4 链脚本承担,已随 #21 删除、历史见 git,等价活体面 =
  `scripts/test_langfuse_p2_prompts.py` 的 registry 三态/pin A/B):
  1. 白名单移出 `rag`(最轻):rag 四名字零网络回兜底,其他已启用分组不受影响;
  2. @production label 移动(单名字级):指回旧版 ≤TTL 生效,窗口内 router/chat
     照走 registry、字节=事实源。
- **检索数据永不进 registry**:`{{context}}`/`{{question}}` 是数据块槽位,UI 里
  看到的模板就是占位符形状;删槽改形状会被守卫拦(WARNING+兜底重渲染)。

### 面试链与评估裁判灰度状态(T5)

T5 把 `interview.speaker_role`、`interview.qa_judge`、`interview.analysis` 三宿主
与 `judge.dify_eval` 接入白名单(`LANGFUSE_PROMPTS_GROUPS` 追加 `interview,judge`),
事实源 `app/prompts/interview.py`(+ catalog 的 judge 单 system),自研载体模块
`app/services/interview_prompts.py` 自此退役。面试链同样**每请求经 loader 解析,
无烘焙路径**,晋升/回滚 ≤TTL 秒生效。

- **规则档位=数据块素材,不单独立户**(AC2):`app/rules/interview_rules_v1.json`
  经 `app/rules/render.py` 渲染的档位文本走 `{{rule_header}}/{{field_definitions}}/
  {{scoring_rules}}` 槽,每次渲染取**当前**规则文件——宿主 prompt 版本演进与
  `rule_version` 互不冻结(registry 里也不存在任何"档位"户头)。
  `interview_rules_v1.json` 的 `applies_to` 即按 registry 户头名列举。
- **自研版本号退役**(AC4):`INTERVIEW_ANALYSIS_PROMPT_VERSION = "v3.5-rule-scored"`
  已删;评价结果 `prompt_version` 改记 `interview.analysis@vN`(registry/cache 命中)
  或 `@fallback`(白名单直通、失联、或形状守卫回退)——打标前先按 `render_messages_safe`
  同判据核对形状,**实发字节来自哪版就记哪版**,守卫回退时不为 registry 版本背书。
- **judge 分组=测试侧白名单**:`dify_eval_judge._messages` 按名字取裁判 system;
  `judge` 不在白名单(或平台失联)时直通兜底常量、零网络,离线评估套件不受影响。
- **分组已整组在场**:T7 迁 `interview.plan_query`/`interview.candidate_resolve` 时
  无须再动白名单——一旦登记并 sync+晋升,即随已启用的 `interview` 分组自动走
  registry(分组是启用最小单位,没有逐名字爬坡;想让新户头先观察,就先别 sync 它)。
- **两级回滚语义**:机制层钉在 `tests/test_prompt_t5_interview_chain.py`
  (label 移动只作用单户头、同版档位口径仍随规则文件;白名单移出
  `interview,judge` 四名字零网络回兜底、`prompt_version` 记 `@fallback`)。

### 编辑/资源链灰度状态(T7)

T7 把 `editing.jd_request_parse`、`editing.criteria_request_parse`、`editing.jd_rewrite`、
`editing.criteria_rewrite`、`resources.delete_request_parse`、`jd.parse_requirements`、
`jd.generate_query`、`criteria.generate_query`、`interview.plan_query`、
`interview.candidate_resolve` 十宿主接入白名单(`LANGFUSE_PROMPTS_GROUPS` 追加
`jd,criteria,editing,resources`;interview 组 T5 起本就在名单,迁入的两宿主随
sync+晋升自动生效),事实源 `app/prompts/editing.py`、`app/prompts/resources.py`、
`app/prompts/dify_queries.py`(改造原 builder)、`app/prompts/interview.py`。
与先前各票一致**每请求经 loader 解析,无烘焙路径**,晋升/回滚 ≤TTL 秒生效。

- **端点零改动即被治理(AC2)**:dify_queries 两个生成 query builder 自 T1 起就是
  agent 链与 REST 端点共用的单一入口,T7 在 builder 处接 loader——
  `endpoints/hr_workflows.py` 的 generate-jd / generate-scoring-criteria 一行未改。
  `tests/test_prompt_t7_editing_resources_chain.py`(TestNoSecondAccount)钉:引导锚
  全库各只挂一个户头、端点与链同窗取数只出现 `jd.generate_query` 一个名字。
  (注意:jd 骨架文案自 PR #15 起为 Markdown 结构版,户头唯一性锚 =
  `【招聘需求】` 块头,旧单句引导退役为 dify_queries.py 对照注释。)
- **近重复收编不消解**:链侧骨架 `jd.parse_requirements`/`interview.plan_query` 已进
  registry;端点副本(`endpoint.requirements_parse`/`endpoint.plan_query` 遗留措辞)
  与平台侧 prompt 维持边界,归一属 T9/Phase 3——本票只治理代码侧发给 Dify 的文本。
- **字节判据**:白名单关闭态 `prompt_render_diff.py` T7 十二键与迁移前逐字节一致
  (基线捕获自未重构的 HEAD worktree;`jd.generate_query` 骨架 PR #15 后属记录在案
  的产品演进,见 `docs/prompt-inventory.md`)。
- **两级回滚语义**:机制层钉在 t7 测试(分组独立回滚:白名单移出
  `jd,criteria,editing,resources` 八宿主零网络回兜底,**同批迁入的 interview 两宿主
  不牵连**;label 移动只作用单户头)。

### 试卷/简历/邮件链灰度状态(T8)

T8 把 `exam.generate_query`、`exam.generate_query_with_plan`、`exam.repair_query`、
`exam.grade_answer`、`resume.jd_auto_match`、`resume.evaluate_model` 六宿主与
`email.skill_draft` 接入白名单(`LANGFUSE_PROMPTS_GROUPS` 追加 `exam,resume,email`),
事实源 `app/prompts/exam.py`、`app/prompts/resume.py`、`app/prompts/skill_email.py`。
三个链都**每请求经 loader 解析**(exam 出题/阅卷在 wf5/wf6 组装点,JD 匹配与默认
评分标准在 resume 服务,邮件草稿在两处共用 builder),无烘焙路径,晋升/回滚 ≤TTL 秒生效。

- **出题两分支=两宿主,不做模板分支**(ADR 0003):面试方案 8:2 配比句在
  `exam.generate_query_with_plan` 骨架里,题数行、试卷标题/题量/分值等配置行走
  `{{count_lines}}/{{requirements}}` 数据块槽,序列化留在调用点;补题指令
  `exam.repair_query` 的渲染成品再作为数据块进出题宿主(一层套一层,都是槽)。
- **SKILL.md 不进 registry**(AC3):`email.skill_draft` 模板只有
  `{{skill_markdown}}` 占位;技能正文经调用点读出后整段作槽值注入。结构性断言在
  `tests/test_prompt_t8_exam_resume_email_chain.py`(catalog 任何模板都不含技能
  正文);平台侧复核(户头恰好、registry 版无技能正文)并入 p2 活体面。
- **远程评分标准覆盖逻辑原样保留**(AC2):远端 `scoring-criteria/by-jd` 有
  `content` 时 `_get_evaluation_model` 整体返回远程文本、**不经过 loader**;
  缺失/异常才回 `resume.evaluate_model` 宿主——registry 只管这份默认文案。
- **字节判据**:白名单关闭态 `prompt_render_diff.py` 的 `exam.*` 九键 + `resume.*`
  两键与迁移前逐字节一致(基线捕获自未重构的 HEAD worktree,邮件链键同测)。
- **exam 内部双句式归一**:core 特需句与 8:2 句式的合并由 T9 落地(见下)。

### P2 旁路扫尾与端点归一(T9,迁移收口)

T9 把最后一批低频宿主接入白名单:`global.context_wrap`、`global.suggestions`、
`router.intent_classify`、`exam.intent_parse`(均单 user 骨架)、`kb.document_select`、
`docs.semantic_split`(均 system+user 完整往返)——`LANGFUSE_PROMPTS_GROUPS` 追加
`kb,docs`(其余五宿主所在分组此前已在场,登记并 sync+晋升即随组自动生效)。事实源
`app/prompts/catalog.py`(global/router 三宿主常量)、`app/prompts/exam.py`
(`exam.intent_parse`)、`app/prompts/kb_docs.py`(kb/docs 两宿主 builder)。至此
**全仓已无游离于中心模块之外的 prompt 指令文本**(兜底常量镜像与数据块序列化器除外),
即 Issue #10 的 AC1。**六宿主都每请求经 loader 解析,无烘焙路径**,晋升/回滚 ≤TTL 秒生效。

- **context_wrap 双写合并(单宿主两路径同字节)**:`generate_response`/`stream_response`
  两处同句 "相关上下文: {context}\n\n用户问题: {message}" 收为 `global.context_wrap`
  一宿主,`llm_service._build_context_message` 走 `message_text_safe`(单消息形状护栏);
  开灰后两条路径送模型的 user 消息同值。
- **端点归一两处(预期渲染差异,非零 diff)**:wf1 `parse_requirements` 改走链侧
  `build_jd_parse_requirements_prompt("", text)`(户头 `jd.parse_requirements`,无记忆→
  `{{memory_section}}` 空串,旧"你是一个招聘助手"措辞退出端点文件);wf4
  `generate_interview_plan` 改走 `build_interview_plan_query_prompt()`(户头
  `interview.plan_query` 零槽宿主,旧 17 字符 → 宿主 32 字符);wf5 试卷意图解析无链侧
  对应物,原文逐字骨架化为新宿主 `exam.intent_parse`。三处差异详见
  `docs/prompt-inventory.md` endpoint 遗留节"归一三处逐字节差异"。
- **8:2 规则句删除回归唯一源**:`chains/core.py` `_build_exam_special_requirements`
  的 "请按 8:2 配比生成笔试试卷…" 规则句删除,文案源回到 `exam.generate_query_with_plan`
  骨架(core 只保留基句 + 有方案上下文时的包装行)。**门控副作用(记录在案)**:
  `exam_service.py` 的 `has_interview_plan_context` 由 `special_requirements` 子串匹配
  "面试方案"得出——方案 content 非空时包装行仍带该子串,门控 True 不变;**content
  为空时**旧文案的 8:2 句是唯一"面试方案"来源,删除后门控 False → 落常规
  `exam.generate_query` 宿主(空方案本无内容可加权,此结果更正确,是预期差异而非回归)。
- **截断/序列化留调用点(ADR 0003 数据块)**:`kb.document_select` 候选文档
  `json.dumps(compact, ensure_ascii=False)`、`docs.semantic_split` 的正文
  `content[:10000]` 截断都在调用点(截断成品作 `{{content}}`/`{{documents}}` 块值);
  `# 文档(截断)` 这个**标题行属骨架**,在 registry 模板尾(`kb_docs.py`,全角括号),
  不进调用点。registry 版只有 `{{documents}}`/`{{content}}` 槽,不含候选数据。

### 全量验收 + 治理闭环(T10,Issue #11 收口 → #19/#21 换轨存续)

T10 是迁移主线的验收票:不新增户头,把前九票的验证动作固化为常驻门。账目:
35 户全部单一事实源、16 组白名单串在 `.env.example`/runbook/验收门**三处逐字符互钉**
(改分组名册不更新文档即红);trace 可按版本关联(#19 起 = observation 原生链接
`prompt_name`/`prompt_version` + metadata 三件套双轨,取代旧 linkedPrompts)。

- **验收门(常驻,已换轨 Langfuse)** `tests/test_prompt_t10_full_acceptance.py`:
  离线账本层永不跳过——catalog 名册 = **35 户**、分组账目、白名单串三处互钉;
  活体审计层(平台不可达整体 skip)盘 registry 每户有 @production 且
  label 可解析、版本==latest(无待晋升滞留)、内容与 Git 事实源同 hash、
  `run_check` 全量 in_sync。
- **治理闭环的一次性演练**(fragment 改一字→sync→晋升→回滚→trace 版本关联→
  复原归位)原由 MLflow 时代 p10 链脚本承担,已随 #21 删除(历史见 git)。
  **Langfuse 时代不建议重跑该演练**:平台无删除 prompt 版本的脚本 API,临时版本
  无法清场,演练残留会永久污染 latest/@production 账目——等价验收已固化为
  p2 活体脚本(幂等复跑、pin A/B、失联回退,全程"不制造临时户头")+
  上列常驻门。
- **读侧纪律(MLflow 时代踩坑的 Langfuse 对应物)**:SDK `get_prompt` 内建 60s
  SWR 缓存,直读"当前真相"必须 `cache_ttl_seconds=0`(单点在
  `platform.get_prompt_raw`);label 移动会自动失效 SDK 缓存,但**不会**失效应用
  自建 TTL 缓存——≤TTL 的生效延迟预期不变。

## 五、排障入口

| 症状 | 第一现场 |
|---|---|
| UI 能进但 trace 不落库 | backend `.env` 的 `LANGFUSE_ENABLED` / 三键 / `LANGFUSE_ENVIRONMENT`;跑 `test_langfuse_p0.py`(含 flush/批次断言);确认看的是对的 environment |
| 日志 `Prompt registry 解析失败,回退兜底常量` | 平台失联或 @production 未晋升;`sync_prompts.py --check` + `--promote`;注意慢平台≠失联(见 §四 注意) |
| 日志 `形状不符` | 有人在 UI 直接改了 prompt 内容(漂移)→ 以 Git 为准重跑 sync,再核对 label |
| `test_prompt_consistency.py` 红 / `--check` 退出 1 | 漂移(两者同一实现,判据必一致):`--check` 的 `[drift]/[missing]` 行点名 → `sync_prompts.py` 对齐 → 转绿;红名单只有没 sync 的名字 |
| 晋升 403 | `production` 是 protected label:key scope/套餐授权问题,不是代码 |
| 直读 registry 拿到旧版本 | 没带 `cache_ttl_seconds=0`(SDK 内建缓存);走 `platform.get_prompt_raw`,别裸调 `get_prompt` |
| 误删 label/写错 labels | `new_labels` 是全量替换——只并集不顺手删;`latest` 是保留伪 label 写不进(400) |
| 请求偶发变慢随后正常 | 平台响应慢 + TTL 到期首请求;临时关 `LANGFUSE_PROMPTS_ENABLED` 或调大 TTL(§四 注意) |
| 评估镜像告警 / `_meta.mirror_error` 非空 | 镜像软失败不拦门禁(本地报告是真源);p6 脚本上该项**必须红**——查平台可达、key 写权限、datasets 名 |
| REST 读回对账缺分/报错 | #20 活体钉死的口径:`experiments.list` 的 scoreLimit ≤50(超了 400 too_big);`list_items` 合法 fields=`core/dataset/io/metadata/itemMetadata/experimentMetadata/scores`(**没有 `basic`**;不带 scores 会误报缺分);run 级分数默认不内嵌,用 `scores.get_many(experiment_id=…)`;trace metadata 读回被**扁平化+字符串化**(True→'true'),等值比对先归一 |
| 本机 5000 口返回 AirPlay 页/403 | 别把网关/自建服务放 5000;活体评估脚本统一带 `GATEWAY_BASE_URL=""` 走 LLM_* 直连回退 |
| 脱敏字段没生效 | `mask_otel_spans` 钩子抛错会**静默丢弃整批**导出——门面有哨兵告警日志,先看 backend 日志再查钩子 |
| 旧时代 run/trace 要考古 | MLflow 容器只读窗口两周内看旧 UI;之后仅存 git 历史(手册旧版、`evals/reports/` 证据、ADR-0004 对照注记) |

## 六、判据工具

- `scripts/prompt_render_diff.py`:迁移前后渲染对照(64 键账目常驻)。判据=
  **白名单关闭态**全部键字节不变;5 个归一键(两 endpoint 键 +
  `exam.special_requirements.context`/`.empty`/`.nobase`)是记录在案的预期差异,
  见 `docs/prompt-inventory.md` endpoint 遗留节,不在零 diff 判据内。
- `scripts/sync_prompts.py --check` / `tests/test_prompt_consistency.py`:漂移门
  (同一实现 `check_drift`);平台可达时真体检全量 35 户,红绿机制另有离线镜像用例。
- `scripts/test_langfuse_p0.py`:trace 基线七项(接线/generation+usage/流式终止块/
  EMBEDDING/LangGraph 会话绑定中途改 tags/脱敏读回/读回全走平台 REST)。
- `scripts/test_langfuse_p1.py`:Dify 工作流 blocking/streaming 旁路聚合 +
  RAG 全链单 trace 形状(根 `rag.ask_question` + RETRIEVER + EMBEDDING + GENERATION)。
- `scripts/test_langfuse_p2_prompts.py`:**PR-2 registry 活体验收六项**——体检幂等
  (二跑全 skip 零新版本)、registry/cache 态原生链接+三件套、端到端送模型字节、
  pin A/B(双版本证据或降级 SKIP)、失联回退三态可见闭环;全程不制造临时户头。
- `scripts/test_langfuse_live_chains.py`:chat/jd 链真跑 `run_stream`,断言 trace
  出数、user/environment 全行落值、`trace_name=agent.stream`、`route.*` 标签、
  GENERATION 带 usage。`scripts/langfuse_trace_audit.py <session_id>`:逐条
  best-practices 自审;共享读回层 `scripts/langfuse_readback.py`(fields 瘦身/
  窗口加长/空行集可判定)。
- `scripts/test_langfuse_p6_eval_mirror.py`:评估镜像活体门(三套 datasets 注入
  真实评测跑),判据=**每次 run 都镜像**、run 名 `{dataset}-{label}-{UTC}`、
  全程 `environment=evaluation`、`_meta.mirror_error` 非空即红;演练新增时间戳报告
  移入 `evals/reports/p6_mirror_keep/` 留对账证据,datasets 本体幂等 upsert 不动。
- 评估 harness 三件套(`tests/dify_deepeval`、`tests/jd_generate_query`、
  `tests/jd_parse_deepeval`):conftest 同口径装配 `PROMPT` 预检硬红在前 +
  `init_eval_langfuse` 镜像软失败在后;本地 JSON 报告是门禁真源。
- `tests/test_prompt_t3…t10_*.py`:各链常驻离线门(机制/账目层)+ t10 活体审计层;
  旧 MLflow 时代的逐链活体演练脚本已随 #21 删除,等价面见上面 p2/p6/live_chains。
- `tests/test_mlflow_retirement.py`:**净退场防回潮门**(Issue #21)——活动引用
  清零钉死(imports/配置字段/依赖声明/兼容读/已删载体/手册指针);provenance
  注释豁免面由该文件 docstring 界定。
