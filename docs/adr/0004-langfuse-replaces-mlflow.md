# Langfuse 取代 MLflow 承担可观测、Prompt 注册表与评估证据镜像

MLflow genai registry 过嫩(3.18):`linkedPrompts` 靠 3 个内部 API 打补丁维持;会话聚合、prompt 版本↔trace 分组、评估数据集与标注闭环都是 Langfuse 原生而 MLflow 侧需自研拼装。我们决定:观测域整体迁移 Langfuse(**Cloud 部署,Python SDK v5**,与仓内 `langchain-core==1.1.0` 兼容),**分面切换 trace → registry → 评估镜像,不做双写**,facade 签名不动、git 事实源与 DeepEval 引擎均不变。动机四项全取:prompt 运营面、会话级可观测、评估工作流、技术栈成熟度。

## Considered Options

- **自托管 compose**:7 服务(web/worker/AI Gateway/ClickHouse/MinIO/Redis/Postgres)、最低 4C/16G/100G,比 MLflow 单容器重一个量级;演示项目选 Cloud+脱敏前置替代(见 Consequences)。日后回退自托管是纯部署变更,不触代码。
- **留在 MLflow 补齐**:内部 API hack(`SimpleNamespace` 补记 linkedPrompts)要长期跟版本;被否。
- **provider toggle 双跑**:`OBSERVABILITY_PROVIDER=mlflow|langfuse` 双实现共存。接缝已全部收敛在门面,单 PR git revert 即回滚,双写的对账成本白付;被否。
- **评估升 Langfuse datasets 为真源**:与门禁哲学"未验证绝不冒充绿灯"冲突——平台失联会使判定不可用;被否,本地报告 JSON 仍是真源,Langfuse 只做镜像。

## Consequences

- **PII 边界**:Cloud 切换后简历原文离开自有基础设施,故**脱敏与迁移同批交付**:facade 挂 `mask_otel_spans`(手机/身份证/邮箱打码),真实简历数据接入以脱敏上线为前置门禁;project retention 设 **90 天**。术语表已立"脱敏"条目(与"截断"分属两事,2000 字符 clip 不构成脱敏)。
- **masking 故障模式是静默丢数据**:钩子抛异常或返回非法结构 → 平台**丢弃整个导出批次**。mask 函数必须任何异常都返回"不改",并配哨兵测试——与"不冒充绿灯"同族纪律。
- **没有 autolog**:Langfuse 的 LangChain 集成是显式 `config={"callbacks":[handler]}`,散点 invoke 漏传即断链且无报错。observability 收口 `tracing_config()` 助手统一产出 config,t 链加"全调用点带 handler"的静态断言。
- **prompt 版本关联换轨**:`link_to_model`/`linkedPrompts` → Langfuse 原生 prompt↔trace 链接;`MLFLOW_PROMPTS_ALIAS` 的 @production 别名 → prompt **label**(`update_prompt(new_labels=…)` 移标即晋升/回滚),人工 UI 操作的纪律不变(ADR-0001)。
- **缓存姿势平移**:SDK `get_prompt` 内置缓存默认 60s stale-while-revalidate,loader 自建 TTL 仍是唯一权威,调用须传 `cache_ttl_seconds=0` 旁路——与现在喂 MLflow 的同款防双层 stale 窗口。
- **钉注入语法不变**:`PROMPT=name@ref`,纯数字 ref → Langfuse version,否则 → label;`ResolvedPrompt.pinned` 与 preflight 判红语义原样。
- **命名保留**:`jd.generate_query` 等 35 个点分名实测服务端合法(Langfuse 文档未明文,出自校验源码),不改名;分组分析靠 tags(prompt_group 首段即 tag)。sync 增补名字形状校验(禁 `|`、HTML 样式、首尾 `/`、保留名 `new/metrics/prompt-detail`)。
- **边界延续**:Dify 引擎内部不接 Langfuse 插件,与 ADR-0003"影子 prompt 不收编"同一哲学;要破例须显式破例。
- **净退场判据**:`requirements.txt` 无 mlflow、config 无 `MLFLOW_*`、`runbook-mlflow.md` git mv 改名为 `runbook-langfuse.md` 并重写、ADR-0001/0002 加 Amended 注记。历史 MLflow traces 不迁移,容器只读两周后下线。
- **版本churn**:SDK 3→5 是 OTel 化破坏式重写,依赖钉最新、升级按当期官方文档重验(执行纪律,勿从 changelog 旧例实现)。
