# Dify 调用切 streaming,重试上移 backend(批量队尾/单份内联)

Status: accepted(2026-12-12)

2026-12-10 简历评价 504 事故:Dify tongyi 节点(`token-plan.cn-beijing.maas.aliyuncs.com`)流式响应中途中流,首次尝试卡到 5m40s 才失败,插件层自动重试使工作流 6m48s 才完成——而 backend 的 blocking 调用(`dify_service.call_workflow_sync`,`timeout=120.0`)在第 2 分钟就已放弃,重试结果无人接收、token 双烧。本质是三层超时预算不对齐,且 blocking 模式让整段执行期连接零字节,代理与网关随时会掐。我们决定:`call_workflow_sync` **内部**改为 `/chat-messages` `response_mode=streaming`+事件拼装,**接口契约不变**(仍返回同形状 dict),评价/考试/JD/HR 端点四类调用点全体受益;重试从 Dify 插件层上移到 backend——批量筛选走**队尾重试**(失败份入重试队列,其余文件跑完每份补一轮,天然退避间隔贴合本次"隔约 1 分钟重跑即成功"的瞬时故障形态),非批量入口(邮件自动评价等)保留内联重试一次;Dify 控制台关闭节点自动重试。预算:单次=事件间隔 60s + 整体 90s 双层守卫,单份首试 P99≤3min,批量≤20 份。

## Considered Options

- **只放宽 blocking 超时(120s→7min+)**:改动最小,但 5 分钟零字节静默期照样被代理/nginx 空闲断开掐,且掩盖模型侧卡流根因;被否。
- **拆独立 workflow app 走 `/workflows/run`**:节点级进度事件更清晰,但要迁 app/API key/工作流本体,改动面远超消灭 504 所需;真需要逐节点进度时再议。
- **保留插件层重试、backend 预算覆盖首试+重试全时长**:重试对 backend 不可见、结果接不住、双份计费无感知;重试必须发生在接得住结果的那一层。被否。
- **内联+队尾叠加重试**:单份最多 3 次尝试,成功率最高但 token 消耗与批内排队时长都上去,重试语义复杂化;被否,策略按场景二选一。
- **批任务异步化(队列+轮询)**:批量≤20 份、单份 P99≤3min 的目标下 streaming 已达标;批量规模上去再开票。
- **dev 切本地 orb 栈直连**:`DIFY_BASE_URL` 回 `http://nginx.docker.orb.local/v1` 被否,选公网域名+`NO_PROXY` 去代理——Dify 栈不在开发机,且预发/生产同形态。

## Consequences

- **回归面大**:`call_workflow_sync` 有 6+ 调用点(`exam_service.py` 出题/判题、`agent/chains/resources.py`、`api/v1/endpoints/hr_workflows.py`、`resume_evaluation_service.py`),事件拼装的返回体必须与 blocking 形状兼容(`answer`/`data.answer` 是 `_parse_ai_response` 等的消费面),四类链都要过。
- **单次预算反而收紧**(120s→90s):靠队尾/内联重试补成功率。数值语义是"单次尝试",不是"含重试墙钟"——含重试的单份墙钟在队尾重试下不再设上限,SLA 口径改为批维度(整批完成时间,实施前用 Dify 成功 run 时长分布回填具体值)。
- **NO_PROXY 是进程环境层**,不在 httpx 代码里;开发/部署 runbook 不写清就会在下个人机器上复发"静默走代理"。
- **`token-plan` 专属 endpoint 是公司约束动不了**:模型侧可动面只剩 Dify 控制台(思考模式/max_tokens/输入数据块体积),根因排查一票依赖平台日志,backend 优化不能替代它。
- **观测关联随 streaming 白送**:拿到 `message_id` 后写进 Langfuse trace,Dify 侧 `req_id`(如 `944af3089e`)对不上的问题消除;时长分布数据反哺预算数值。
- **范围外的明确不做**:失败份前端"只重试失败"入口、错误文案收敛(现在仍透传"504: Dify API请求超时")、超时值出 settings 之前的写死 120.0/60.0 全链治理。
- **边界延续**:Dify 引擎内部不接 Langfuse、节点 prompt 不做影子收编(ADR-0003/0004 哲学),本 ADR 不触碰。
- 已知口径漂移顺手记:`resume_evaluation_service.py:538` 传 `workflow_type=3`,注释与 docstring 写"类型2=简历评价",以代码为准,改注释不改路由。
