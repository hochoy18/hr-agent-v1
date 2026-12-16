# 提取首期窄口径:只切简历线,新旧双提取器有意并存

Status: accepted(2026-12-16)

首期只把简历线的提取实现换成 `app/extraction`(唯一接线点:`resume_parser_service.extract_text_from_file`:47-59),**`text_utils.extract_text_content` 一字不动(含注释),不留委托薄壳**;KB/试卷/面试/邮件继续走旧 PyPDF2 链。理由=实证正确性事故(T0-1 闸门碎空格误杀、T0-2 学历/年限空转)在简历线,单入口切换即源头治愈;五线同切会把五条失败语义+KB 检索质量漂移挤进同一个发布窗口。代价是显式的**并存期不对称**:同一份 PDF 在简历线是干净规整文本、在 KB 线仍是碎空格——记入设计文档风险清单,不是遗忘。

## Considered Options

- **五线一步收口**(原设计):验收面最大,一次回归五条线。用户否——"第一版先切简历"。
- **text_utils 留薄壳、调用点分票迁移**:仍要动 text_utils 本体;用户要求原文件不动一字,改为双实现并存+简历线单点直切。被替换。
- **先上闸门侧 CJK 折叠热修再重构**:首期新包规整层在源头治愈,热修成重复建设;**取消**,接受首期上线前约两周的 T0-1 空窗。

## Consequences

- **收口票队列**(全部排队、无一撤销):其余 3 调用点迁移(enhanced_document_service:372、agent_service:1026、transcription_service:168)+ 各自失败语义收紧(试卷静默出卷 T3-3、邮件计数虚增 T3-4)+ 死码死依赖处置(resume_parser 四死方法、chains 三死 import、legacy 假提取器、openpyxl/xlrd/chardet)+ 4 张 mime 表归一 + xlsx 终局 + .doc 终局(soffice 槽 C29 vs 摘除)+ 前端接 capabilities + documents 表入库列。首期在简历线只收一条行为变更:degraded 照评+打标入库;`.doc` 仅措辞收紧(400 不变,文案改"老版 .doc 暂不支持,请另存为 .docx")。
- 首期验收四块:提取金标准集(30–50 件)双跑断言(技能命中 100%、误杀 0、三态≥95%)+ wf3 15–20 件高风险件漂移闸(|Δ均值|>5 或档位翻转>2% → 停下人工裁决,不许自动切)+ 3 个文件入口回归(单传/批筛/邮件附件;evaluate-auto 吃纯文本不过提取器)+ 负回归断言。
- OCR 首期只留接口槽:no_text 件按"明确失败,不谎称 ok"处置;在线 OCR(请求内+to_thread+并发护栏)与 KB-R0 放 Phase 2。
- 止血拆票:pdfminer.six CVE 升钉与两处文件名消毒立即独立做(与模块正交,不等设计);T1-5 evaluate-auto 鉴权缓做,阻塞在事实"有无外部调用方"(F2)。
