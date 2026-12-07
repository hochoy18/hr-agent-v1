# MLflow 运维手册(部署 · 健康检查 · Prompt 工作流)

> 适用范围:P0 可观测(trace)+ AI Gateway + P1/T2 起用的 Prompt Registry。
> 决策依据:`docs/adr/0001-0003`;术语以 `CONTEXT.md` 为准(事实源/同步/晋升/回滚/漂移/兜底常量)。

## 一、部署形态

compose 在**仓库外**目录:`~/Desktop/AI/202607_智泊/直播/HR-Agent/mlflow/`
(含 `docker-compose.yml`、`init_bucket.py`、`.env`)。三个组件:

| 组件 | 容器名 | 镜像 | 端口(宿主) |
|---|---|---|---|
| MLflow 3.x Tracking Server | mlflow-server | `ghcr.io/mlflow/mlflow:v3.18.0-full` | **127.0.0.1:5000**(另绑 `[::1]:5000`) |
| MinIO(artifacts 对象存储) | mlflow-minio | `minio/minio:RELEASE.2023-03-20T20-16-18Z` | 9000(API)/ 9001(Console) |
| PostgreSQL backend store | pg16_vector(**仓外既有容器**,非本 compose 管理) | `pgvector/pgvector:pg16` | 5432 |

关键设计:

- **backend store = PG**:`postgresql://pghr:<PG_PASSWORD>@host.docker.internal:5432/mlflow`。
  库 `mlflow` 需提前在 PG 中建好;实验/prompt/trace 元数据都在 PG,重启不丢。
  容器经 `host.docker.internal:host-gateway` 访问宿主机 PG。
- **artifacts = MinIO**:`--artifacts-destination s3://mlflow-artifacts`,server 侧
  `MLFLOW_S3_ENDPOINT_URL=http://minio:9000`(容器网络内地址)。一次性容器
  `minio-init` 用镜像自带 boto3 创建 bucket(新版 `minio/mc` 镜像已下架)。
- **端口只绑 127.0.0.1**:macOS AirPlay 接收器占 `*:5000`,绑 0.0.0.0 起不来;
  本机 `http://localhost:5000` 不受影响。需局域网访问时关 AirPlay 或改映射 `5001:5000`。
- **job 引擎 = executor**:v3.18 默认 Huey 引擎每 @job 常驻 consumer 进程(~2GB),
  8GB 本机扛不住;`MLFLOW_SERVER_JOB_EXECUTION_ENGINE=executor` 改单 runner 线程执行,
  并把 judge/online-scoring 并发压到 2。tracking/UI/artifacts 不受影响。

## 二、启动与停止

```bash
cd ~/Desktop/AI/202607_智泊/直播/HR-Agent/mlflow
docker compose up -d          # 首次会自动跑 minio-init 建 bucket
docker compose logs -f mlflow # 起不来时第一现场
docker compose down           # 停止(数据在 PG 卷与 minio_data 卷,不丢)
```

前置:pg16_vector 容器在跑(`docker ps | grep pg16_vector`)。

## 三、健康检查

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:5000/health   # → 200(mlflow 3.18 起 /healthping 已 404)
```

UI:`http://127.0.0.1:5000`(Experiments = trace;Prompts = registry;GenAI 评估入口同在此)。

backend 应用侧自检(需 server 在跑):

```bash
cd backend
.venv/bin/python scripts/test_mlflow_p0.py          # trace/autolog/gateway 链路
.venv/bin/python scripts/test_mlflow_p2_prompts.py  # prompt 解析→trace 可见→失联回退
.venv/bin/python scripts/test_mlflow_p3_chat_chain.py  # 对话主链灰度+晋升/回滚演练(会真实写 registry)
.venv/bin/python scripts/test_mlflow_p4_rag_chain.py   # 知识库链灰度+两级回滚演练(同上)
.venv/bin/python scripts/test_mlflow_p5_interview_chain.py  # 面试链+评估裁判灰度、rules 数据块、两级回滚演练(同上)
.venv/bin/python scripts/test_mlflow_p8_exam_resume_email_chain.py  # 试卷/简历/邮件链灰度、AC2 远程覆盖、两级回滚演练(同上)
.venv/bin/python scripts/test_mlflow_p6_deepeval_ab.py      # deepeval A/B 注入 + AC2 红绿闭环 + --check 同判据演练(同上;活体段可用 P6_SKIP_LIVE_AB=1 跳过)
```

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
  自带防漂门禁。server 没起时一致性测试 skip(体检命令则显性报错)。

- **幂等**:内容 hash(content_sha)与 registry 最新版一致 → skip,不产生新版本;
  重复跑安全。有漂移(改了文案再 sync)→ 注册新版本。
- **归属**:每个新版本自动打 tag:`git_sha / git_author / git_message / content_sha /
  source_path`——UI 里能回溯这版文案来自哪个 commit。归属以**注册时刻**为准:若注册时
  事实源文件尚未提交,tag 会标"uncommitted",之后 sync 因内容未变而 skip,**不会**回头
  刷新归属;需要校正时手工一次性改版本 tag(只动元数据,不影响 content_sha 幂等):
  `mlflow.genai.set_prompt_version_tag("global.system", 1, "git_sha", "<40位sha>")`。
- **实验关联纪律**:mlflow 把"该 prompt 在哪些实验被使用"记在 prompt tag
  `_mlflow_experiment_ids` 上,register/load(link_to_model=True) 按**当前活跃实验**
  追加。`sync_prompts.py` 与运行时 loader 都已显式 `set_experiment(MLFLOW_EXPERIMENT_NAME)`
  钉住业务实验,所以正常路径永不关联 Default(0)。但**手写一次性脚本**(晋升、改 tag、
  调试)若不设实验就调 load/register,会把 prompt 关联进 Default——脚本开头务必照抄
  `sync_prompts.py` 的 set_tracking_uri + set_experiment 两行。prompt 级 tag 只能用
  `mlflow.genai.set_prompt_tag / set_prompt_version_tag / delete_prompt_tag`,通用
  registered_model tag API 对 prompt 会直接抛错。
- **sync 失联必炸**:sync 是发布动作,registry 不可达时报错退出 1,不会静默
  (与运行时的"回退不阻断"纪律相反,勿混淆)。

**晋升 @production**(评估通过后,人工执行):

```bash
cd backend && .venv/bin/python - <<'EOF'
import mlflow, mlflow.genai
mlflow.set_tracking_uri("http://127.0.0.1:5000")
pv = mlflow.genai.load_prompt("global.system")        # 最新已同步版本
mlflow.genai.set_prompt_alias("global.system", "production", pv.version)
EOF
```

**回滚**:把 @production 移回旧版本号即可,无需发版:

```bash
mlflow.genai.set_prompt_alias("global.system", "production", <旧版本号>)
```

**运行时解析**(ADR 0002,`app/prompts/loader.py`):
registry → 进程内 TTL 缓存(默认 60s)→ 兜底常量。
registry 失联/别名未晋升/内容形状不符 → WARNING + 兜底常量,**请求绝不中断**。

> **注意:"失联回退"≠"慢服务器"**。端口拒连(进程没跑)会秒级失败秒回退;但 server
> **活着而响应慢**时,mlflow REST 客户端会退避重试,T2 的 fetch 没有设每请求超时预算,
> 表现为**每次 TTL 到期后的第一个请求挂 2-3 分钟**然后照常成功。保证不了 server 健康时,
> 要么关 `MLFLOW_PROMPTS_ENABLED`,要么把 TTL 调大;超时预算本身留待后续 ticket 决策
> (T3 未做,归 T6),不在 T2 修。注意:对话主链开灰后(router/chat 每请求解析),
> 慢服务器窗口内受影响的不止 global.system,主链请求同样可能拖慢——server 不健康先关总闸。

```bash
# backend/.env 灰度开关
MLFLOW_PROMPTS_ENABLED=true
MLFLOW_PROMPTS_GROUPS=global,fragments,router,chat,rag,interview,judge,exam,resume,email,jd,criteria,editing,resources,kb,docs   # 分组是启用最小单位;清空白名单=整体回滚(T9 起全十六分组在场=全量迁移完成)
MLFLOW_PROMPTS_ALIAS=production
MLFLOW_PROMPTS_CACHE_TTL_SECONDS=60
```

- 晋升后 ≤TTL 秒生效;**chat agent 子图(langgraph)在构建时刻烘焙 prompt,
  该路径晋升/回滚需重启 backend 进程**才生效(LLMService 主路径无此限制)。
- 紧急回滚三板斧:改别名(秒级,重启后生效于烘焙路径)→ 清空白名单分组
  (新请求立即走兜底常量)→ 重启进程。

### Prompt 钉注入与 deepeval A/B(T6)

评估侧对同一 prompt 的两个版本做可比对 A/B,用 **`PROMPT` 环境变量钉注入**
(运行时解析路径内、进程级的临时指向,不改 @production、不影响其他进程):

```bash
cd backend
PROMPT=judge.dify_eval@12 .venv/bin/python -m pytest tests/dify_deepeval -k jd_001  # 钉版本号
PROMPT=judge.dify_eval@production …                                                  # 钉别名亦可,解析后记录实际版本号
PROMPT=global.system@3,chat.answer_with_memory@1 …                                   # 多名字逗号分隔
```

- **ref 语法**:版本号写**裸数字**(`@12`);`@v12` 会被当别名解析而报错。注入压过
  白名单与默认别名,也压过代码里显式传的 `alias="production"`(p6 脚本 2b 步钉死)。
  每个名字只允许一条——`judge.dify_eval@1,judge.dify_eval@2` 显性报错而非静默
  last-wins(A/B 的证据要求每名字版本唯一)。
- **版本证据三层一致**:trace 的 `mlflow.linkedPrompts`(span 属性)与 tags 镜像、
  报告 `_meta.prompt.resolved_versions`(记录别名注入解析出的**实际数值版本**)、
  trace 标签 `eval_prompt_pin`。两轮 A/B 的 trace 落在评估专用实验
  **`{MLFLOW_EXPERIMENT_NAME}-deepeval`**(与业务 trace 隔离;可用
  `EVAL_MLFLOW_EXPERIMENT` 覆盖,`EVAL_MLFLOW_TRACE=1` 可在无注入时也开评估 trace;
  覆盖值两轮必须一致,否则 A/B 分家——报告 `_meta.prompt.mlflow_experiment` 各自留痕)。
  harness 先指实验、再跑预检,预检那次 registry 命中的 `_mlflow_experiment_ids`
  关联也落在 -deepeval 实验而不是业务主实验。
- **失败语义分侧**:业务运行时对"钉的版本不可达"回退兜底常量 + WARNING(请求不破,
  `ResolvedPrompt.pinned=True` 留痕);评估 harness 反之——pytest_configure 预检
  (格式错/名字未登记/版本不可达一律 `pytest.UsageError` 退出 4)。**评估绝不拿兜底
  冒充某版本的成绩**。
- **坑(mlflow 3.18 实测)**:`mlflow.set_experiment()` 会把实验 id 写进
  `MLFLOW_EXPERIMENT_ID` 环境变量供子进程继承;若继承环境里同时有
  `MLFLOW_EXPERIMENT_NAME` 且与 id 不一致,任何解析实验的调用都会抛
  name/id mismatch。跨进程调 sync CLI 或评估脚本时遇到该错,**清掉这两个变量**
  而不是改代码(p6 脚本的 `run_cli` 就是这么做的)。

### 对话主链灰度状态(T3)

T3 把 `router.react_decision`、`chat.answer_with_memory`、`fragments.memory_header`
三个户头接入白名单,可开 `MLFLOW_PROMPTS_GROUPS=global,fragments,router,chat` 让
**路由→闲聊→记忆**整条链走 registry。三条链的晋升时效不同,回滚要心里有数:

- **router(T3 起改为每请求解析)**:system 不再烘焙进编译图,而是作为输入消息首条
  注入,`_get_router_agent()` 退化为与 intents 无关的进程内单例。@production 移动
  **≤TTL 秒生效,无需重编译或重启**(默认 60s=最迟 60s;新进程/清缓存立即。
  回滚演练见 `test_mlflow_p3_chat_chain.py` 第 4 步,演练把 TTL 缩到 5s 观察自然到期)。
- **chat 兜底宿主**(`_build_memory_augmented_prompt`):同样每请求经 loader 解析,
  ≤TTL 秒生效(与 router 同一条别名解析路径)。
- **chat agent 子图**(`nodes/chat_agent.py` 的 `global.system`):仍是构建时刻烘焙,
  该路径晋升/回滚需重启进程——这是已知差异,非 T3 引入。

> T3 前 `router` 的 system 文本烘焙进 `_router_agents[(intents, system)]` 缓存键,
> 晋升要等该 intents 组合的新 key 触发重编译;现在编译图不携带 system,单例只建一次。

### 知识库问答链灰度状态(T4)

T4 把 `rag.kb_routing`、`rag.query_enhance`、`rag.answer`、`rag.general_answer`
四个户头接入白名单(`MLFLOW_PROMPTS_GROUPS` 追加 `rag`),LangChain
`ChatPromptTemplate` 载体自此退役——rag 链模板与 router/chat 一样**每请求经
loader 解析,无烘焙路径**,晋升/回滚 ≤TTL 秒生效,重启进程不是必需动作。

- **查询改写开关**:`KB_QUERY_ENHANCE_ENABLED=false` 时在解析之前就短路(连
  loader 与模型都不触碰,白名单开着也一样),回滚 rag 分组不必关这个开关,反之亦然。
- **两级回滚都已演练**(`test_mlflow_p4_rag_chain.py` 第 4 步,演练把 TTL 缩到
  5s 观察自然到期):
  1. 白名单移出 `rag`(最轻):rag 四名字零网络回兜底,其他已启用分组不受影响;
  2. `@production` 别名移动(单名字级):指回旧版秒级生效,窗口内 router/chat
     照走 registry、字节=事实源;演练版本已删除,终态与 Git 一致。
- **检索数据永不进 registry**:`{{context}}`/`{{question}}` 是数据块槽位,UI 里
  看到的模板就是占位符形状;删槽改形状会被守卫拦(WARNING+兜底重渲染)。

### 面试链与评估裁判灰度状态(T5)

T5 把 `interview.speaker_role`、`interview.qa_judge`、`interview.analysis` 三宿主
与 `judge.dify_eval` 接入白名单(`MLFLOW_PROMPTS_GROUPS` 追加 `interview,judge`),
事实源 `app/prompts/interview.py`(+ catalog 的 judge 单 system),自研载体模块
`app/services/interview_prompts.py` 自此退役。面试链同样**每请求经 loader 解析,
无烘焙路径**,晋升/回滚 ≤TTL 秒生效。

- **规则档位=数据块素材,不单独立户**(AC2):`app/rules/interview_rules_v1.json`
  经 `app/rules/render.py` 渲染的档位文本走 `{{rule_header}}`/`{{field_definitions}}`/
  `{{scoring_rules}}` 槽,每次渲染取**当前**规则文件——宿主 prompt 版本演进与
  `rule_version` 互不冻结(registry 里也不存在任何"档位"户头,自检脚本第 2 步核过)。
  `interview_rules_v1.json` 的 `applies_to` 即按 registry 户头名列举。
- **自研版本号退役**(AC4):`INTERVIEW_ANALYSIS_PROMPT_VERSION = "v3.5-rule-scored"`
  已删;评价结果 `prompt_version` 改记 `interview.analysis@vN`(registry/cache 命中)
  或 `@fallback`(白名单直通、失联、或形状守卫回退)——打标前先按 `render_messages_safe`
  同判据核对形状,**实发字节来自哪版就记哪版**,守卫回退时不为 registry 版本背书。
- **judge 分组=测试侧白名单**:`dify_eval_judge._messages` 按名字取裁判 system;
  `judge` 不在白名单(或 server 失联)时直通兜底常量、零网络,离线评估套件不受影响。
- **分组已整组在场**:T7 迁 `interview.plan_query`/`interview.candidate_resolve` 时
  无须再动白名单——一旦登记并 sync+晋升,即随已启用的 `interview` 分组自动走
  registry(分组是启用最小单位,没有逐名字爬坡;想让新户头先观察,就先别 sync 它)。
- **两级回滚都已演练**(`test_mlflow_p5_interview_chain.py` 第 4 步,TTL 缩到 5s):
  1. `@production` 别名移动只作用于 `interview.analysis`:标记版秒级生效、同版下档位
     口径仍随规则文件,其余名字(含同分组与 rag/judge)版本与渲染均不受影响;指回
     旧版秒级回到事实源字节,演练版本已删除,终态与 Git 一致;
  2. 白名单移出 `interview,judge`(最轻):四名字零网络回兜底、`prompt_version` 记
     `@fallback`,其余分组照走 registry。

### 编辑/资源链灰度状态(T7)

T7 把 `editing.jd_request_parse`、`editing.criteria_request_parse`、`editing.jd_rewrite`、
`editing.criteria_rewrite`、`resources.delete_request_parse`、`jd.parse_requirements`、
`jd.generate_query`、`criteria.generate_query`、`interview.plan_query`、
`interview.candidate_resolve` 十宿主接入白名单(`MLFLOW_PROMPTS_GROUPS` 追加
`jd,criteria,editing,resources`;interview 组 T5 起本就在名单,迁入的两宿主随
sync+晋升自动生效),事实源 `app/prompts/editing.py`、`app/prompts/resources.py`、
`app/prompts/dify_queries.py`(改造原 builder)、`app/prompts/interview.py`。
与先前各票一致**每请求经 loader 解析,无烘焙路径**,晋升/回滚 ≤TTL 秒生效。

- **端点零改动即被治理(AC2)**:dify_queries 两个生成 query builder 自 T1 起就是
  agent 链与 REST 端点共用的单一入口,T7 在 builder 处接 loader——
  `endpoints/hr_workflows.py` 的 generate-jd / generate-scoring-criteria 一行未改。
  p7 脚本第 2 步在真实 registry 复核:两条引导句全库各只挂一个户头、端点与链同窗
  取数只出现 `jd.generate_query` 一个名字(无第二户头)。
- **近重复收编不消解**:链侧骨架 `jd.parse_requirements`/`interview.plan_query` 已进
  registry;端点副本(`endpoint.requirements_parse`/`endpoint.plan_query` 遗留措辞)
  与平台侧 prompt 维持边界,归一属 T9/Phase 3——本票只治理代码侧发给 Dify 的文本。
- **字节判据**:白名单关闭态 `prompt_render_diff.py` 全 51 键(T7 补 12 键:
  `editing.*` 四键、`resources.delete_request_parse`、`jd.*` 两键 +
  `criteria.generate_query`、`interview.*` 两键,另含端点共用 builder 的键)与
  迁移前逐字节一致,基线捕获自未重构的 HEAD worktree;开启态复核 = p7 脚本第 1 步。
- **两级回滚都已演练**(`test_mlflow_p7_editing_resources_chain.py`,TTL 缩到 5s),
  且覆盖 **AC"各分组可独立回滚"**:
  1. `@production` 别名移动只作用于 `editing.jd_rewrite`:标记版秒级生效、原 JD/
     修改要求数据块照旧注入,同组他名与 jd/interview/rag 版本渲染均不受影响;指回
     旧版秒级回到事实源字节,演练版本已删除,终态与 Git 一致;
  2. 白名单移出 `jd,criteria,editing,resources`(最轻):八宿主零网络回兜底
     (渲染=事实源字节、source 诚实记 fallback),**同批迁入的 interview 两宿主不牵连**、
     照走 registry(第 5c 步),其余分组不受影响。

### 试卷/简历/邮件链灰度状态(T8)

T8 把 `exam.generate_query`、`exam.generate_query_with_plan`、`exam.repair_query`、
`exam.grade_answer`、`resume.jd_auto_match`、`resume.evaluate_model` 六宿主与
`email.skill_draft` 接入白名单(`MLFLOW_PROMPTS_GROUPS` 追加 `exam,resume,email`),
事实源 `app/prompts/exam.py`、`app/prompts/resume.py`、`app/prompts/skill_email.py`。
三个链都**每请求经 loader 解析**(exam 出题/阅卷在 wf5/wf6 组装点,JD 匹配与默认
评分标准在 resume 服务,邮件草稿在两处共用 builder),无烘焙路径,晋升/回滚 ≤TTL 秒生效。

- **出题两分支=两宿主,不做模板分支**(ADR 0003):面试方案 8:2 配比句在
  `exam.generate_query_with_plan` 骨架里,题数行、试卷标题/题量/分值等配置行走
  `{{count_lines}}`/`{{requirements}}` 数据块槽,序列化留在调用点;补题指令
  `exam.repair_query` 的渲染成品再作为数据块进出题宿主(一层套一层,都是槽)。
- **SKILL.md 不进 registry**(AC3):`email.skill_draft` 模板只有
  `{{skill_markdown}}` 占位;技能正文经调用点读出后整段作槽值注入。结构性断言在
  `tests/test_prompt_t8_exam_resume_email_chain.py`(catalog 任何模板都不含技能
  正文),p8 脚本第 2 步在真实 registry 上复核。
- **远程评分标准覆盖逻辑原样保留**(AC2):远端 `scoring-criteria/by-jd` 有
  `content` 时 `_get_evaluation_model` 整体返回远程文本、**不经过 loader**;
  缺失/异常才回 `resume.evaluate_model` 宿主——registry 只管这份默认文案。
  离线(`TestRemoteCriteriaOverride`)与真实环境(p8 第 4 步,取数 spy)双向钉住。
- **字节判据**:白名单关闭态 `prompt_render_diff.py` 全 39 键(新增 `exam.*` 九键 +
  `resume.*` 两键,邮件链旧键同测)与迁移前逐字节一致,基线捕获自未重构的 HEAD
  worktree;开启态复核 = p8 脚本第 1 步。
- **两级回滚都已演练**(`test_mlflow_p8_exam_resume_email_chain.py`,TTL 缩到 5s):
  1. `@production` 别名移动只作用于 `exam.grade_answer`:标记版秒级生效、数据块照旧,
     同组他名与 interview/rag 版本渲染均不受影响;指回旧版秒级回到事实源字节,
     演练版本已删除,终态与 Git 一致;
  2. 白名单移出 `exam,resume,email`(最轻):七宿主零网络回兜底(渲染=事实源字节),
     其余分组照走 registry。
- **exam 内部双句式归一 deferred**:`chains/core.py` 特需句与方案分支 8:2 句式的
  合并属 Phase 3 改写,与"只迁移不改写"的字节判据冲突,T8 不动(inventory 备注)。
  `exam.intent_parse` 与端点 prompts 属 T9。

### P2 旁路扫尾与端点归一(T9,迁移收口)

T9 把最后一批低频宿主接入白名单:`global.context_wrap`、`global.suggestions`、
`router.intent_classify`、`exam.intent_parse`(均单 user 骨架)、`kb.document_select`、
`docs.semantic_split`(均 system+user 完整往返)——`MLFLOW_PROMPTS_GROUPS` 追加
`kb,docs`(其余五宿主所在分组此前已在场,登记并 sync+晋升即随组自动生效)。事实源
`app/prompts/catalog.py`(global/router 三宿主常量)、`app/prompts/exam.py`
(`exam.intent_parse`)、`app/prompts/kb_docs.py`(kb/docs 两宿主 builder)。至此
**全仓已无游离于中心模块之外的 prompt 指令文本**(兜底常量镜像与数据块序列化器除外),
即 Issue #10 的 AC1。**六宿主都每请求经 loader 解析,无烘焙路径**,晋升/回滚 ≤TTL 秒生效。

- **context_wrap 双写合并(单宿主两路径同字节)**:`generate_response`/`stream_response`
  两处同句 "相关上下文: {context}\n\n用户问题: {message}" 收为 `global.context_wrap`
  一宿主,`llm_service._build_context_message` 走 `message_text_safe`(单消息形状护栏);
  开灰后两条路径送模型的 user 消息同值(p9 脚本 1b 步钉死)。
- **端点归一两处(预期渲染差异,非零 diff)**:wf1 `parse_requirements` 改走链侧
  `build_jd_parse_requirements_prompt("", text)`(户头 `jd.parse_requirements`,无记忆→
  `{{memory_section}}` 空串,旧"你是一个招聘助手"措辞退出端点文件);wf4
  `generate_interview_plan` 改走 `build_interview_plan_query_prompt()`(户头
  `interview.plan_query` 零槽宿主,旧 17 字符 → 宿主 32 字符);wf5 试卷意图解析无链侧对应物,原文
  逐字骨架化为新宿主 `exam.intent_parse`。三处差异详见 `docs/prompt-inventory.md`
  endpoint 遗留节"归一三处逐字节差异"。
- **8:2 规则句删除回归唯一源**:`chains/core.py` `_build_exam_special_requirements`
  的 "请按 8:2 配比生成笔试试卷…" 规则句删除,文案源回到 `exam.generate_query_with_plan`
  骨架(core 只保留基句 + 有方案上下文时的包装行)。这是 T8 deferred 的 exam 双句式归一的落地。
  **门控副作用(记录在案)**:`exam_service.py:697` 的 `has_interview_plan_context` 由
  `special_requirements` 子串匹配"面试方案"得出——**方案 content 非空时**,包装行
  "当前面试方案《…》"仍带该子串,门控 True 不变;**content 为空时**(render_diff 键
  `exam.special_requirements.context(empty)`),旧文案的 8:2 句是唯一"面试方案"来源,删除后
  门控由 False 判定 → 落常规 `exam.generate_query` 宿主(空方案本无内容可加权,此结果更正确,
  是预期差异而非回归)。
- **截断/序列化留调用点(ADR 0003 数据块)**:`kb.document_select` 候选文档
  `json.dumps(compact, ensure_ascii=False)`、`docs.semantic_split` 的正文
  `content[:10000]` 截断都在调用点(截断成品作 `{{content}}`/`{{documents}}` 块值);
  `# 文档(截断)` 这个**标题行属骨架**,在 registry 模板尾(`kb_docs.py:44`,全角括号),
  不进调用点。registry 版只有 `{{documents}}`/`{{content}}` 槽,不含候选数据
  (p9 脚本 2d 复核 registry 版无"考勤制度")。
- **字节判据**:白名单关闭态 `prompt_render_diff.py` 补 T9 十三键(`global.*` 三键、
  `router.intent_classify`、`kb.document_select.messages`、`docs.semantic_split.messages`、
  `exam.intent_parse`/`special_requirements` 四变体、两归一端点键),除三处归一键为
  预期差异外,其余键与迁移前逐字节一致;开启态复核 = p9 脚本第 1 步。
- **两级回滚都已演练**(`test_mlflow_p9_bypass_sweep_chain.py`,TTL 缩到 5s):
  1. `@production` 别名移动只作用于 `kb.document_select`(system+user 宿主):标记版秒级
     生效、候选数据块照旧注入,同批 docs/global/exam 与 rag 版本渲染均不受影响;指回旧版
     秒级回到事实源字节,演练版本已删除,终态与 Git 一致;
  2. 白名单移出 `kb,docs`(最轻):两宿主零网络回兜底(渲染=事实源字节,source 记
     fallback),本批其余四宿主(既有分组)与 rag 照走 registry。

### 全量验收 + 治理闭环演练(T10,Issue #11 收口)

T10 是迁移主线的验收票:不新增户头,把前九票的验证动作固化为常驻门,并做一遍端到端
治理闭环。spec 问题陈述逐项核销(证据记录在 Issue #11):重复漂移不复存在(35 户全部
单一事实源,16 组白名单串在 `.env.example`/runbook/验收门三处互钉)、改文案不再必须
发版(fragment 改一字→sync→晋升,业务 ≤TTL 生效,实测 4.98s)、trace 可按版本关联
(三轮对话 span `linkedPrompts` 各指 4/8/4)。

- **验收门(常驻)** `tests/test_prompt_t10_full_acceptance.py`(8 用例,离线账本层
  永不跳过,活体层随 server 可达整体 skip):catalog 名册 = **35 户**(spec "~25" 为
  早期估算,收敛口径见 inventory 三、计数核对)、分组账目、16 组白名单串与
  `.env.example`/runbook 逐字符互钉——T9 评审遗留"16 组白名单字符串未对 catalog
  派生分组做测试钉死"在此闭环;活体侧盘 registry 每户有 @production 且别名=latest=
  与 Git 同 hash。
- **治理闭环演练(一次性,可重跑)** `scripts/test_mlflow_p10_full_acceptance_chain.py`:
  幂等 sync(二跑全 skip)→ 35 户 @production 全量盘账 → `fragments.memory_header`
  改一字(复述→复读)→ sync 出新版(latest 前进、@production 不动)→ `sync --check`
  与一致性测试同场景绿→红→绿(漂移可见)→ 晋升标记版,记忆块两处宿主(chat
  `answer_with_memory` 组装、editing `jd_request_parse`)同现新字而同批 chat/global/rag
  版本渲染不受影响 → 别名指回原版,TTL=5s **自然到期 4.98s 复原**,无重启 → trace 三轮
  linkedPrompts 读回各指当时 @production → Git 复原后反向漂移报警 → 删演练版本、读回
  删净,终态 latest=@production=Git。演练用专属实验
  `{MLFLOW_EXPERIMENT_NAME}-p10-acceptance`,settings 进程内覆盖、finally 复原。
- **本演练新踩的两个 registry 读侧坑(后续脚本必读)**:
  1. `mlflow.genai.load_prompt` 有内建 **PromptCache**:别名结果默认缓存 60s
     (`MLFLOW_ALIAS_PROMPT_CACHE_TTL_SECONDS`)、版本结果默认缓存 **∞**
     (`MLFLOW_VERSION_PROMPT_CACHE_TTL_SECONDS`)——想"看当前真相"的脚本/交互直读会
     拿到旧值(首跑 4 项假红即源于此)。应用 loader 一直传 `cache_ttl_seconds=0`
     (`app/prompts/loader.py`)旁路,审计读取同款;
  2. `delete_prompt_version` 是**软删**:版本行留 REDACTED 墓碑,但**指向该版本的
     别名一并删除**,且新版本号跳过墓碑("latest+1"假设不成立)——删版本前先确认
     @production 不指它,删后读回确认;误删别名要重新 `set_prompt_alias` 修复。

## 五、排障入口

| 症状 | 第一现场 |
|---|---|
| server 起不来 | `docker compose logs mlflow`;多为 PG 容器没跑 / `mlflow` 库不存在 / 5000 被占 |
| UI 能开但 trace 不落库 | backend `.env` 的 `MLFLOW_ENABLED`、`MLFLOW_TRACKING_URI`;跑 p0 脚本 |
| 日志 `Prompt registry 解析失败,回退兜底常量` | server 挂了或 `@production` 未晋升;`sync_prompts.py --dry-run` + 晋升命令 |
| 日志 `shape/形状不符` | 有人在 UI 直接改了 prompt 内容(漂移)→ 以 Git 为准重跑 sync,再核对别名 |
| `test_prompt_consistency.py` 红 / `--check` 退出 1 | 漂移(两者同一实现,判据必一致):`--check` 的 `[drift]/[missing]` 行点名 → `sync_prompts.py` 对齐 → 转绿;红名单只有没 sync 的名字 |
| 子进程报 `MLFLOW_EXPERIMENT_ID … does not match … for experiment name …` | 父进程 `set_experiment` 把实验 id 写进了环境给子进程继承,与 NAME 不一致(见第四节 T6 坑);`unset MLFLOW_EXPERIMENT_ID MLFLOW_EXPERIMENT_NAME` 后重跑 |
| 请求偶发挂几分钟随后照常成功 | server 活着但慢,fetch 无超时预算(见第四节注意);查 server 负载/executor,临时关 `MLFLOW_PROMPTS_ENABLED` |
| UI 里 prompt 关联出 Default 实验 | 某次手写脚本没 `set_experiment`(见"实验关联纪律");用 `mlflow.genai.set_prompt_tag` 把 `_mlflow_experiment_ids` 里的 `0` 去掉,脚本补两行 |
| MinIO 403/连接失败 | `docker logs mlflow-minio`;bucket 没了就重跑 `docker compose up minio-init` |
| PG 迁移/元数据问题 | `docker exec -it pg16_vector psql -U pghr -d mlflow`(表前缀 `prompts`/`logged_models`/`trace*`) |
| 本机 curl :5000 返回 AirPlay 页面 | 用了 `0.0.0.0` 语义的探测;固定用 `http://127.0.0.1:5000` |
| gateway 调用 404 | `GATEWAY_BASE_URL` 应为 `http://127.0.0.1:5000/gateway/mlflow/v1`;回退直连=注释该行重启 |

## 六、判据工具

- `scripts/prompt_render_diff.py`:迁移前后渲染对照。判据=**白名单关闭态**全部键
  字节不变(T2 `global.system` 14 键;T3 补 `router.react_decision.*` 双键 16/16;
  T4 补 `rag.*` 四键 20/20;T5 补 `interview.*` 七键 + `judge.dify_eval.system`
  共 28 键,迁移前基线捕获自未重构代码,八键 8/8 字节一致;T8 补 `exam.*` 九键 +
  `resume.*` 两键共 39/39,基线捕获自未重构的 HEAD worktree,邮件链键同测回归;
  T7 补 `editing.*` 四键 + `resources.delete_request_parse` + `jd.*` 两键 +
  `criteria.generate_query` + `interview.plan_query`/`candidate_resolve` 等共 51/51,
  基线同样捕获自未重构的 HEAD worktree,端点共用 builder 的键同测;T9 补 13 键
  (`global.context_wrap.generate`/`.stream`、`global.suggestions.messages`、
  `router.intent_classify.prompt`、`kb.document_select.messages`、
  `docs.semantic_split.messages`、`endpoint.papers-parse-intent.query`、
  `exam.special_requirements` 四变体、归一端点 `endpoint.parse-requirements.query`/
  `endpoint.generate-interview-plan.query`)共 64/64——其中纯收编的 context_wrap×2/
  suggestions/intent_classify/kb/docs 与无方案态 noctx、papers-parse-intent **8 键
  迁移前后逐字节不变**(兜底常量=迁移前内联文案);5 个归一键(两 endpoint 键 +
  `exam.special_requirements.context`/`.empty`/`.nobase`)是记录在案的预期差异,
  见 `docs/prompt-inventory.md` endpoint 遗留节"归一三处逐字节差异",不在零 diff 判据内)。
- `scripts/test_mlflow_p2_prompts.py`:AC1(registry 解析 + trace 可见版本)、
  AC3(失联回退不阻断)的真实环境回归入口。
- `scripts/test_mlflow_p3_chat_chain.py`:对话主链(router/chat/fragments)真实环境
  端到端 + **@production 晋升/回滚演练**(第 4 步:注册临时标记版本→晋升→解析到新文案
  →指回旧版→TTL 自然到期秒级生效→删除演练版本;只演 router,chat/fragments 同走
  loader 别名解析,语义一致)。会真实写 registry,但终态 @production 落回
  与 Git 一致的版本,不留漂移。**注意**:脚本内的晋升是 §四 人工纪律的演练等价物,
  仅限自测;正常晋升仍须评估通过后人工执行。
- `scripts/test_mlflow_p4_rag_chain.py`:知识库链(rag 四户头)真实环境端到端 +
  两级回滚演练(别名移动 @ rag.answer、白名单移出 rag);同款写 registry、终态归位。
- `scripts/test_mlflow_p5_interview_chain.py`:面试链(三宿主 + judge)真实环境
  端到端,含 AC2 数据块判据(档位文本=当前规则文件渲染成品、registry 无档位户头)、
  AC4 版本打标(`prompt_version` 随实发字节)与两级回滚演练(别名移动只作用
  interview.analysis 且同版档位不冻结;白名单移出 interview,judge 零网络回退)。
- `scripts/test_mlflow_p6_deepeval_ab.py`:deepeval A/B 真实环境端到端。AC2 红绿闭环
  走真 CLI(注册演练版本模拟 UI 手改 → `--check` 点名退 1 → 一致性测试同场景同判据
  也红 → sync 转绿 → 删演练版本终态回 Git);AC1 钉注入机制(两轮各钉一版本,span 的
  linkedPrompts/tags 各指其版本、注入压过显式别名、钉到已删版本 loader 回退留痕而
  preflight 判红、畸形/未知名注入 UsageError);第 5 步活体两轮 A/B(jd_001 在
  v_base/v_mark 各跑一轮,同 experiment 两份报告 resolved_versions 不同,可用
  `P6_SKIP_LIVE_AB=1` 跳过)。同款写 registry、终态归位。
- `scripts/test_mlflow_p7_editing_resources_chain.py`:编辑/资源链(十宿主)真实环境
  端到端,含 AC2 无第二户头全库复核(生成 query 引导句一户头、端点与链同窗只取
  `jd.generate_query`)、户头恰好判据与新四分组独立回滚演练(别名移动
  @ editing.jd_rewrite;白名单移出 jd,criteria,editing,resources 八宿主零网络
  回退而 interview 不牵连)。同款写 registry、终态归位。
- `scripts/test_mlflow_p8_exam_resume_email_chain.py`:试卷/简历/邮件链真实环境
  端到端,含 AC3 户头恰好七个与 registry 版无技能正文复核、AC2 远程覆盖零取数
  观察(spy)与两级回滚演练(别名移动 @ exam.grade_answer;白名单移出
  exam,resume,email 零网络回退)。同款写 registry、终态归位。
- `scripts/test_mlflow_p9_bypass_sweep_chain.py`:P2 旁路扫尾(六宿主 + 端点归一)
  真实环境端到端,含 AC1 六宿主开启态渲染=事实源(含 context_wrap 双写同字节 1b、
  三端点归一复核 wf1=2a / wf4=2b / wf5=1g)、资产纪律(kb./docs. 户头恰好各一、registry 版含 `{{documents}}`
  槽无候选数据、exam.intent_parse 的 JSON 单括号原样)、trace 六名字可读回,与两级回滚
  演练(别名移动 @ kb.document_select;白名单移出 kb,docs 两宿主零网络回退而本批其余
  四宿主不牵连)。同款写 registry、终态归位。**迁移收口票**:通过后全量白名单十六分组在场。
- `scripts/test_mlflow_p10_full_acceptance_chain.py`:T10 全量验收 + 治理闭环演练
  (Issue #11)真实环境端到端:35 户 @production 盘账、幂等 sync、fragment 改一字→
  sync→晋升→回滚(4.98s,TTL=5s)→trace 版本关联(4/8/4)→反向漂移报警→删版本
  归位,23 项全绿。**直读 registry 必须 `cache_ttl_seconds=0`**(内建 PromptCache
  别名 60s/版本 ∞),**删版本前确认别名不指它**(软删会带走 @production,详见
  §四 T10 节)。同款写 registry、终态归位。
- `tests/test_prompt_consistency.py`:全量 pytest 内置的一致性门(AC2/AC3),与
  `sync_prompts.py --check` 共用 `check_drift`;server 可达时真体检全量户头
  (T8 收口时 19 个;T7 晚于 T8 落地,收口后 29 个;T9 收口 +6 宿主 = 35 个全量),
  红绿机制另有离线镜像用例(不依赖 server)。
- `tests/test_prompt_t10_full_acceptance.py`:T10 验收门(AC1 盘账,常驻全量 pytest)。
  离线账本层:35 户名册、分组账目(合计 35)、16 组白名单串与 `.env.example`/runbook
  逐字符互钉(改名册不同步文档即红);活体审计层(server 不可达整体 skip):
  registry==catalog 无游离户头、每户 @production 可解析且=latest、内容与 Git 同 hash、
  `run_check` 全量 in_sync 基线绿。
