# 文件提取独立成 app/extraction 仓内模块(非微服务、非就地改造)

Status: accepted(2026-12-16)

五条线共用 `text_utils.extract_text_content`(backend/app/utils/text_utils.py:318),类型判定散落 4 张表(file_utils.py:40、enhanced_document_service.py:761、transcription_service.py:23、document_service.py:282),私有提取器散落 3 个 service(含 4 个零调用死方法与 1 个返回占位符假内容的 legacy 提取器)。经两轮形态改向(进程内组件 → extract-svc 微服务 → 收回来),终裁:**仓内独立模块**,新建 `app/extraction/` 顶层能力层包,与 app/utils、app/models 平级。收口的三个动机(涉及点多要好扩展、调用入口收口、散落实现归一)由包边界+引擎注册表全额满足;网络服务层只有成本(新部署单元、multipart 传递、内部鉴权、错误映射层)没有当期收益,其唯一净值(重引擎内存隔离)下放为**单个引擎槽的形态选择**,不需要整个提取层跨进程。包硬纪律:只依赖 stdlib+三方、**不 import `app.*`**、不碰 DB、配置经参数注入——这保证"将来若真要容器化=只加 app 壳,不拆骨"。包内 = 魔数类型嗅探 → 引擎注册表(Protocol:`can_handle`/`extract`)→ config 声明式引擎链 → 文本规整 → 三态质量;引入新能力(Docling/soffice/表格)= 注册 1 个引擎文件 + config 1 行,调用方零改动;契约 dataclass 带 `schema_version` 与 `blocks?`(结构输出预留)。

## Considered Options

- **extract-svc 独立容器服务**(本会话曾完整起草):capabilities 端点、P12(Docling 内存长尾)隔离、独立扩缩是真收益,但为五条线还没换心脏就预支部署单元/鉴权/客户端封装/序列化整栈。被否——隔离价值由"重引擎槽默认 sidecar 形态"承接,平移后路由由包纯度纪律保留。
- **就地改造 text_utils**:收口对象横跨 utils/services/agent 三层,能力层内核与杂物 utils 同文件,死 import/死配置(T4-2)会长回来。被否。
- **app/services/extraction/**:让 utils 与 agent/chains 反向 import 业务目录,层次颠倒。被否。

## Consequences

- **并存纪律**:首期只切简历线(见 ADR-0009);KB/试卷/面试的 import 链中不得出现 `app.extraction`,配负回归断言,防止后人"顺手接线"。
- 引擎的进程位置是**引擎级决定**而非架构级:轻引擎(pdfplumber/pypdfium2/rapidocr-onnx)进程内;Docling 若引入,默认推荐 `engines/docling.py` = httpx 薄客户端指向 docling-serve sidecar,**torch 不得进 backend 镜像**(验收含 grep)。
- 契约版本纪律不因没有网络边界而放松:`schema_version`+`engine_versions` 随提取结果入 DB(见 ADR-0009 的 3 列)。
