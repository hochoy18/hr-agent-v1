# 切换影响分析:现役 PyPDF2 单引擎 → 许可干净自托管组

> 决策方向(2026-12-16,用户):数据安全优先,PII 零出境,选定许可全干净自托管组:**Docling(MIT)/ RapidOCR(Apache 码+模型)/ pdfplumber·pypdfium2·pypdf(MIT/BSD)/ OCRmyPDF(MPL)**。
> 本文 = 该组与现状(`text_utils.extract_text_content`,audit §1)的深度对比、切换坑清单、投入产出、落点与演进方向。
> 关联:审计 `docs/audit-file-extraction.md`(T 编号)、选型 `docs/research/agent-file-parsing-selection-2026.md`(证据 URL 均在彼处,本文不重复)。
> 状态:影响分析完成;**grilling 已闭环(2026-12-16 三轮,21 项裁决)**——终态设计=`docs/design-file-extraction-v2.md` v2.2 + ADR-0008~0011(app/extraction 仓内模块、首期只切简历线、并存期、票队列见彼文 §10)。本文 §8 残项处置:.doc=先不做(仅简历线 400 措辞收紧)、金标准=30–50 件已批、出境口径=ADR-0011;仍欠两个**事实**:**F1 生产跑数**(SQL 见本文,校准限额真值/触发量)与 **F2 evaluate-auto 外部调用方有无**(解锁 T1-5 鉴权票)。RAG 知识库线选型见 §7(其落点在收口票组之后)。

---

## 0. 组内分工(先把"谁干什么"钉死——这是所有坑的根源认知)

| 件 | 在架构里的角色 | 替代/补强对象 | 不该让它干的活 |
|---|---|---|---|
| **pypdfium2 5.15.2** | **主提取引擎**(最快)+ 扫描页渲染(OCR 前置)+ 每页 chars/images 判定 | PyPDF2 的 extract_text 主路径 | 别当表格引擎;渲染须装 CJK 字体 |
| **pdfplumber 0.11.11** | **第二引擎**:主引擎输出 degraded(碎空格/乱码/空)时重试 + 表格语义 | 现在的"无回退" | 别当默认路径(比 pypdfium2 慢 ~45×) |
| **pypdf 7.4.0** | 元数据/页面图片枚举/结构检查(闸门、魔数、页数上限) | PyPDF2 的非提取职责 | **文本提取职责整体交出**(它仍慢 39.8s 且 CJK 修复不完整) |
| **RapidOCR 3.10.1** | no_text 页的 OCR 引擎(PP-OCRv6 ONNX,模型 Apache) | 无(现状空白) | 不吃 PDF——必须配 pypdfium2 渲染成图 |
| **OCRmyPDF 17.15** | **批处理"补文本层"**:邮件收件箱/存量 backfill,产出带文本层的 PDF 回落主链 | 无 | 在线单文件链路不必过它(延迟翻倍) |
| **Docling 2.159** | **KB 线重层候选**:版面理解 + HybridChunker 确定性分块(其 OCR 默认就是 RapidOCR,体系自洽) | KB 的 LLM 语义切块(可对比后替换) | **不替简历线**——简历 1–3 页无复杂版面,T0 已被轻量组解决,引入它只增加 2–3GB 足迹 |

**组外缺口(必须显式承认)**:
- **.doc 不在组内**:这五个库没有谁能读 OLE2 二进制。组族里唯一解是 **LibreOffice headless(MPL-2.0,同族许可干净)**——要么补进组,要么全线摘除 .doc 声明(Q8)。
- **OFD 不在组内**:纯 Python 无可用解析器(选型 §3.4)→ 业务出现量再走 Go/Java 子进程转换(§6 演进位)。
- **分词/别名匹配不在组内**:技能命中仍是子串判定,RapidOCR 解决的是"字对不对"不是"词同不同"。

## 1. 逐失败模式对比(现状 → 切换后)

| 审计项 | 现状行为 | 切换后 | 负责件 | 残留 |
|---|---|---|---|---|
| T0-1 碎空格误杀 | PyPDF2 逐字插空格→中文技能 False | pypdfium2/pdfplumber 输出干净 + **归一化层仍必做**(几何插空格是全库共性,audit §2.1 已证) | pypdfium2+归一化 | 无(实测可解) |
| T0-2 学历/年限不可考 | 碎空格→正则全 miss | 同上,文本连续后 `_YEARS_CLAIM_RE`/学历词恢复命中 | 同上 | 中文数字仍不可考(设计如此,放行) |
| T2-1 扫描件 | 必 400,无解 | chars==0+images>0 → pypdfium2 渲染(scale≈300/72)→ RapidOCR → 文本回收 | pypdfium2+RapidOCR | CPU ~1.3–1.8s/页(推断,需实测);手写体弱 |
| T2-2 .doc | return "" 但三处谎称支持 | **组本身不解决** → 补 soffice 或摘声明 | (LibreOffice) | 见 §8-Q8 |
| T2-3 GBK/BOM | utf-8 硬读必败 | charset-normalizer(已在 pyproject!)分层:MIME→BOM→utf-8→gb18030 | 归一化层 | 短样本 GBK 误判率 ~12%(chardetng 论文),gb18030 兜底安全 |
| T2-4 PDF 无回退 | 单通道 | 双通道链:pypdfium2→(degraded)→pdfplumber→(no_text)→RapidOCR | 组件编排 | 编排逻辑本身是新 bug 源(§2-P8) |
| T2-5 DOCX 文本框 | docx2txt 丢 `w:txbxContent` | **组不解决**(python-docx 同样不读)→ Docling 的 docx 转换器可读部分场景,或自写 XML 直读 | — | 遗留,列 §6 |
| T2-6 假扩展名 | 按文件名嗅探 | pypdf 魔数/结构检查 + 每页计数,入库前拒收 | pypdf | — |
| T3-1 质量零门槛 | 唯一检查=非空 | 三态闸门 ok/degraded/no_text(每页 chars/images/glyph 曲线计数,原料全在组内) | 组件 meta | 阈值需标定(§5 验收) |
| T1-4 CVE-2025-64512 | pdfminer.six==20251107 钉版 | 升 20260107(pdfplumber 0.11.11 的传递钉) | 依赖升版 | — |
| KB:Dify 无 OCR | 扫描件进不了 Dify KB | 后端预解析 markdown 喂 pipeline(Dify 官方模板自述"PDF not recommended"的正解) | 全组 | — |

## 2. 切换坑清单(P1–P15,按杀伤力排)

**引擎 API 坑(写代码就会踩)**
- **P1 pypdfium2 文本必须用 `page.get_textpage().get_text_bounded()`**——5.0 起 `FPDFText_GetText` 回退 UCS-2,用错 API 中文半角怪字符(官方 changelog 明言);且**无 `get_pixmap`**(那是 PyMuPDF 名),渲染是 `page.render(scale=300/72).to_numpy()`。
- **P2 pypdfium2 渲染丢中文**:PDFium **不内置 CJK 字体**,未嵌字体 PDF 渲染成图会丢字(issue #366,未彻底修)→ Dockerfile 必须 `apt-get install fonts-noto-cjk`,否则 OCR 对着空白图输出空文本——**这是最阴的坑:链路全绿、结果为空**。
- **P3 pypdfium2 线程安全存疑**(issue #303:`get_page` 未证实)→ 组件按"每文档句柄单线程使用"设计,uvicorn 多 worker 下无碍,asyncio 内并发渲染要加锁。
- **P4 pypdf 的 `get_images()` 不存在**(分叉时直接移除)→ 用 `page.images`(2.11+);迁移 PyPDF2 调用点时 grep 全仓 `get_images|extract_text`。
- **P5 RapidOCR 包名已换代**:`rapidocr-onnxruntime` 冻结(2025-01),继任 `rapidocr`(3.10.1);**不内置 PDF 输入**,只吃图像/numpy/bytes;默认模型 PP-OCRv6-small 随 wheel ~26MB(**无首下模型问题,优于 Docling**);onnxruntime 线程数要与 uvicorn worker 数对表(默认吃满核会把批筛饿死)。
- **P6 OCRmyPDF 系统依赖**:ghostscript(+qpdf),apt 各几十 MB;`--ocr-engine rapidocr` 17.14+ 内置;它产出的"补层 PDF"里 OCR 文本仍是 RapidOCR 的结果——**别对同一文件既在线 OCR 又跑 OCRmyPDF**(双重 OCR 打架)。
- **P7 pdfplumber 不是银弹**:其 CJK 空格问题是 pdfminer.six 几何规则(`word_margin`)所致(#896 十年未关),**折叠归一化层一个都不能省**;readthedocs 已 404,以 repo README 为准;pdfplumber.com 是仿冒域。
- **P8 双引擎编排的判定规则要先标定**:"degraded"阈值(CJK 单字空格率/`(cid:`出现/可读字符率)定松了 = 白跑第二引擎(慢 45×),定严了 = 真破损漏网。规则进 §5 验收,不要拍脑袋上线。

**Docling 专属坑(若 KB 线引入)**
- **P9 `OcrAutoOptions` 在 Linux 首选 Nemotron-OCR(需 CUDA)**——CPU 容器里会先探测失败再回退 RapidOCR:显式钉 `ocr_engine=RapidOcrOptions(lang=['ch'])`,别让"自动"决定生产行为。
- **P10 首次运行拉 HF 模型(0.5–0.6GB)在国内网络不可靠** → 镜像预烘模型或 ModelScope 源;且它**带 torch**(standard extras),完整安装估 1.5–2.5GB 磁盘。
- **P11 HybridChunker 默认 tokenizer 是英文 all-MiniLM-L6-v2**,中文 token 计数严重失真 → 必须 `tokenizer="BAAI/bge-m3"` 且与 embedding 模型对齐(官方文档明说);docling-core CJK markdown 序列化仍有 open bug(#1135/#1136)。
- **P12 内存泄漏长尾**(#1311/#2209/#1079):进程内嵌跑 = FastAPI worker 慢性死亡 → 只能 **docling-serve 独立容器 + `document_timeout` 90–120s + 定期重启策略**。

**行为变更坑(代码之外)**
- **P13 换引擎 = 换分数分布**:`resume_content` 变了 → wf3 评分、闸门否决、排序桶全动。HR 看到的候选人结果会漂移——**金标准集(A/B)先行 + 上线公告**是流程义务,不是可选项。
- **P14 存量与新数据双态**:老 `resume_content` 仍是碎空格文本(列表/详情/wf4 读库副本),新旧混排一个界面;是否 backfill = **Q9 未决**,切换方案不能默认它已定。
- **P15 前端能力表漂移在切换后更刺眼**:后端能力已变(扫描可解/.doc 未解),四处白名单常量(HRAgent/KB/SmartInterview)不同步 = 用户对新能力无感、对旧谎言照踩(Q14)。

## 3. 投入产出比

**成本**(估算,人日 ×1.5 缓冲):
| 项 | 量级 |
|---|---|
| L0 止血(折叠+升钉 CVE+消毒) | ~0.5 天 |
| L1 组件(extract v2:双通道+归一化+三态 meta) | 2–3 天,~400–600 LOC + 同量测试 |
| 4 个调用点接线(text_utils 调用方= 简历/KB/试卷/面试)+ 邮件间接受益 | 1–2 天 |
| RapidOCR 在线链(渲染→OCR→失败降级 no_text) | 2–3 天 |
| Dockerfile 增件(fonts-noto-cjk/onnxruntime 构建参数;OCRmyPDF+ghostscript 若做批量) | 0.5 天;**镜像 +150–250MB**(轻量组无 torch) |
| (可选)Docling-serve 独立容器 + KB 分块 A/B | **3–5 天 + 每节点 2–3GB**;不进首期 |
| (可选)soffice .doc sidecar(Gotenberg 或 apt nogui) | 1–2 天 + 镜像 +250–450MB |

**收益**(按 T 编号结算):T0-1/2 消灭(误杀+闸门空转,这是**评分正确性**级收益)、T2-3/4/6 消灭、T2-1 从 0→CPU 可用(尾部覆盖,量待 Q3)、T3-1 从"非空"→三态、T1-4 CVE 关闭、KB/Dify 扫描缺口获得后端解法、**PII 零出境**(你定调的核心诉求,全组模型权重可进内网镜像)。

**ROI 判断**:轻量五件套 = **高**(成本小、命中正在发生的正确性事故);OCRmyPDF = **中**(仅批量/存量场景兑现);Docling = **简历线低 / KB 线中**(它唯一的不可替代品是 HybridChunker+版面,而那是 KB 分块题,与提取题解耦——**建议作为第二个决策票,别和 L1 捆绑上车**,否则首期背上 torch+serve 运维面的全部成本)。

## 4. 对现有系统的影响落点(文件级)

| 触点 | 动作 | 波及线 |
|---|---|---|
| `text_utils.py:318` | 重写为组件 v2(签名加 `→ ExtractResult{text, quality, meta}`;旧函数保留过渡壳或全量迁移) | **五线同时**(全仓唯一出口,审计 §1) |
| `resume_parser_service.py:22-45,59` | 白名单校验保留;死方法 `_extract_from_*` 删除 | 简历 |
| `enhanced_document_service.py:372` | 换用新出口;回滚逻辑不动 | KB |
| `agent_service.py:1026` / `transcription_service.py:168` | 同上被动受益 | 试卷/面试 |
| `resume_prescreen.py` | 折叠逻辑**只放一处**(组件内归一化,闸门不重复折叠);三态 meta 透传"不可考→真未出现"语义升级(OCR 后仍无=可判 False) | 简历 |
| `pyproject.toml` | **成组升版**:pdfplumber→0.11.11、pdfminer.six→20260107(CVE)、pypdfium2→5.15.2、+pypdf/RapidOCR/OCRmyPDF、**摘 chardet==5.2.0(LGPL)**、PyPDF2 退役;钉版纪律照 ADR 惯例 | 全部 |
| DB | 新列 `extraction_quality`(Q7);`resume_content` 新行起为干净文本 | 简历 |
| Dockerfile | `fonts-noto-cjk`(**P2 硬依赖**)+ ghostscript(若 OCRmyPDF) | 部署 |
| 前端 ×4 + 能力清单端点 | Q14 一并收敛 | 全部 |

## 5. 推荐实施顺序(每段自带验收判据)

```
Phase 0(半天):升钉消 CVE + 闸门折叠热修 + 文件名消毒 —— 不等任何设计,即 Q2/Q13
Phase 1(1 周):金标准集先行(调研报告 §7 语料,uploads/ 真实件)→ extract v2 组件(pypdfium2
        →pdfplumber → 归一化 → 三态 meta)→ 四调用点迁移 → 全量测试
Phase 2(1 周):RapidOCR 在线链(渲染→OCR)+ OCRmyPDF 批量脚本(存量/邮件)+ 阈值标定
Phase 3(决策后):.doc(soffice vs 摘除)/ Docling-KB(按 §7.2 R2 的问答集 A/B,先有 R0/R1)
Phase 4:backfill 工具 + 翻案审计清单(Q9)+ 能力清单端点(Q14)+ 死代码清剿(Q15)
```
验收口径统一:Phase 1 起每次改动跑金标准集(技能命中率/学历年限可考率/三态准确率/每页耗时)。

## 6. 后续优化空间与方向(切换不是终点)

1. **结构化抽取捷径**:docling-serve 的 extraction 端点(按 schema 抽字段)可挑战"wf3 反抽候选人字段"现状——LLM 只判语义,字段走确定性抽取;
2. **MinerU 留作热插位**:组件三态接口天然容许"第三引擎";若 Q3 答出 OFD/复杂版面有量,MinerU basic(独立容器)即插,无需再动调用方;
3. **提取任务化**:并入 `docs/plan-resume-screening-line.md` 的批任务化重构(P-1 MinIO+worker)——OCR 的 CPU 峰值(秒级/页)必须离开 HTTP 同步路径,那条计划正好是宿主;
4. **Dify KB 反哺**:后端预解析的 markdown 喂 Knowledge Pipeline,绕开其"无 OCR + PDF not recommended"的官方短板;
5. **DOCX 文本框**(组内唯一未覆盖的 T2-5):自写 `w:txbxContent` 直读 or Docling 转换器,A/B 后择一;
6. **OCR 代际跟踪**:PP-OCRv7 出现时 RapidOCR 包内升级即可(权重同 Apache),组件接口不动;
7. **观测**:提取三态分布/引擎路由命中率进 Langfuse 迁移后的观测面。
8. **简历结构化拆分 + PII 脱敏(L1 之上的两层,不改选型)**:L1 只负责"文件→干净文本+三态",分段/脱敏是独立上层——① **确定性分段**:中文简历节标题模式强(工作经历/项目经历/教育…),在 markdown 输出上正则先行,LLM 只兜底模糊节;② **LLM 按节结构化**:复用 JD 解析三票裁定定的范式(LLMClient 唯一出口 + json_schema 严格 + 重试1次硬失败 + PROMPT 钉版本 + Langfuse),新表 `resume_structured` 走版本链(提取器版本×prompt 版本入 ingest 记录,同 §7.3 三元组教训);③ **PII 双通道**:高威胁面(手机/身份证/邮箱/QQ)走确定性正则脱敏——复活 text_utils 的死码 `mask_sensitive_data` 为独立模块;**脱敏位序建议在"送云 LLM 之前"**,把出境 PII 面从全文缩到"脱敏后经历文本"(与 Q5 同向);人名/地址随结构化 JSON 的字段边界逐字段处置,比全文 NER 简单可靠;④ 分段消费提取质量:degraded/no_text 件不进结构化(防 OCR 碎屑放大成假经历)。

## 7. RAG 知识库线的选型(切块层是另一个题,别和提取捆绑)

**问题分解**:RAG 摄取质量 = 提取层(字符对不对,§1 已由轻量组解决)× **切块层(边界对不对、结构丢没丢)** × 检索对齐层(embedding 与切块 tokenizer/语义空间匹配)。KB 的日常痛点(答非所问、表格碎块、断头引用)九成在后两层,现役实现的三笔硬账:

| 现役缺陷 | 证据 | 影响 |
|---|---|---|
| LLM 语义切块只喂 `content[:10000]` | enhanced_document_service.py:92 | **长文档(制度汇编/SOP 合集)后半部分的结构感知全丢**;且 LLM 切块非确定、有成本、失败面大 |
| chunk metadata 只有 `chunk_size` | :433,:700 | 无来源页/标题路径/表格标记 → 引用定位、上下文重建、HyDE/rerank 全无从谈起 |
| embedding = DashScope `text-embedding-v1`(1536) | embedding_service.py:36-37、config.py:100,151 | ① v1 是通义早期代际,中文检索力大概率弱于现役版(升级=独立评估票);② **KB 分块内容一直在出境到 DashScope**——与本轮"PII 零出境"定调存在既有冲突,需并入 Q5 口径 |

### 7.1 切块层选型(限定许可干净组内,按投入升序)

| 方案 | 许可/引入成本 | 得 | 失 |
|---|---|---|---|
| **A. 确定性结构切块(推荐先做)**:提取出口直接产 **markdown(带标题层级/表格)**,切块改为 markdown/标题感知——LangChain MarkdownTextSplitter(已装)或 semchunk(MIT,HF tokenizers **走 Rust 核,不拉 torch**) | ≈零新增依赖 | 确定性、可测试、无截断、无 LLM 费;标题路径可入 metadata | 表格语义、版面理解不如 Docling |
| **B. Docling HybridChunker(评估票,过 A/B 再决定要不要)** | docling-serve 独立容器 2–3GB(P12 纪律:进程内嵌=内存泄漏自杀) | 版面+表格(TableFormer)+表头跨块重复+`contextualize()`;其 OCR 默认 RapidOCR,与组内体系自洽 | ⚠️ 默认 tokenizer 英文 all-MiniLM → **必须钉多语 tokenizer 且与 embedding 对齐**;CJK 序列化 bug #1135/1136;torch |
| **C. 维持 LLM 切块(现状)** 作为 A/B 的对照臂 | 已在 | 语义连贯性偶优 | 三笔硬账全在;非确定、慢、贵 |

### 7.2 选型路径(评估驱动,不投票)

```
R0(随 Phase 1 组件一起做,零争议):提取出口 markdown 化 + 修 [:10000] 截断 + metadata 补
    {heading_path, page/offset, block_type(table/code/text)} —— 这三项无论最终选谁都是净收益
R1:markdown 感知确定性切块(方案 A)上线,替换 LLM 切块主路径(对照臂保留)
R2:金标准问答集(50–100 问答对,含表格题/跨节题)跑 A(或 B) vs C:
    指标 = 命中@k / MRR / 答案忠实度(可挂 Langfuse,迁移计划现成)
R3:仅当 R2 显示 B 对复杂版面件有显著增益 → Docling-serve 立项(复用 §5 Phase 3 的评估票);
    embedding 代际升级与"是否本地化(bge-m3,MIT,可全内网)"单开一票——它和切块选型解耦
```

**与提取组的关系一句话**:轻量组给 KB 的是"**干净的 markdown + 结构元数据**"(R0),Docling 给的是"**更聪明的切块**"(R3)——先吃前者,后者用检索质量数据说话。

### 7.3 两个 Docling 工程坑展开(P12 / 对齐题;2026-12-16 补,配额已核官方文档)

**embedding 侧标尺(核实后)**:DashScope `text-embedding-v1` 单条输入 **≤2048 token**、批量 **≤10–25 条/请求**(现码已兼容:compatible_embeddings.py:38 `BATCH_SIZE=20`)、1536 维固定;`dimensions` 参数**官方仅 v3/v4 支持**,现封装恒传该参数(compatible_embeddings.py:24,58)在 v1 下能工作=兼容模式容忍——升代时要回头核这一行。⚠️ 现链路**无任何单条长度防线**:>2048 token 的块 → 400 → KB 线全量回滚,一块超限死整件。

**坑一(内存泄漏长尾 → 进程外+重启)——机理**:上游 open issues 一串(#1311/#2209/#4724/#1079),持续转件 RSS 只涨不还(torch CPU 池/模型实例/文档对象图),无已修复版本锚点 → 工程上必须按"**进程会胖死**"设计。放大器=本仓拓扑:KB 转件若进程内嵌进 FastAPI worker,胖死的进程同时载着简历/JD/chat 五条线;多 worker 则每份独立漏。**实施清单**:① docling-serve 独立容器(:5001),backend 只走 HTTP,docling/torch 依赖**不得**进 backend 镜像(防回嵌);② serve 内并发 ≤1–2(单件 RSS×并发 ≤ 内存预算),上传排队,不在请求内同步转 30 页件(并入 plan-resume-screening P-1 worker);③ 回收三层:gunicorn `--max-requests+--max-requests-jitter` 按转件数回收 → docker `--memory` 硬顶+healthcheck+`restart: unless-stopped`(OOM 常规化)→ RSS 斜率告警;④ 超时链:serve 单件 90–120s + 客户端 httpx timeout + 任务 deadline,超时/半死必须走 KB 既有失败回滚语义(:394-403),防半向量化库;⑤ 幂等:重启=会重放同件 → 任务 id+文档 hash 去重,向量 upsert/delete-then-insert;⑥ 模型预烘 `DOCLING_ARTIFACTS_PATH`(运行时 HF 下载=冷启动+断网不可用,伤自托管叙事)。

**坑二(HybridChunker 与 embedding 对齐)——机理**:HybridChunker 把版面块合并/切成 chunk,长度量尺=**你传的 tokenizer**(默认 all-MiniLM-L6-v2,**默认预算即其 256 token**),它不做 embedding,只是"embedding 模型眼中的块长"的代理;`contextualize()` 再给文本加标题路径前缀(前缀也计入模型输入!)。中文双重失真:MiniLM 英文词表覆盖不上汉字 → subword/UNK 计数与 DashScope token、与 bge-m3 token 三个标尺互不相等。**对齐两层**:硬对齐=chunk(contextualize 后)token ≤ 2048−余量(否则 400→全量回滚);软对齐=chunker tokenizer 理想上=embedding 的 tokenizer——云端 v1 拿不到 tokenizer,只能多语 tokenizer 近似+余量,**取不到软对齐本身就是 Q17 本地化(bge-m3)选项的第三个论据**(bge-m3 HF tokenizer 可直接传入,标尺即真值)。**实施清单**:① 显式传 `tokenizer=HFTokenizer(...)+max_tokens`,勿靠默认;新版 API 已换代(须 docling-core 的 tokenizer 包装对象或 `tiktoken:...` 串,老教程直传 transformers tokenizer 失效);② docling-core#119:max_tokens 历史上不被严格强制 → **切完自测每块 token 断言**,不信库自报;③ 预算式:正文目标 400–600 token + 前缀 ≤150 + 余量 ≥20%;④ 存储:`chunk.text` 存原文、contextualize 只进 embedding,heading_path/page/block_type 入 metadata(对齐 §7.2 R0);⑤ **版本三元组钉死**:docling 版本+tokenizer+max_tokens 写进 ingest 记录——换 embedding 模型=重切块+重向量化+重跑问答金标准(三步,不是两步);⑥ A/B 可比性:现役 LLM 切块是字符阈值(1500/200),Docling 是 token 阈值,评测集只测端到端检索(hit@k/MRR),不比切块器自身输出。

## 8. 该组选定后仍开放的五件事(grilling 残面)

| # | 待拍板 | 影响 |
|---|---|---|
| Q8 | .doc:补 LibreOffice(同族 MPL)还是全线摘除声明 | Phase 3 |
| Q3 | 扫描件真实量:决定 RapidOCR 走"在线兜底"还是"仅批量"(在线=同步超时风险进架构) | Phase 2 形态 |
| Q9 | 存量 backfill + 被误杀者翻案审计做不做 | Phase 4 |
| Docling 范围 | 首期只上轻量组、Docling 降为 KB 分块评估票(我的推荐)还是捆绑 | 首期体量翻倍与否 |
| Q14/Q15 | 能力清单端点 + legacy 清剿排期 | 收尾票 |

---

*本文所有版本/许可/issue 编号证据链见 `docs/research/agent-file-parsing-selection-2026.md`;延迟与体积数字凡标"推断"者,Phase 1 实测后回填本文。*
