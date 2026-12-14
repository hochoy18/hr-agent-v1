# LLM chat 出口唯一化:新建 LLMClient,LLMService 冻结,LangChain chat 封装退场

Status: accepted(2026-12-14)

仓内三套调用栈并行:`LLMService`(裸 openai SDK,19 个调用点,其中 `enhanced_document_service.py:98`、`kb_selection_service.py:87` 两处穿透封装直捣 `llm_service.client`)、LangChain 模型对象(`agent/llm.py` 两单例 + `rag_service` 三实例)、`DifyService`。`llm_service.py:11` 的"移除了LangChain导入以避免兼容性问题"是历史踩坑的疤。JD 解析统一(票 #38)需要 json_schema strict、`enable_thinking=false` 透传、显式参数、类型化异常与统一埋点——在 LLMService 现有方法上做,等于把 19+2 个调用点全部暴露在改造风险下,违背"本次改动影响面最小"的约束。我们决定:新建 `app/services/llm/client.py`(LLMClient,仅 `complete`/`complete_json` 两法:temperature/max_tokens 必传无隐式默认;`extra` 直落 extra_body;异常单点收敛为 LLMTimeout/LLMRateLimited/LLMUnavailable/LLMRefused/LLMShapeError;`traced_generation` 埋点内置;无身份注入,system 由调用方装配——ADR 0002 的三级解析留在治理层)。LLMService 冻结不再加方法,本 ADR 写明终态:chat 族四方法调用点归零、方法随之删;**无迁移时间表,规则="动到才迁"**。收缩机制=收缩性白名单钉测(`tests/llm_call_whitelist.json` 三组存量 chat_raw/langchain_chat/dify,file:line 级对账、只许减不许增;白名单外新增裸 SDK/ChatOpenAI 引用一律红)。chat 族 `chat.completions.create` 终态全仓唯一出口=`client.py`(见 CONTEXT.md「出口」)。

## Considered Options

- **单栈 LangChain(存量全数改 ChatOpenAI)**:调用点归一了库,但要付出三道 spike(qwen `enable_thinking`/json_schema 经 langchain-openai 的透传形状、system 三级解析搬迁、DashScope 流式 usage 终止块被库吞),且推翻 `llm_service.py:11` 的历史撤栈决定;payload 黑盒与"须证明 wire 上是什么"的评测需求直接冲突。被否。
- **接口 Protocol、双实现(图内 langchain/图外 SDK)**:调用方只见一个接口,底下两套异常与埋点语义要各自对齐;多一层抽象换不来出口收敛。被否。
- **就地改造 LLMService(加结构化方法)**:19 个存量调用点全暴露在风险下,违背最小影响面;被否——LLMService 只冻结,不孵化。

## Consequences

- 退场边界只圈 **chat 调用封装**:`create_agent`+`ToolStrategy`(routing_agent.py:82)、`ChatOpenAI`(agent/llm.py、chat_agent.py:42)列入待迁清单,动到才迁;langchain 的**库适配器**用途(PGVector/Document/Embeddings 接口,rag_service 整块)豁免——那是适配,不是调用抽象。不写明这条边界,下个工程师会去"顺手统一"RAG 栈。
- 过渡期三栈并存是**故意状态**,白名单钉测保证方向;embedding 族(llm_service 的 httpx + `compatible_embeddings` 同步 SDK)不在最小面,另票再收。
- token-plan 直连是公司约束(承接 ADR-0005);LLMSpec 端点解析单一来源,票 #38 的 parse 固定绕网关直连。
