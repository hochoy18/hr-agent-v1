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
curl -s http://127.0.0.1:5000/healthping                          # → OK
curl -s http://127.0.0.1:5000/api/3.0/mlflow/health              # 服务级(备用口径)
curl -s http://127.0.0.1:5000/api/2.0/mlflow/prompts/search?max_results=1 -H "Accept: application/json"
```

UI:`http://127.0.0.1:5000`(Experiments = trace;Prompts = registry;GenAI 评估入口同在此)。

backend 应用侧自检(需 server 在跑):

```bash
cd backend
.venv/bin/python scripts/test_mlflow_p0.py          # trace/autolog/gateway 链路
.venv/bin/python scripts/test_mlflow_p2_prompts.py  # prompt 解析→trace 可见→失联回退
.venv/bin/python scripts/test_mlflow_p3_chat_chain.py  # 对话主链灰度+晋升/回滚演练(会真实写 registry)
```

## 四、Prompt Registry 工作流(ADR 0001-0003)

**方向永远是 Git → registry 单向同步;registry 里手改内容 = 漂移,禁止。**
事实源:`backend/app/prompts/`(catalog.py 登记名字与兜底常量,fragments.py 等存文案)。

```bash
cd backend
.venv/bin/python scripts/sync_prompts.py --dry-run   # 先看计划
.venv/bin/python scripts/sync_prompts.py             # 幂等同步全量 catalog
.venv/bin/python scripts/sync_prompts.py --names global.system
```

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
MLFLOW_PROMPTS_GROUPS=global,fragments,router,chat,rag   # 分组是启用最小单位;清空白名单=整体回滚
MLFLOW_PROMPTS_ALIAS=production
MLFLOW_PROMPTS_CACHE_TTL_SECONDS=60
```

- 晋升后 ≤TTL 秒生效;**chat agent 子图(langgraph)在构建时刻烘焙 prompt,
  该路径晋升/回滚需重启 backend 进程**才生效(LLMService 主路径无此限制)。
- 紧急回滚三板斧:改别名(秒级,重启后生效于烘焙路径)→ 清空白名单分组
  (新请求立即走兜底常量)→ 重启进程。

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

## 五、排障入口

| 症状 | 第一现场 |
|---|---|
| server 起不来 | `docker compose logs mlflow`;多为 PG 容器没跑 / `mlflow` 库不存在 / 5000 被占 |
| UI 能开但 trace 不落库 | backend `.env` 的 `MLFLOW_ENABLED`、`MLFLOW_TRACKING_URI`;跑 p0 脚本 |
| 日志 `Prompt registry 解析失败,回退兜底常量` | server 挂了或 `@production` 未晋升;`sync_prompts.py --dry-run` + 晋升命令 |
| 日志 `shape/形状不符` | 有人在 UI 直接改了 prompt 内容(漂移)→ 以 Git 为准重跑 sync,再核对别名 |
| 请求偶发挂几分钟随后照常成功 | server 活着但慢,fetch 无超时预算(见第四节注意);查 server 负载/executor,临时关 `MLFLOW_PROMPTS_ENABLED` |
| UI 里 prompt 关联出 Default 实验 | 某次手写脚本没 `set_experiment`(见"实验关联纪律");用 `mlflow.genai.set_prompt_tag` 把 `_mlflow_experiment_ids` 里的 `0` 去掉,脚本补两行 |
| MinIO 403/连接失败 | `docker logs mlflow-minio`;bucket 没了就重跑 `docker compose up minio-init` |
| PG 迁移/元数据问题 | `docker exec -it pg16_vector psql -U pghr -d mlflow`(表前缀 `prompts`/`logged_models`/`trace*`) |
| 本机 curl :5000 返回 AirPlay 页面 | 用了 `0.0.0.0` 语义的探测;固定用 `http://127.0.0.1:5000` |
| gateway 调用 404 | `GATEWAY_BASE_URL` 应为 `http://127.0.0.1:5000/gateway/mlflow/v1`;回退直连=注释该行重启 |

## 六、判据工具

- `scripts/prompt_render_diff.py`:迁移前后渲染对照。判据=**白名单关闭态**全部键
  字节不变(T2 `global.system` 14 键;T3 补 `router.react_decision.*` 双键后 16/16)。
- `scripts/test_mlflow_p2_prompts.py`:AC1(registry 解析 + trace 可见版本)、
  AC3(失联回退不阻断)的真实环境回归入口。
- `scripts/test_mlflow_p3_chat_chain.py`:对话主链(router/chat/fragments)真实环境
  端到端 + **@production 晋升/回滚演练**(第 4 步:注册临时标记版本→晋升→解析到新文案
  →指回旧版→TTL 自然到期秒级生效→删除演练版本;只演 router,chat/fragments 同走
  loader 别名解析,语义一致)。会真实写 registry,但终态 @production 落回
  与 Git 一致的版本,不留漂移。**注意**:脚本内的晋升是 §四 人工纪律的演练等价物,
  仅限自测;正常晋升仍须评估通过后人工执行。
