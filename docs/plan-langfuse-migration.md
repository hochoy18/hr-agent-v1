# Langfuse 迁移开工纪要

> 决策依据:`docs/adr/0004-langfuse-replaces-mlflow.md`(及 0001/0002 的 Amended 注记)。
> 本文是执行面:API 映射、配置映射、三个 PR 切片与验收门、资产清单、已知坑。
> **纪律**:Langfuse SDK 3→5 为破坏式重写,下表方法名凡标 ⚠️ 者,动码当天以当期官方文档复核,勿凭本文或 changelog 旧例实现。

## 0. 环境准备(PR-1 前半天)

- [ ] Langfuse Cloud 建 project(选区:EU/US/JP 按就近),单 project 方案(ADR-0004)
- [ ] 生成 API key pair,写入 `backend/.env`(不入库);`LANGFUSE_BASE_URL` 与 SDK 环境变量对齐
- [ ] 项目设置 retention = 90 天
- [ ] `pip install -U langfuse`(钉最新 v5,进 requirements/pyproject)

## 1. API 映射表

| 现状(MLflow 3.18) | Langfuse v5 对应 | 备注 |
|---|---|---|
| `mlflow.langchain.autolog()` | `from langfuse.langchain import CallbackHandler` + `config={"callbacks":[handler]}` | 无进程级 autolog,显式接线;t 链加全 invoke 点覆盖断言 |
| session/user/tags 绑定(`update_current_trace`) | `config.metadata={"langfuse_session_id","langfuse_user_id","langfuse_tags"}` 或 `propagate_attributes(...)` | |
| `mlflow.start_span(name, span_type=…)` | `client.start_as_current_span(name, as_type=…)` ⚠️ | SpanType→observation type:RETRIEVER→`retriever`、RERANKER→`retriever`+meta(⚠️无独立 reranker 类型,核实)、EMBEDDING→`embedding`、WORKFLOW→`span`、LLM 出口用 `generation` |
| `span.set_inputs/set_outputs` | `span.update(input=…, output=…)` ⚠️ | `_clip` 截断逻辑与 2000 上限原样保留 |
| `mlflow.chat.tokenUsage` 属性 | generation 的 `usage_details={"input","output","total"}` ⚠️ | 顺带获得成本核算 |
| `mlflow.flush_trace_async_logging()` | `langfuse.flush()` | 脚本短进程必须调 |
| `mlflow.genai.load_prompt("prompts:/n@ref", link_to_model=True, cache_ttl_seconds=0)` | `client.get_prompt(name, version=N 或 label=s, cache_ttl_seconds=0)` | **`cache_ttl_seconds=0` 必传**:SDK 默认 60s SWR 缓存,自建 TTL 仍是唯一权威 |
| linkedPrompts 补记(3 个内部 API hack) | 原生 prompt↔trace 链接(`get_prompt` 返回对象携带于 trace)⚠️ 用法核实 | **删 hack**,`_link_prompt_to_active_trace` 整体移除 |
| `genai.register_prompt` + `set_prompt_alias` | `create_prompt(name, prompt, labels=[...], config=…)`;**版本不可指定**,系统自增 | 晋升/回滚:`update_prompt(name, version, new_labels=["production"])`(移标即换版,自动失效本地缓存;删 label 走 REST) |
| `genai.search_prompts` | project 内列表 API ⚠️ | sync `--check` 漂移判定重做 |
| 评估实验 `{name}-deepeval` + `start_run/log_metrics/log_table` | `environment="evaluation"` + datasets/dataset run + per-item scores ⚠️ | 本地报告 JSON 仍是真源;镜像失败记 `mirror_error` 不拦门禁 |
| 裸 httpx 直连(LLMService/Dify/embedding) | 不变——本来就手工包 span,换门面实现 | 不需要 `langfuse.openai` 包装 |

## 2. 配置键映射

| 现键 | 新键 | 说明 |
|---|---|---|
| `MLFLOW_ENABLED` | `LANGFUSE_ENABLED` | no-op 降级语义不变 |
| `MLFLOW_TRACKING_URI` | `LANGFUSE_BASE_URL` + `LANGFUSE_PUBLIC_KEY` + `LANGFUSE_SECRET_KEY` | SDK 自读环境变量,config.py 只做校验与呈现 |
| `MLFLOW_EXPERIMENT_NAME` | `LANGFUSE_ENVIRONMENT`(默认 development) | trace name 改用业务链路名(`chat-response`/`rag-ask`/`jd-generate`…) |
| `MLFLOW_PROMPTS_ENABLED` | `LANGFUSE_PROMPTS_ENABLED` | |
| `MLFLOW_PROMPTS_GROUPS` | `LANGFUSE_PROMPTS_GROUPS` | 值不变(16 分组) |
| `MLFLOW_PROMPTS_ALIAS` | `LANGFUSE_PROMPTS_LABEL` | 默认 `production`(label 字符集 `[a-z0-9_.-]` ≤36,合法) |
| `MLFLOW_PROMPTS_CACHE_TTL_SECONDS` | 同名换前缀 | 语义不变:进程内 TTL,唯一权威 |

## 3. PR 切片

### PR-1 · trace 面(≈2d)

- `app/core/observability.py`:内部整体换 Langfuse,**门面签名不动**(`is_enabled/init_observability/set_trace_context/traced_span/set_span_outputs/set_span_attributes/trace_embedding/trace_dify_sync/trace_dify_stream`);新增 `tracing_config(session_id, user, tags) -> dict` 助手,统一产出 callbacks+metadata
- 接线点:app/agent `routing_agent.py`、`bridge.py`(3 处)、`nodes/chat_agent.py`(2 处)、`nodes/skill.py`;`services/rag_service.py`(5 处 runnable);`main.py` lifespan
- **脱敏钩子**:client 构造挂 `mask_otel_spans`(手机/身份证/邮箱正则打码;metadata 属性是 JSON 编码需 loads/dumps 往返 ⚠️);**全异常返回"不改"**——钩子出错=整批 trace 丢弃;配哨兵单测
- 过渡件:registry 还在 MLflow,trace 的 metadata 从本片起记 `prompt.name/version/source`,保证 PR-2 前后版本可追溯不断档
- 测试/脚本:trace 侧 mock 重定向 + 新哨兵;p0/p1 + 链脚本的 trace 断言换 Langfuse 查询(REST/CLI ⚠️)
- **门**:chat/rag/jd 三链 live 出 trace,session 聚合、user、tags、environment、mask 全对;全 invoke 点带 handler 的静态断言绿;拉回 trace 按官方 best-practices 自审一轮(skill 纪律)
- 回退:revert 单 PR;MLflow trace 开关保留至 PR-3 才拆

### PR-2 · registry 面(≈1.5d)

- `loader.py`:换 `_ensure_tracking_uri`/`_fetch_from_registry`/`_link_prompt_to_active_trace` 三边界(后者删除,改原生链接+metadata 双轨);三级解析/TTL/守卫/钉注入逻辑不动;`PROMPT=name@2`→version、`name@production`→label
- `sync.py` + `scripts/sync_prompts.py`:`create_prompt`(labels 含 `synced-from-git`,版本不可指定)与 `--promote/--check` 重设计;名字形状校验补上
- config 键按 §2 换;`test_prompt_loader/sync/consistency`、t1/t2/t5/t9 mock 目标重定向;registry 面断言的链脚本切换
- 一次性:35 prompt 灌入 → 按 catalog 兜底常量核对渲染 diff → UI 打 production label(首轮可 sync 后全量晋升,此后逐票)
- **门**:registry/cache/fallback 三态在 trace 可见;钉注入单例 A/B 出双版本证据;`--check` 漂移零;业务回归绿

### PR-3 · 评估镜像 + 净退场(≈2.5–3d,含文档)

- `dify_deepeval/dify_eval_env.py`:`init_eval_mlflow/eval_trace/flush` 换 Langfuse(`environment="evaluation"`);经 shim 消费的 jd_parse / jd_generate_query 两套件**只改 shim,不动测试本体**
- datasets 初建:`jd-generate-query`、`jd-parse`、`dify-deepeval`;item={input, expected_output, metadata=category/tags};run 名 `<suite>-<label>-<UTC>`;四线 scores(含 `arena_winner` CATEGORICAL);旧版 A/B 数据挂同 item trace 的 metadata;镜像尽力而为(失败不拦门禁,与 Q7=B 一致)
- p 脚本全量改名转写 `test_langfuse_p0–p10`(1:1 保形,收敛另立 Issue);t 链收尾
- 拆净:requirements 去 mlflow、config 去 `MLFLOW_*`、`runbook-mlflow.md` **git mv** → `runbook-langfuse.md` 重写、README×2 + prompt-inventory 措辞、ADR 注记复核
- 观察期:MLflow 容器转只读保留两周 → 下线
- **门**:jd_generate 全量四线跑分,JSON 与 Langfuse 镜像逐指标一致;`grep -ri mlflow backend/` 仅剩历史报告;全量测试绿

## 4. 已知坑(实现时必须钉)

1. **mask 钩子异常 = 整批导出静默丢弃** → 防御式实现 + 哨兵测试(丢 trace 的表现和"没接上"一样,别让它静默)。
2. **callbacks 漏传 = 断链无报错** → `tracing_config()` 单点产出 + 静态断言扫 invoke 点;新增调用点靠断言拦。
3. **SDK 缓存双层 stale** → `get_prompt` 必须传 `cache_ttl_seconds=0`;单测钉住(仿现有 MLflow 旁路测试)。
4. **`create_prompt` 不能指定版本号** → sync 幂等判据从"内容 hash 相同跳过"改为"最新版本内容比对";旧 MLflow 版本号与 Langfuse 自增号**不互通**,A/B 证据里版本以 Langfuse 为准。
5. **v5 接口名与旧教程混杂** → 首日用 `get_client()` 打印版本+冒烟一条 trace 定锚;文档一律取 `.md` 端点最新页。

## 5. 规模

≈ **6.5–7 人日**(PR-1 2d / PR-2 1.5d / PR-3 2.5–3d,环境准备 0.5d 已含)。历史 MLflow traces 不迁移(A/B 证据在 git 报告,审计链无损)。
