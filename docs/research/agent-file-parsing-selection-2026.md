# Agent 文件解析方案调研与选型分析(2026-12)

> 调研时间:2026-12-16;方法:五路并行代理,全部取自一手来源(GitHub API / PyPI JSON / 官方文档当日抓取),版本号与发布日期均为当日实时值。
> 目的:为 `docs/audit-file-extraction.md` 的 T0–T2 问题提供提取引擎的选型依据;输出喂给 grilling 会话的 **Q4(OCR/版面路线)**、**Q5(PII 出境)**、并影响 **Q1(终态形态)**。
> 状态:**五路调研全部回稿,文档完稿**(§1 需求画像 / §2 矩阵 / §3 自托管方案卡 / §4 云端层 / §5 分层推荐 / §6 风险台账 / §7 实测清单 / §8 grilling 衔接)。
> 本文档是调研结论,不是已批准方案——拍板仍走 grilling 流程。

---

## 1. 需求画像(选型评分轴,全部来自本仓实证)

| 轴 | 事实 | 证据 |
|---|---|---|
| 真实痛点 | 中文 PDF 文本层碎空格 → 闸门误杀(宁不误杀被违反) | 审计 §2.1 实测 |
| 格式面 | PDF(数字层/扫描/转曲/WPS 畸形字体)、DOCX、TXT 编码(GBK)、.doc(全线谎称支持)、OFD(国企,量待确认) | 审计 T2-2/3/6、§2.2 |
| 吞吐 | 批筛 ≤20 份/次、邮件轮询增量——**低 QPS,延迟容忍分钟级,正确性优先** | agent.py:102、email_scheduler |
| 部署 | Docker `python:3.11-slim`,现无 ML 栈/torch/字体/LibreOffice;CPU-only;compose 只编排 pgvector | backend/Dockerfile:2,13-19、pyproject |
| 许可红线 | 商用闭源 SaaS;后端服务代码不开源 | 项目性质 |
| PII | 简历含姓名/电话;现有 Dify/DashScope 云依赖(合规基线待 Q5 拍板) | audit §3.1 |
| 质量闸门 | 需要 ok/degraded/no_text 三态与扫描件判定(审计 T3-1) | Q7 |

## 2. 候选总评分矩阵

| 候选 | 许可(2026-12) | torch | CPU 简历实测口径 | 中文 OCR | OFD | .doc | 形态 | 一票否决项 |
|---|---|---|---|---|---|---|---|---|
| **PyPDF2(现役)** | BSD | 无 | — | 差(碎空格实证) | ✗ | ✗ | 库 | **2022-12 起永久冻结,必须迁走** |
| **pypdf 7.4.0** | BSD-3 | 无 | 中(39.8s/15篇 ①) | 中(5.0 起 UniGB-UTF16 CMap;6.21.2 修) | ✗ | ✗ | 库 | — |
| **pypdfium2 5.15.2** | Apache/BSD(PDFium) | 无 | **最快**(3.1s/15篇 ①) | 文本层好;渲染丢无嵌字体中文(issue #366→装 fonts-noto-cjk) | ✗ | ✗ | 库 | — |
| **pdfplumber 0.11.11** | MIT | 无 | 慢(138.8s/15篇 ①) | 实测最干净(审计 §2.1) | ✗ | ✗ | 库 | — |
| **pdfminer.six 20260107** | MIT | 无 | 慢 | 底层引擎;**本仓钉 20251107 带 CVE-2025-64512** | ✗ | ✗ | 库 | 升版即消险 |
| **RapidOCR 3.10.1** | **Apache(码+模型全 Apache)** | 无(onnxruntime) | ~1.3–1.8s/页(推断 ②) | PP-OCRv6-small ONNX,第一梯队 | ✗ | ✗ | 库 | — |
| **OCRmyPDF 17.15.1** | MPL-2.0 | 无 | 批处理 | 17.14 起 `--ocr-engine rapidocr` | ✗ | ✗ | CLI/库 | — |
| **LibreOffice headless** | MPL-2.0 | n/a | soffice 冷启 1–3s | n/a | n/a | **✓(唯一可靠 .doc 路)** | 外部件 | 并发须独立 profile |
| **MinerU 4.4.6** | Apache-2.0+附加条款(标注义务;MAU>1亿 或 月收入>2000万美元另购) | **basic 档无** | flash/basic 档 CPU 可行(秒级/页,推断 ②) | PP-OCRv6 原生管线,OmniDocBench 86.2 | **✓** | ✓(原生 DOC) | api-server/SDK/CLI | 4.x API 换血快 |
| **Docling 2.159.0** | **MIT(最干净)** | 有(standard) | 文本层页亚秒~秒;OCR 1–3s/页(社区量级 ②) | RapidOCR/PP-OCRv6(同系) | ✗ | ✓(靠 soffice) | docling-serve | 内存泄漏长尾 issue |
| **marker 2.2.1** | 代码 Apache;**权重 modified OpenRAIL-M:营收/融资>$5M 需付费** | 2.2.1 已移除 | CPU fast 23.6 pg/s | Surya 2.5 VLM;**CJK 断行合并 bug PR#1177 未修** | ? | ✓ | 库/HTTP | 权重门槛看公司规模 |
| **PyMuPDF 2.2** | **AGPL-3.0 + 商业双许可** | 无(自带 ONNX) | 纯 C 最快档 | solid CJK;官方推荐内置 RapidOCR(ExtractBench 85.2 vs tess 78.3) | ✗ | **DOCX 免费边界未证实**(Office 组件要 key,无 key 前 3 页) | 库 | **AGPL 网络服务传染,除非开源后端或买授权** |
| **Unstructured 0.27.39** | Apache-2.0 | 有(118 依赖) | fast 策略快;hi_res 重 | tesseract 语言包,无 CJK 第一方投入 | ✗ | 需 LibreOffice | 库 | 体积+维护重心转向托管 |
| **OFD 纯 Python** | — | — | — | — | **无可用库**(ofdkit Alpha 单人;pyofd 死于 2018) | — | — | 走 Java ofdrw(MIT)/Go zc310-ofd 子进程 |
| **chardet 7.7.0** | 5.2=LGPL(本仓现钉);7.3+=0BSD **但重写来源争议公开未决(issue #327)** | — | — | — | — | — | 库 | 商用建议改用 charset-normalizer 3.5.3(MIT) |

① py-pdf/benchmarks 15 文档总耗时,**英文语料**,对 CJK 只作量级参考。
② 各 CPU 每页延迟均无目标机型一手基准,合稿后须按 §7 实测。

## 3. 方案卡(关键细节,证据见各 URL)

### 3.1 MinerU(opendatalab,上海 AI 实验室)
- **2026 年两大认知修正**:① 3.1.0(2026-04-17)起脱离 AGPL → "MinerU Open Source License"(Apache-2.0+三条附加:规模阈值/服务标注/违规终止);② 4.x **去 Torch 化**(内置 ONNX Runtime+llama.cpp),basic 档模型 ~0.8GB、2GB 内存即可 CPU 跑,官方档位推荐 CPU≥4核→basic。
- 输入:PDF/图片/DOC/DOCX/PPT/XLS/RTF/ODT/EPUB/**OFD**/HTML/CSV;输出 markdown+结构化 JSON(bbox);PP-OCRv6(Tiny Det+Small Rec,ONNX),ch 为默认路由。
- 服务化:`mineru-kit api-server`(FastAPI `/v1/tasks`)+ mineru-router 多节点 + Dify 官方插件(marketplace langgenius/mineru)。
- 坑:**默认只解析前 10 页**(静默截断);advanced 档精度不单调(#5554),简历场景官方即不建议;4.4.3/4.4.4 刚修完"字体 Unicode 映射错字"(WPS 问题面);遥测默认开(`MINERU_TELEMETRY_DISABLED=1`);一年两次大版本换血,接入方持续迁移税。
- 云:mineru.net flash 免登录 API(≤20页/10MB,称日 1 万页免费)+ 精准 API(注册,称日 2000 页免费);付费单价未验证。
- 来源:github.com/opendatalab/MinerU/releases、LICENSE.md、docs/en(仓库内)、mineru.net。

### 3.2 Docling(docling-project,LF AI & Data 毕业项目,IBM 主开发)
- **MIT**;v2.159.0(2026-12-14);默认 OCR 已切 RapidOCR(2026-07 起 PP-OCRv6 模型)。
- 输入最广:PDF/DOCX/旧式 Office(需 LibreOffice)/图片/EML/MSG/音频/视频;**不支持 OFD(issue 区零讨论)**;`replace_broken_text_layer=True`(默认关)对 WPS 坏文本层按页降级 OCR——机制对路,无实测。
- **独有加分:HybridChunker**(tokenization-aware、表头跨块重复、contextualize())——KB 线确定性分块候选;⚠️ 默认 tokenizer 是英文 all-MiniLM-L6-v2,**中文必须传 bge-m3 类多语 tokenizer**;docling-core CJK 序列化仍有未决 bug(#1135/#1136)。
- docling-serve(FastAPI :5001)支持 **extraction 端点(按 JSON schema 抽取字段)**——简历结构化捷径;docling-mcp、Jobkit 批处理。
- 足迹:standard 带 torch,完整安装估 1.5–2.5GB 磁盘 + 首次模型 0.5–0.6GB;CPU 可行(有 issue 称某些 OCR 配置 CPU 比 CUDA 快)。
- 风险:内存累积/泄漏 open issues 一串(#1311/#2209/#4724/#1079);1319 open issues。
- 来源:github.com/docling-project/docling(README/docs/releases)、lfaidata.foundation/projects/docling、docling.ai blog。

### 3.3 marker / PyMuPDF / Unstructured
- **marker 2.2.1**:代码 Apache-2.0(v2.0.0 起),权重 OpenRAIL-M **$5M 门槛**;CPU fast 23.6 pg/s、no_ocr 57 pg/s;**CJK 断行合并 bug 未修(#1177)**、出错静默返回空文档(#1176)。
- **PyMuPDF 2.2**:pymupdf4llm 已并入主包(`doc.to_markdown()` 原生);纯 C 最快、内置 OCR 推荐 RapidOCR;**但 AGPL+商业双许可对闭源网络服务是传染性红线**,且 DOCX 能力是否在免费构建内 README 自相矛盾——**除非买 Artifex 授权,否则出局**;#4220(WPS 子集字体)修复要求 ≥2.2。
- **Unstructured 0.27**:Apache 最干净但 118 条依赖+系统级 tesseract/poppler;CJK 无第一方投入、非 ASCII 修复还在排队;公司叙事连改两次(Serverless→Platform→Pipelines),OSS 只剩 fix/test/perf——**只做格式兜底,不做主引擎**。

### 3.4 轻量组合拳(全 MIT/BSD/Apache/MPL,零 torch,增量 ~100–150MB)
- **链路**:`pypdfium2(快,chars/images 每页计数)→ pdfplumber(表格/第二引擎)→ 归一化(折叠 CJK 空格 + charset-normalizer 分层:MIME→BOM→utf-8 严解→gb18030)`;扫描件 `pypdfium2.render→RapidOCR` 或批量 `OCRmyPDF --ocr-engine rapidocr -l chi_sim`;.doc `libreoffice-writer-nogui` 独立 profile(sidecar 化可用 Gotenberg)。
- **扫描/转曲判定不需要新库**:每页 `chars==0 且 images>0` → scanned;`chars>0 但 glyph 全曲线` → 转曲隐蔽分支;即 Q7 三态闸门的原料(全部可用已钉依赖实现)。
- **本仓即时动作**:PyPDF2→pypdf7.4/pdfplumber0.11.11 升钉;pdfminer.six **20251107→20260107(消 CVE-2025-64512,敌意 PDF 入口)**;chardet5.2(LGPL)摘除;rapidocr-onnxruntime 旧包名已冻结,继任 `rapidocr`。
- 包复活情报:docx2txt 0.10(2026-12-12)、textract 2.1.0(真复活,但默认 OCR 走 tesseract 中文弱,不引)。

## 4. 云端层(第五路 2026-12-16 实时核实;价格常变,签约前以控制台为准)

### 4.1 阿里云系(与现有 DashScope ASR 同域 → Q5 合规摩擦最低)
- **百炼 Qwen-OCR / qwen-doc-turbo**:**六家中唯一找到"绝不会将您的数据用于模型训练"官方承诺原文**(privacy-notice 页);但同页写明百炼默认存储调用数据(非零留存,服务协议约束)。`qwen3.5-ocr` 支持 Response API **直传 PDF**,内置文档解析/表格/公式/KV 抽取,0.5/2 元/百万 token(免费 100 万 token/90 天,Batch 半价);`qwen-doc-turbo` 为 qwen-long(已退役)承接方,file-id 直传,0.6/1 元/百万 token。
- **文档智能 docmind 大模型版**:0.02 元/页(基础)~0.04(增强),每月约 3000 页免费[二手];输出 JSON 版式 + Markdown(RevealMarkdown);**结果 24h 后清除(一手)但"不用于训练"未见承诺[待核实]**;≤1000 页/≤100MB。SDK `alibabacloud_docmind_api20220711`。
- **视觉智能 viapi:退场中**——文档标"停止维护"、部分能力 2025-01 停新用户、线上服务 2026-10 停新用户开通,官方导流读光/百炼。**任何新接入避开 viapi**。

### 4.2 腾讯云
- **知识引擎原子能力 LKEAP 文档解析**(youtu 系,计费页 2026-12-11 更新):后付费 **0.20 元/页**,资源包低至 0.058 元/页(500 万页),免费 500 页,默认 5 QPS;"文档智能"产品按**次**计费(0.20–0.48 元/次,偏 KV 抽取非整篇 markdown)。"不留存/不训练"专项条款**未找到[待核实]**。
### 4.3 合合信息 TextIn
- xParse 原 ParseX:刊例 0.35 元/页、套餐 0.042–0.047、离线批量 0.02;100 页最快 1.5s;扫描件商业老牌;**六家中私有化最成熟**(按年订阅/买断,含国产化显卡);"不留存"仅二手说法,**签约前须书面确认**;**无官方 Python SDK(纯 REST)**;有"简历信息抽取"专用 API(字段/价一手未拿到)。
### 4.4 百度智能云
- **唯一明示支持 OFD 的云厂商**(官网格式清单一手);PaddleOCR-VL 促销价约 0.005 元/页(数字有冲突,低置信)、Unlimited-OCR 限时 0.02;结果链接/BOS 30 天有效;"不训练"专项条款未确认。
### 4.5 海外(LlamaParse / Reducto)
- 两者均活跃且价格可查($1.25/千页积分制起、Reducto $1–20/千页),**但 PII 场景默认档不建议**:美国跨境 + 默认非零留存;须 Enterprise(自带云单租户/VPC/on-prem)+ ZDR/DPA 才放开。Reducto 表格/版面口碑最强,留作"非简历结构化件"备选。
### 4.6 Dify 自带解析(本项目 wf1–5 自托管,直接相关)
- Dify 最新稳定 **1.21.0**;Knowledge Pipeline 的 Document Extractor/File Extraction 节点支持 txt/md/docx/pptx/xlsx/pdf/csv,但 **PDF 仅文本层(pypdfium2),无 OCR——扫描件拿不到字**;官方内置知识库模板原文提示 "PDF files are not recommended";unstructured 子包只剩 doc/ppt/eml/epub/xml。
- **含义**:自托管 Dify 保证 PII 不出内网,但 KB 线 PDF 摄取质量受制于此——**扫描/复杂件必须由 FastAPI 后端预解析成 markdown 再喂 pipeline**,与 §5 L1/L2 架构吻合。
### 4.7 RAGFlow DeepDoc(对比参考)
- Apache-2.0,自研 CPU/ONNX layout+OCR+TSR;**无独立 deepdoc pip 包**(PyPI `deepdoc` 是无关占位),复用需整仓/Docker;其解析器已可插拔选 MinerU(v0.17+)或 Docling(v0.22+)——佐证 §5 的重层选型是社区主流方向;DeepDoc 中文效果社区争议大。

### 4.8 云端对比表(每千页人民币量级)

| 服务 | 扫描 | OFD | 中文简历质量 | 结构化 | 价格/千页 | 留存/PII | SDK |
|---|---|---|---|---|---|---|---|
| 百炼 qwen3.5-ocr | ✓(直传PDF) | ✗ | VL 一线(无简历基准) | 文本/KV | ≈1–5 元(token) | **不训练承诺✓**/有存储 | dashscope |
| docmind 大模型版 | ✓ | ✗ | 读光血统 | JSON+MD | 20–40 元 | 24h 清结果;训练条款未见 | ✓ |
| 腾讯 LKEAP | ✓ | ✗ | youtu 一线 | JSON | 58–200 元 | 未见专项 | ✓ |
| TextIn xParse | ✓(强) | 未确认 | 商业 OCR 老牌 | MD/JSON+简历API | 42–350 元 | 境内存储;不留存待书面 | REST |
| 百度 PaddleOCR-VL | ✓ | **✓** | PP 系 SOTA 线 | MD/JSON | ≈5–20 元 | 未见专项 | ✓ |
| LlamaParse/Reducto | ✓ | ✗ | 英文标杆 | schema 抽取 | $1.25–20/千页 | 需 Enterprise ZDR | ✓ |
| Dify 自带 | **✗ 无 OCR** | ✗ | n/a | MD | 免费(自托管) | PII 不出内网 | — |

## 5. 分层选型推荐(待 grilling 拍板;推荐 ≠ 决定)

**结论形态:不是单选,是"轻量层为主 + 重层按 Q3/Q5 触发"。**

| 层 | 组成 | 修掉 | 成本 | 触发条件 |
|---|---|---|---|---|
| **L0 止血(与架构无关)** | 闸门侧 CJK 折叠 + pdfminer.six 升 CVE 版 + 文件名消毒 | T0-1/2、T1-4(部分)、T1-1 | 数行代码/一条升钉 | 已具备全部事实(Q2 是拍板问题) |
| **L1 轻量层(默认推荐)** | pypdfium2+pdfplumber 双通道 + 归一化 + RapidOCR + LibreOffice sidecar + 三态闸门 | T0、T2-1(扫描件 CPU 可解)、T2-2/3/4/6、T3-1 | 镜像 +~350MB(soffice+nogui+字体)、代码一个组件 | Q1 选 A/C 的 C 期一期 |
| **L2 重层(按需)** | MinerU api-server 独立容器(flash/basic)或 Docling-serve | KB 复杂版面/表格、OFD、Docling 再送 HybridChunker | 独立容器 2–8GB;不污染 backend 镜像 | Q3 扫描件/OFD 有真实量,或 KB 线表格文档是主料 |
| **L3 云(§4)** | 百炼 qwen3.5-ocr(直传 PDF,唯一"不训练"承诺原文)优先;docmind/LKEAP/TextIn/百度按场景;海外两家默认出局 | 长尾疑难件、OFD(仅百度)、简历字段抽取(TextIn 现成 API) | 10 万页/月约 2000–4000 元(docmind 口径);qwen token 制更低 | Q5 放行同源云即启用;**避开已退场的 viapi** |

**分线落点**:简历线→L1(闸门吃的是文本层,轻量层已足够;OCR 只救 no_text 件);KB 线→L1 提取 + 分块决策独立(现在 LLM 语义切 vs Docling HybridChunker 是可对比的两题,别捆绑);试卷/面试/邮件→L1 同出口被动受益;OFD→§3.4 务实排序(上游要 PDF > Go/Java 转换子进程)。

## 6. 许可风险台账(商用闭源 SaaS 视角)

| 风险级 | 项 | 说明 |
|---|---|---|
| **红(出局/买授权)** | PyMuPDF AGPL | 网络服务传染,后端不开源即不可用 |
| 黄(知情使用) | MinerU 附加条款 | 服务标注义务 + 规模阈值;VLM 权重条款未逐仓库核验 |
| 黄(待公司事实) | marker 权重 $5M 门槛 | **智泊营收/融资是否超 $5M 是用户侧事实**,超则权重授权要买 |
| 黄 | chardet 7.x 0BSD 争议 | Claude 重写接触旧 LGPL 源码,作者自证非衍生、无法律定论;本仓 5.2 系 LGPL 也该换 |
| 绿 | Docling MIT / Unstructured Apache / RapidOCR Apache(码+模型)/ pdfplumber MIT / pypdfium2 BSD系 / OCRmyPDF MPL(文件级弱 copyleft,不改源码无碍)/ LibreOffice MPL | 无传染或传染不适用 |
| **PII(云端)** | 百炼 | **唯一找到"绝不用于训练"官方承诺原文**;但默认存储调用数据(非零留存) |
| PII(云端) | docmind | 结果 24h 清除(一手);输入留存/训练条款**未见**——签约前工单书面确认 |
| PII(云端) | 腾讯/百度/TextIn | "不留存/不训练"专项条款均未找到一手,须合同确认 |
| PII(云端) | LlamaParse/Reducto | 美国跨境+默认非零留存,**默认档禁传简历 PII**;仅 Enterprise ZDR/DPA 可用 |
| 事实修正 | Dify 自带解析 | 1.21.0 Document Extractor **无 OCR**(pypdfium2 文本层 only)——"Dify 能解析知识库 PDF"的常识只对数字层成立 |

## 7. 待实测清单(四路报告一致建议;语料=uploads/ 真实件 + 构造样例)

1. **A/B 脚本**(写入 `evals/extraction_cases`,即 Q10 金标准集):3 份真实 WPS 中文简历 PDF + 1 份扫描简历 + GBK txt + .doc——跑 PyPDF2(现状基线)/ pdfplumber / pypdfium2 / (可选)RapidOCR 全链,断言:技能子串命中、学历/年限可考率、BOM/编码、每页耗时;
2. MinerU basic 档在本机 CPU 的每页耗时(外推值须落地,`mineru-kit parse --tier basic`);
3. Docling `replace_broken_text_layer` 在两份真实 PDF 上的效果;
4. PyMuPDF DOCX 免费边界(若仍想考虑,先实测再问 Artifex);
5. LibreOffice sidecar 冷启动/并发池化在本机的资源曲线;
6. OFD:等业务出现真实样本再 PoC `zc310/ofd`。

## 8. 与 grilling 树的衔接

- 本调研**已把 Q4 从"开放路线题"变成"触发条件题"**:自托管 OCR 路线 PP-OCRv6 系(RapidOCR/MinerU basic/Docling 默认)同一梯队,选择依据=许可/体积/分块附加值;云路线首选百炼(§4.1)。
- **Q5 的事实输入已就位**:同源云里只有百炼找到"不训练"承诺原文(且非零留存);docmind/腾讯/百度/TextIn 均需合同确认;海外两家默认档与简历 PII 相性差。你拍板口径时以此为底。
- **KB 线新事实**:Dify 自托管解析无 OCR + 官方模板自述不推荐 PDF → "后端预解析成 markdown 再喂 Dify"几乎是被迫选项,加强 Q1-A 统一组件的必要性。
- **需要用户确认的新事实(非决策)**:智泊营收/融资规模(marker $5M 台账)、OFD/扫描件真实量(Q3)、同源云 PII 边界(Q5)。
- Q10 的答案基本被 §7.1 具体化:金标准集 = A/B 脚本的语料骨架。

---

## 9. 场景 × 温度 × 维度 总对比表(2026-12-16 汇总,§2/§5 的决策视图)

**温度定义**:🔥 热 = Phase 1 即上(替换 text_utils 主引擎);🌡 温 = 触发条件满足才上(决策票未闭);❄️ 冷 = 备胎槽,首期不引入;🚫 出局 = 有硬伤,无论场景都不选。

### 9.1 硬约束维度(许可/出境/资源/成本)

| 排序 | 候选 | 温度 | 许可 | 数据出境 | 资源代价 | CPU 吞吐(量级) | 集成工作量 | 致命坑/否决项 |
|---|---|---|---|---|---|---|---|---|
| 1 | **pypdfium2** 5.x | 🔥 | Apache/BSD | 否 | ~20MB(已装未用) | **最快** 3.1s/15篇 | 小(双通道之一+渲染器) | 渲染丢无嵌字体中文 → 镜像必装 fonts-noto-cjk(P2);直取须 get_text_bounded |
| 2 | **pdfplumber**(+pdfminer.six≥20260107) | 🔥 | MIT | 否 | 已装,升钉即消 CVE | 慢 138.8s/15篇 | 小(实测输出最干净,审计 §2.1) | 现钉 20251107 带 CVE-2025-64512,**升版是接线的先决条件** |
| 3 | **RapidOCR** 3.10.1 | 🔥 | Apache(码+模型) | 否 | +60–80MB onnx | ~1.3–1.8s/页(待实测) | 中(渲染→OCR 编排) | 无 PDF 入口(靠 pypdfium2 喂图);手写体弱;P9:Docling 内用时须钉 lang=['ch'] |
| 4 | **charset-normalizer** 3.5.3 | 🔥 | MIT | 否 | 已装未用 | n/a | 极小(归一化层) | 短 GBK 样本误判 ~12% → gb18030 兜底;别用 chardet(5.2=LGPL,7.x=0BSD 争议) |
| 5 | **OCRmyPDF** 17.15 | 🌡 | MPL-2.0 | 否 | 外部件(ghostscript) | 批处理档 | 小(CLI 脚本,存量/邮件) | 仅 17.14+ 有 `--ocr-engine rapidocr`;在线链不用它 |
| 6 | **LibreOffice headless** | 🌡(Q8) | MPL-2.0 | 否 | 镜像 +~350MB | 冷启 1–3s/件 | 中(sidecar+消毒) | **并发共享 profile 静默失败** → `-env:UserInstallation` 隔离或 Gotenberg;.doc 唯一可靠路 |
| 7 | **Docling** 2.x | 🌡(KB 评估票,plan §7.2 R3) | **MIT(最干净)** | 否 | **+torch 1.5–2.5GB**,独立 serve 容器 | 文本层亚秒~秒;OCR 1–3s/页 | 大(P9–P12 四坑) | 内存泄漏长尾→进程外+重启;HybridChunker 默认英文 tokenizer 须与 embedding 对齐 |
| 8 | **MinerU** 4.x | ❄️(OFD/复杂版面热插槽) | Apache+附加条款(标注义务) | 否 | basic 档无 torch ~0.8GB/独立容器 | flash/basic CPU 秒级/页 | 中(api-server) | **默认只解析前 10 页**;telemetry 默认开;4.x API 换血快 |
| 9 | **云 API**(百炼 qwen3.5-ocr 优先/docmind/TextIn/LKEAP) | ❄️(Q5/Q17 放行才启) | 商用条款 | **是(全份原件)** | 零本地 | 托管,按页/token 计价 | 小 | 仅百炼找到"绝不用于训练"原文(仍非零留存);**viapi 已退场勿接**;签约前核控制台价 |
| 10 | **PyPDF2 3.0.1(现役)** | 🚫 | BSD | 否 | — | 中 | — | 2022-12 永久冻结;CJK 碎空格实证误杀闸门(T0-1/2)——**被迁对象,不是选项** |
| 11 | **PyMuPDF** 2.2 | 🚫 | **AGPL**+商业双许可 | 否 | 无 torch | 纯 C 最快档 | — | 闭源 SaaS 网络传染一票否决;DOCX 免费边界未证实 |
| 12 | **marker** 2.2 | 🚫(除非 $5M 事实放行) | 码 Apache/**权重 OpenRAIL-M** | 否 | 已去 torch | fast 23.6 pg/s | — | 营收/融资>​$5M 需付费(待用户事实);CJK 断行合并 PR#1177 未修 |
| 13 | **Unstructured** 0.27 | 🚫 | Apache | 否 | 118 依赖+torch(hi_res) | fast 快/hi_res 重 | 中 | CJK 无第一方投入;维护重心转托管 |
| 14 | **Dify 自带解析** | 🚫(KB 直喂场景) | Apache | 自托管=否 | — | — | — | **1.21 Document Extractor 仅文本层(pypdfium2),无 OCR** → 扫描 KB 件必须后端预解析 |

### 9.2 场景适配维度(✅ 胜任 / ⚠️ 有条件 / ❌ 不胜任 / n-a 不适用)

| 候选 | 简历线(PDF/DOCX/DOC/TXT+扫描,批,PII 最高) | 企业 KB 线(制度/SOP,表格+版面+分块) | 面试文档线(混合格式,量小) | 面试**音视频** | 一句话定位 |
|---|---|---|---|---|---|
| pypdfium2+pdfplumber+RapidOCR+归一化(L1 组) | ✅ 主答案:双通道+no_text 件走渲染 OCR,文本质量直接治 T0 | ✅ 同出口受益;提取到 markdown | ✅ 被动受益(同函数) | n-a | 替换 text_utils 的唯一主引擎组 |
| OCRmyPDF | ⚠️ 仅存量 backfill/邮件批量,不在在线链 | ⚠️ 存量重提取可用 | ❌ 件少不值得 | n-a | 批量补数的锤子,不是服务 |
| LibreOffice | ✅ 唯一解 .doc(否则摘声明,Q8) | ✅ .doc 同 | ✅ .doc 同 | n-a | .doc 缺口的补丁件 |
| Docling | ❌ 简历用它是杀鸡牛刀(ROI 表:简历线低) | ⚠️→✅ HybridChunker+表格是唯一直击切块痛点的候选,R2 问答集赢才转正 | ⚠️ 同上跟随 KB 裁决 | n-a | KB 线的"更聪明切块"评估票 |
| MinerU | ❄️ 除非 OFD/扫描件量大(Q3) | ❄️ 同 | ❄️ | n-a | OFD+极端版面热插槽 |
| 云 API | ❄️ Q5 放行后做疑难件兜底;TextIn 有现成简历抽取 API | ⚠️ 企业文档 PII 密度低,放行概率高于简历 | ⚠️ 同 | n-a | 被出境前提挡在门外的备胎 |
| (组外现状) | 音视频=ffmpeg+DashScope ASR,解析框架**不触达**;⚠️ 该 ASR 与 KB 的 DashScope embedding 同为**既有出境链路**,一并入 Q5/Q17 口径 | | | | |

---

*五路原始报告全文在本会话记录中;本文档保留结论与证据锚点,行号/版本以 2026-12-16 抓取为准。*
