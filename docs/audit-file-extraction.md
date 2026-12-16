# 审计:文件内容提取的现状全景与问题清单

> 状态:**问题清单定稿,决策已闭环(2026-12-16 grilling 三轮)**——落点见 `docs/design-file-extraction-v2.md` v2.2 与 ADR-0008~0011。本文只做事实与证据,行号引用以 HEAD f266381 为准。
> 关联:`docs/plan-resume-screening-line.md`(批任务化重构,已拍板未开工)、ADR-0006(LLM 出口唯一)、ADR-0007(confirmed 只读)、票 #40(预筛闸门)。
> 取证方式:代码精读 + `.venv/bin/python` 实测(样本 = `backend/uploads/` 两份真实 PDF + 构造样例),所有行号以 2026-12-16 HEAD(f266381)为准。

---

## 1. 总览:一个公共提取器,五条消费线

```
                    ┌──────────────────────── 入口(5 条活线) ───────────────────────┐
 简历×4入口          KB 上传              试卷参考文档            面试文档/音视频        邮件抓取
 hr-workflows/evaluate  documents.py:46    agent.py:188          interview.py:146      email_scheduler
 agent/resume-screen     →EnhancedDocument  →exam_exec           →save_media(后台)    →fetch_recent_attachments
 resume-evaluation/      Service             (≤5 文件)            (500MB 流式)          (全部附件一律落盘)
 evaluate-auto(文本)      │                    │                    │                    │
                          ▼                    ▼                    ▼                    ▼
                  text_utils.extract_text_content(:318)◄─── 简历经 resume_parser_service:59 包装
                  · txt/md: utf-8 硬读(:326)
                  · pdf:  PyPDF2 逐页(:331,仅此一家,无回退)
                  · docx: docx2txt→python-docx(:351/:365)
                  · doc:  return ""(:386)      · 其他: return ""
                          │
                          ▼
        各自入库/入向量/入 prompt(失败语义五线各异,见 §4)
```

**关键结构事实**:`extract_text_content` 是全仓唯一文件→文本出口(调用方:resume_parser_service.py:59、enhanced_document_service.py:372、agent_service.py:1026、transcription_service.py:168)。任何提取层优化天然一处改、五线生效;任何一条线的私有怪毛病也会五线共担。

## 2. 提取核心的能力边界(实测)

核心 = **文本层倾倒**:读文件里已编码的字符流(PDF 走字体 ToUnicode 映射,DOCX 走 XML 文本节点),不看像素、不还原版面、无 OCR、无质量校验。唯一健康检查是「非空」(resume_evaluation_service.py:98)。

### 2.1 真实样本实测(backend/uploads/)

| 样本 | 主路径 PyPDF2 | pdfplumber(已装未接线) | 差异后果 |
|---|---|---|---|
| 大数据开发_何才…202303.pdf(3页) | 4549 字符,CJK 逐字插空格:`大 数 据 开 发` | 3994 字符,干净 | 闸门 `match_required_skills` 判「大数据开发」:**PyPDF2=False(一票否决!) / pdfplumber=True**;折叠 CJK 间空格后 PyPDF2 输出重测 = True |
| 陈思远…pdf(2页) | 1345 字符,从「个人简介」开始,姓名/联系方式块被甩到后部 | 1050 字符,视觉序 | 顺序劣化;wf3 候选人字段抽取输入变脏 |

同一文件的学历/年限行双双「不可考」(degree=None, years=None)——**闸门在真实 CJK 简历上主路径基本空转**。

### 2.2 边界样例实测

| 输入 | 结果 | 下游表现 |
|---|---|---|
| GBK 编码 txt | `""`(utf-8 硬读抛错被吞,:395) | 400「无法提取有效内容」 |
| .doc(WPS 老格式) | `""`(:386) | 400——但白名单/前端/API 文案均**声称支持** |
| 假 PDF(非 PDF 字节) | `""`(「EOF marker not found」被吞) | 400 |
| UTF-8 BOM txt | `﻿姓名…` 6 字符,原样入库 | BOM 残留进 DB |
| 扫描件/照片拼 PDF/转曲 PDF | 逻辑必然 `""` | 400,全仓无 OCR 可救 |
| 整份文本框排版的 DOCX(docx2txt 与 `doc.paragraphs` 都不读 `w:txbxContent`) | 空或碎片 | 静默 |

### 2.3 依赖审计(声明 vs 真实 import,backend/app + scripts)

| 库 | 声明 | 真实使用 |
|---|---|---|
| PyPDF2 3.0.1 | ✓ | text_utils.py:334(唯一 PDF 提取器) |
| docx2txt / python-docx | ✓ | text_utils.py:353/365 |
| **pdfplumber 0.11.8** | ✓ | 仅 resume_parser_service.py:109(**死方法**内)——生产路径零使用;其底层 `pdfminer.six==20251107` 钉版**带 CVE-2025-64512**(见 T1-4) |
| **pypdfium2 5.0.0** | ✓ | **零 import**(仅传递依赖)——现成的 PDF→位图能力闲置 |
| **chardet 5.2.0 / charset-normalizer 3.4.4** | ✓ | **零 import**——编码嗅探能力闲置(email_utils 也没用) |
| 任何 OCR(paddleocr/tesseract/mineru) | ✗ 未声明 | 零——扫描件全线无解 |
| MAX_FILE_SIZE(=10MB) | config.py:158 | **全仓无人引用,死配置** |
| embedding_service.py:47 的 RecursiveCharacterTextSplitter | — | enhanced_document_service.py:56 赋值后从未调用,**死赋值**(KB 分块实为 LLM 语义切) |

## 3. 五条线的现状档案(入口→校验→提取→存储→失败语义)

### 3.1 简历线(详版见前会话/§1)
- 4 入口(单传 hr_workflows.py:257、批筛 agent.py:102(≤20 份全进内存不落盘)、邮件 email_service.py:203、文本 resume_evaluation.py:51)→ `evaluate_resume` 漏斗。
- 校验:10MB + 6 扩展名白名单(resume_parser_service.py:22-45);死代码四个 `_extract_from_*` 方法零调用。
- 存储:原件 `uploads/{user}/`(:210)+ `resume_evaluations.resume_content` 全文入库(:972)+ AI 反抽候选人字段。
- 消费:闸门(纯 Python 正则)→ wf3(Dify `jianli=`)→ wf4 读库副本。**劣化文本随 DB 固化**,下游不重读原件。

### 3.2 知识库线(唯一"提取→分块→向量"全链)
- `POST /documents/upload`(documents.py:46)→ `EnhancedDocumentService.upload_and_process_document`(:309)→ 同一 text_utils 提取 → LLM 语义分块(只看 `content[:10000]`,>1500 强切,<200 合并,:87-280)→ PGVector 集合 `document_chunks_{user_id}`(:422)+ `Document.extracted_content`(models/document.py:28)。
- **服务端无扩展名白名单、无大小限制**(前端 10MB 是唯一闸);hash 去重按 (user, kb)(:328);失败**全量回滚**(删 DB/向量/文件,:394-403)。
- 前端 `KnowledgeBase.vue:555-566` 白名单 4 MIME:**不含 text/markdown(.md 后端支持却被前端拦)、含 .doc(后端必失败)**;提示文案 :224 与实际能力三处不符。

### 3.3 试卷参考文档线
- `POST /agent/exam/document-stream`(agent.py:188,≤5 文件)→ `stream_exam_generation_with_documents`(agent_service.py:970)→ `_save_exam_source_document`(resources.py:664:sha256 去重但**不含 kb 维度**;落盘文件名**未消毒**:676)→ 懒提取(agent_service.py:1026),空 → raise → SSE error。
- exam_service 读空 `extracted_content` 只 warning → `combined_content="未提供文档内容"` **静默出考卷**(:688)。

### 3.4 面试材料线
- `POST /interviews/{id}/media`(interview.py:146)→ 落盘 uuid 随机名(安全);文档分支复用 text_utils(:168,**白名单含 .doc 但提取必空**);音视频走 ffmpeg+DashScope ASR(:82-160);失败 → DB `analysis_status=failed` 留痕(:688)。

### 3.5 邮件线
- 调度 email_scheduler.py(主题关键词,默认「简历/招聘/岗位/职位」)→ `fetch_recent_attachments`:**所有附件不分类型一律落盘**(文件名取自邮件头,**未消毒**,:282)+ `resumes_extracted` 在评价成功前就计数(:292);非简历扩展名被当简历送评,失败仅 warning(:302)。
- 邮件正文唯一消费者是超管 latest-email 预览(email_configs.py:211,截 2000 字),**不参与 JD 匹配**;`manual_fetch` 只数附件不处理(:141)。

### 3.6 JD 线(确认:无文件读取)
- 全仓不存在 JD 文件上传端点。JD 输入=文本粘贴 → `requirement_parser.py` LLM json_schema 解析(hr_workflows.py:76 / agent/nodes/jd.py:46 同一实现);JD 本体存储全在远程服务(job_description_service → remote_service_client),本地无表无文件。
- 「JD 读取优化」的真实问题不是提取器,是:(a) 要不要新增文件→JD 解析入口;(b) 现有文本→结构化的解析质量(已有 evals/jd_parse_cases 金标准模式可套用)。

### 3.7 legacy 线
- `document_service.py` 的 upload 零调用方,其自带提取器返回**占位符字符串**(:306,若被接线会往 KB 灌假内容);`search_documents`(chat_service.py:130)仍被 /chat 使用,是 ILIKE 文本搜索,注释自称向量搜索(不实)。

## 4. 问题清单(按严重度分级,附证据)

### T0 — 生产正确性(有实证,正在发生)
| # | 问题 | 证据 |
|---|---|---|
| T0-1 | **闸门误杀**:PyPDF2 CJK 插空格 → 中文技能子串 miss → `False`=核验过未出现 → 一票否决 0 分,违反「宁不误杀」契约 | §2.1 实测:同文件「大数据开发」False/True 对比 |
| T0-2 | **闸门空转**:学历/年限中文词碎空格化 → 不可考率≈100%,硬条件形同虚设 | §2.1(双双 None) |

### T1 — 安全与资源
| # | 问题 | 证据 |
|---|---|---|
| T1-1 | **路径穿越**:邮件附件、试卷文档落盘直接 join 外部可控文件名 | email_service.py:282;resources.py:676(KB 线有 `Path().name` 防护,这两处没有) |
| T1-2 | **服务端无大小/类型校验**:KB(靠前端 10MB)、试卷(仅非空);`MAX_FILE_SIZE` 死配置 | §2.3、§3.2、§3.3 |
| T1-3 | 试卷 sha256 去重不含 kb 维度,跨库同名文件互相"串内容" | resources.py:665-674 |
| T1-5 | **`POST /resume-evaluation/evaluate-auto` 无鉴权且身份由客户端自报**:端点无 `get_current_user` 依赖(main.py:144 挂载链无全局 auth),`login_name` 由 payload 传入→直接 `select User where username=login_name` 绑定(:301)——任何持 API 可达性的调用方可以**任意用户名**创建评价、落附件、耗 LLM 额度、污染他人 history | resume_evaluation.py:51-53(签名仅 payload+db)、resume_evaluation_service.py:296-306 |
| T1-4 | **CVE-2025-64512(任意代码执行级)**:`pdfminer.six==20251107` 钉版含此漏洞(CMap pickle 反序列化,解析恶意构造 PDF 即触发——简历上传/邮件附件正是敌意输入入口);修复在 20251230,当前版 20260107 另补 CID/CJK cmap types 6/10/12 | backend/pyproject.toml:101;pdfminer.six CHANGELOG(见 research 选型报告 §3.4) |

### T2 — 能力缺口(全线共担)
| # | 问题 | 证据 |
|---|---|---|
| T2-1 | 无 OCR/版面解析:扫描件、图片简历、转曲 PDF 全线必败 | §2.3 |
| T2-2 | .doc 全线"声称支持、实际必败":简历白名单、KB 前端、面试白名单均含 doc | resume_parser_service.py:22、KnowledgeBase.vue:555、transcription_service.py:21 |
| T2-3 | 编码嗅探缺失:GBK txt 必败,而 chardet 已装未用;email_utils charset 失败 errors=ignore | text_utils.py:326;§2.3 |
| T2-4 | PDF 单通道无回退:pdfplumber(实测更优)、pypdfium2 闲置 | text_utils.py:331;§2.1 |
| T2-5 | DOCX 文本框/超链接 run 丢失(中文模板重灾区) | text_utils.py:363-384 |
| T2-6 | 假扩展名按文件名嗅探(mimetypes),无魔数检测 | file_utils.py:40 |

### T3 — 静默劣化(不报错但结果错)
| # | 问题 | 证据 |
|---|---|---|
| T3-1 | 提取质量零门槛:「非空」是唯一检查,乱码/半损直接进 LLM 与 DB | resume_evaluation_service.py:98 |
| T3-2 | `resume_content` 固化劣化文本,wf4/详情/列表读库副本,破损不可自愈 | hr_workflows.py:347、resources.py:602 |
| T3-3 | 试卷线空内容静默降级出题;面试文档 .doc 只 DB 留痕前端难感知 | exam_service.py:688;§3.4 |
| T3-4 | 邮件计数虚增(评价前 +1、失败不回退),非简历附件当简历计数 | email_service.py:292 |
| T3-5 | KB 删库只置空 knowledge_base_id,向量/文件/Document 行全残留 | knowledge_base_service.py:158 |

### T4 — 一致性与卫生(前端契约/死代码)
| # | 问题 | 证据 |
|---|---|---|
| T4-1 | 前后端能力表四处漂移:KB 缺 md 多 doc、SmartInterview 无 accept、HRAgent 文案 [pdf,doc,docx] ≠ 常量集合、AutoGrading 上传 UI 是死 mock(handleUpload 未定义) | §10 前端表 |
| T4-2 | 死代码/死导入/死配置:document_service.upload+占位提取器、四个 `_extract_from_*`、enhanced_document_service.py:22-23、chains 三处 import、`MAX_FILE_SIZE`、死赋值 splitter;**text_utils 清洗工具箱 `clean_text/normalize_text/truncate_text/escape_markdown/mask_sensitive_data` 生产零调用**(grep 钉死,模块头宣称与此相反)——提取后无统一归一化、无 Markdown 化,唯一后处理是 DOCX 专属行去重 | §2.3、§3.7 |
| T4-4 | `extract_text_content` 为 async 但内部同步 IO(PyPDF2 循环不 offload),批筛/邮件批量时**阻塞事件循环**(同 plan-resume-screening P-3 同源) | text_utils.py:318-345 |
| T4-3 | `docs/知识库检索链路深度问答.md:79` 的分块缺陷结论基于死代码(300/100 splitter 未接线),与实码冲突 | §11 |

## 5. 修复动作 ↔ 问题映射(候选票,待 grilling 定夺)

| 候选动作 | 覆盖 | 依赖的未决设计问题 |
|---|---|---|
| 闸门匹配前折叠 CJK 空格 | T0-1/2 | Q2(热修独立先行?) |
| 提取质量三态报告(ok/degraded/no_text)+ 入库标记 | T3-1/2/3/4 | Q1/Q6/Q7 |
| PDF 双通道(PyPDF2→pdfplumber)+ pypdfium2 渲染探测文字层 | T2-4 | Q1、Q4(OCR 路线) |
| chardet 编码嗅探 + BOM 剥离 | T2-3 | Q6 |
| .doc 摘除或转换通道 | T2-2 | Q8 |
| 文件名消毒/服务端校验/MAX_FILE_SIZE 复活/依赖 CVE 升级(pdfminer.six→20260107,顺带 chardet LGPL→charset-normalizer) | T1-1/2/3/4 | Q13(是否并入热修票) |
| 统一提取组件 + 能力清单端点(前端单一事实源) | T4-1 + 架构 | Q1/Q14 |
| 存量重提取/被否决者翻案审计 | T0(历史行) | Q9 |
| 提取金标准集(evals/extraction_cases) | 一切验收判据 | Q10 |
| legacy document_service 处置 + 文档纠错 | T4-2/3 | Q15 |
| JD 文件入口(新功能,非优化) | §3.6 | Q12 |

---

*本文档由两轮会话深读 + 一次全仓探索 + `.venv` 实测汇编;行号会随重构漂移,引用前先 `grep` 复核。*
