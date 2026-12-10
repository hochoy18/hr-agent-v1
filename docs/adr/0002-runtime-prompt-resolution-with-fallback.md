# 运行时 prompt 解析:registry-first + 兜底常量 + 分组白名单

> **Amended by ADR-0004(2026-12-10)**:registry 实现体由 `mlflow.genai` 换为 Langfuse SDK(`load_prompt(link_to_model=True)` → `get_prompt(cache_ttl_seconds=0)` + 原生 prompt↔trace 链接;`MLFLOW_*` 配置键 → `LANGFUSE_*`)。三级解析、分组白名单、回退不阻断、与 trace 开关解耦的语义全部原样平移。

prompt 加载位于请求路径上,是硬依赖——这与既有 MLflow trace"尽力而为、失败即 no-op"的纪律性质不同。我们决定:运行时 `load_prompt(name, alias="production", cache_ttl_seconds=60)`,解析顺序为 registry → 进程内 TTL 缓存 → 代码内置兜底常量,回退时打 WARNING、绝不阻断业务;启用粒度按**分组**白名单(`MLFLOW_PROMPTS_GROUPS=global,router,rag…`),并提供独立的 `MLFLOW_PROMPTS_ENABLED` 开关,与 trace 的 `MLFLOW_ENABLED` 解耦。

## Considered Options

- **部署时快照**(sync 同时把模板写成本地文件,运行时零网络依赖):放弃——`link_to_model` 的 prompt 版本↔trace 关联是本次迁移的核心收益,快照模式要手工补。
- **shadow 双跑**(registry 与代码各渲染一次,先用代码值):常态化会让每次 LLM 调用成本翻倍;高风险分组改用一次性人工 diff 验证。
- **无回退硬失败**:违反项目"基础设施故障不阻断业务"的既有纪律。

## Consequences

- 同一文本会同时存在于 registry 与代码兜底常量两处;这不是双事实源——代码常量被明确定位为事实源的镜像,由一致性测试保证不漂。
- 配置键相对早期讨论的 `MLFLOW_PROMPTS_CHAINS` 更名为 `MLFLOW_PROMPTS_GROUPS`,与术语表"分组"对齐("链路"在 `config.py` 已用于网关传输语义)。
- MLflow server 继续由仓外 compose 部署(PostgreSQL backend store + MinIO artifacts,`127.0.0.1:5000`),仓库只维护 runbook 文档;registry 要求 server 形态后端,当前部署满足。
