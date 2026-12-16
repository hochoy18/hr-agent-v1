# 设计:文件内容提取 v2.2(app/extraction 模块 · 首期窄口径只切简历线)

> 状态:**定稿(2026-12-16,grilling 三轮 21 项裁决闭环,用户确认)**。决策依据 = ADR-0008(模块形态)/ ADR-0009(窄口径并存)/ ADR-0010(引擎选型)/ ADR-0011(出境适用面);问题与证据 = `docs/audit-file-extraction.md`;选型论证 = `docs/research/agent-file-parsing-selection-2026.md`(§9 总表);切换风险账 = `docs/plan-extraction-stack-switch.md`。
> 词汇以 `CONTEXT.md`「文件提取」节为准:本层动作文本**规整**(非"归一化",该词已被招聘需求字段语义占用);"提取"不叫"解析"。
> 形态改向史(防"为什么不是微服务"考古):进程内组件 → extract-svc 微服务(曾完整起草)→ **仓内独立模块**收定。理由见 ADR-0008。

---

## 1. 首期目标 / 非目标

**目标**
- G1 消灭 T0-1/T0-2:简历线换双通道+文本规整,闸门碎空格误杀与学历/年限空转在源头治愈(替代已取消的闸门侧热修,ADR-0009)。
- G2 消费方可信契约:页级三态(ok/degraded/no_text)+ 规整 markdown + 质量/版本入库。
- G3 能力底座:魔数真实类型、编码嗅探、引擎注册表;OCR 留接口槽。
- G4 单一事实源:`capabilities()` 函数 + GET 端点(前端接线归收口票)。

**首期非目标(全部挂票,见 §10 队列)**:其余四线迁移、死码死依赖处置、xlsx、.doc 终局、前端白名单接线、KB-R0、L3 结构化、存量 backfill、embedding 升代、T1-5 鉴权(缓,阻塞在 F2)。

## 2. 包架构(ADR-0008)

```
app/extraction/
    __init__.py     # 唯一 import 面:extract_file / extract_bytes / capabilities + 契约类型 + UnsupportedFormat
    contracts.py    # ExtractionResult/PageResult/PageQuality/ExtractionMeta + SCHEMA_VERSION=1
    errors.py       # UnsupportedFormat / CorruptedSource
    sniff.py        # 真实类型:魔数(PDF %PDF / OLE D0CF11E0 / ZIP PK / text 启发)→ 扩展名兜底
    registry.py     # Engine Protocol: can_handle(sniff) / extract(input) -> PageDraft
    config.py       # {真实类型: 引擎链} 声明式 + θ 开点
    engines/        # 首期:pdf.py(双通道) plain_text.py docx.py | 槽:ocr.py(占位不引依赖)
    normalize.py    # 文本规整(§5)
    quality.py      # 三态判定规则(θ₁/θ₂/θ₃,金标准标定后钉死)
```

- **纯度硬纪律**:只依赖 stdlib+三方;不 import `app.*`;配置经参数注入;不碰 DB(入库是调用方的事)。将来若容器化=只加 app 壳。
- 接口:
  ```python
  await extract_bytes(data: bytes, *, filename: str) -> ExtractionResult    # 简历线(内存 bytes)
  await extract_file(path: str, *, filename: str | None = None) -> ExtractionResult  # 盘上有件者(收口票后用)
  capabilities() -> dict   # {类型: {ext, engines, limits}} 实时支持集
  ```
- 契约:`ExtractionResult = {text, pages[{index,text,quality,engine,chars,images}], quality(聚合取最差), blocks?(Docling 类结构预留,v1 恒空), meta{schema_version, extraction_version, engine_versions, sniffed_type, warnings[]}}`。
- 异步纪律:同步 IO 一律 `asyncio.to_thread`(T4-4 在简历线根治;批筛 ≤20 件入口是唯一实弹场)。

## 3. 首期范围与并存期(ADR-0009)

- **唯一接线点**:`resume_parser_service.extract_text_from_file`(:47-59)内部改调 `extract_bytes`,方法签名与对上游返回值(str)不变;`text_utils.extract_text_content` **一字不动(含注释),不留委托壳**。
- **负回归断言**:`enhanced_document_service` / `agent_service` / `transcription_service` / `document_service` 的 import 链中不得出现 `app.extraction`——防"顺手接线"。
- **并存期风险清单(记账,非遗忘)**:
  1. 同一 PDF 简历线干净、KB/试卷/面试线仍碎空格+无 OCR——检索质量债,终局=收口票;
  2. 四张类型判定表继续并存(简历线吃包内 sniff,其余照旧漂移)——收口票归一;
  3. 双实现分歧风险:金标准集是两套共用的裁判数据资产,任何一侧被改都要过同一套断言;
  4. 闸门热修取消 → 首期上线前约两周 T0-1 空窗(已接受)。
- **首期仅有的行为变更**:①简历线 degraded 照评+打标入库(行为表第④条);②`.doc` 措辞收紧——新包抛 `UnsupportedFormat`,resume_parser 捕获后仍 400,文案"老版 .doc 暂不支持,请另存为 .docx"(白名单暂不改,Q13 裁"先不做")。试卷静默出卷(T3-3)、邮件计数虚增(T3-4)等原样保留。

## 4. 提取决策链(首期简历线)

```
bytes → sniff(真实类型;声明类型不符记 warnings)
 ├─ PDF:  pypdfium2 主通道(逐页)
 │         ├─ chars 正常 → ok 页
 │         ├─ chars≈0 且(嵌图>0 ∨ Type3 曲线) → no_text 页(首期=OCR 槽,不跑,明确失败)
 │         └─ 有字符但判 degraded → pdfplumber 重跑该页,两通道取优
 ├─ txt/md: BOM → utf-8 试解 → charset-normalizer → gb18030 兜底(短样本误判~12% 已知,gb18030 收口)
 ├─ docx: docx2txt → python-docx(现状逻辑迁入拷贝,含行去重;原函数留 text_utils)
 ├─ OLE(.doc): UnsupportedFormat(简历线文案见 §3)
 └─ 其他: UnsupportedFormat(简历线白名单先拦)
→ 全分支过文本规整(必经)→ 三态标记(页级+聚合)→ ExtractionResult
```

三态规则初值(金标准标定后钉死,写常量模块随版本记录):

| 态 | 规则 |
|---|---|
| no_text | 页 chars < 阈值 且(嵌图>0 ∨ Type3) |
| degraded | CJK 单字插空格比例 > θ₁ ∨ 乱码替换符比例 > θ₂ ∨ 与回退通道输出编辑距离比 > θ₃ ∨ 每页均字符异常低但>0 |
| ok | 其余 |

## 5. 文本规整层(唯一实现点,包内新写)

- CJK 碎空格折叠(`(?<=一-鿿) (?=[一-鿿])` 循环至不动点)——T0-1 主治;
- BOM 剥离、控制符清洗、行尾归一;
- 输出 markdown:中文简历节标题模式(`\d+[、.]`/`一、`/`个人简介`…)→ `## `;页边界 `<<<page:n>>>`;
- text_utils 死码工具箱(`clean_text/normalize_text/mask_sensitive_data` 等)的**概念**在此重写,原函数不动一字(工具箱进清理票)。

## 6. capabilities(v1 形态:N2 裁决 a)

- 包内纯函数导出实时支持集;backend 加 `GET /extraction/capabilities` 一条路由(~30 行,无状态无缓存)。
- **前端零改动**:四处 accept/文案漂移(T4-1)保留现状,接线(fetch+回退常量)归收口票。
- v1 消费方:测试断言、未来收口票、L3、运维排查。

## 7. 入库(N3 裁决)

- Alembic 只动 `resume_evaluations`:+`extraction_quality`(varchar,三态)+`extraction_engine`(varchar)+`extraction_meta`(JSONB);
- 存量行回填 `'legacy'`(quality 列),不重提取(backfill=后续票,Q9/F1 后裁);
- `documents` 表对应列归收口票(KB 线首期不动);
- 消费:列表/详情页 degraded 徽标属前端后续票,v1 只保证**可查询**(T3-2"劣化随 DB 固化"的解药是标记可查,backfill/翻案票全吃这几列)。

## 8. 首期验收(四块,N7 裁决)

| 块 | 内容 | 阈值 |
|---|---|---|
| 金标准集 | `evals/extraction_cases/` 30–50 件:WPS 碎空格真件×N、扫描件×5(验 no_text 判定,OCR 不跑)、GBK/BOM txt×4、docx×5、损坏/假扩展名×5(含 .doc 件:期望=UnsupportedFormat+§3 文案);逐件标(期望页态/关键节文本/应命中技能);我初标,用户抽查扫描件+碎空格两组 | — |
| 提取层双跑 | 旧 `text_utils` vs 新包全量跑 | 技能命中 100%、误杀 0、三态判定≥95% |
| wf3 漂移闸 | **15–20 件**高风险已评分简历,旧文本/新文本各过一次 wf3 | \|Δ均值\|>5 **或** 档位翻转>2% → 停下出报告等用户裁决,不许自动切 |
| 回归面 | 3 个文件入口:hr-workflows/evaluate、agent/resume-screen(验 to_thread 不阻塞+坏件混批不炸)、邮件附件线(验不更坏);evaluate-auto 不过提取器无回归义务;KB/试卷/面试零回归 + 负回归断言(§3) | 全绿才合入 |

**首期新增依赖 = 0**:pypdfium2 5.0.0、pdfplumber 0.11.8、charset-normalizer 3.4.4 均已在 pyproject(已装未接线);rapidocr+onnx、fonts-noto-cjk 进 Phase 2(OCR 开闸票)。唯一依赖动作=止血票的 pdfminer.six 升钉 ≥20260107(ADR-0010,先于/并行于首期)。

## 9. 既存出境清单(ADR-0011 登记,不治理)

| # | 出境点 | 数据面 | 位置 | 归属票 |
|---|---|---|---|---|
| E1 | wf3 简历全文 → 云 LLM 评分(经 Dify/远端) | 简历全文含 PII | resume_evaluation_service / remote_service_client | L3 脱敏(C26):正则脱敏先于送云,只缩不扩 |
| E2 | KB 分块文本 → DashScope embedding(text-embedding-v1, ≤2048 tokens/条, batch 20) | 企业文档内容 | compatible_embeddings.py:38 | embedding 升代/本地化(Q18);软对齐不可得=本地化论据,记录在案 |
| E3 | 面试音视频 → DashScope ASR | 面试录音 | transcription_service.py:82-160 | 线外(不在文件提取范畴) |

## 10. 票队列与阶段

```
第一批(立即,与模块正交):
  T-a 止血①:pdfminer.six 升钉 ≥20260107(pyproject+lock+冒烟)
  T-b 止血③:文件名消毒共享函数 + email_service.py:282 / resources.py:676 接线
  T-c 金标准集建设(§8 块1,初标+抽查)——首期一切验收的根
  T-d 契约冻结评审:contracts.py 草案(§2/§4 即评审底稿)

首期模块票链(T-d 后):
  M-1 包骨架:sniff/registry/config/normalize/quality/errors + engines/{plain_text,docx,pdf 双通道} + ocr 槽 + capabilities + 单测(吃 T-c 语料)
  M-2 简历线接线:resume_parser_service 改调用 + degraded 打标 + .doc 文案 + Alembic 3 列 + wf3 双跑漂移报告 + 3 入口回归 + 负回归

Phase 2:
  P2-a OCR 开闸:rapidocr-onnx 依赖 + fonts-noto-cjk + θ 标定收口 + 在线 OCR 护栏(to_thread+信号量)
  P2-b KB-R0 三修(吃 L1 输出/[:10000] 截断/metadata 补全)→ 属收口线,待批
  P2-c documents 入库列

收口票组(后续,一批或分票):
  R-1 三调用点迁移+各自失败语义收紧(试卷终止/邮件计数/.doc 全局摘除或 C29)
  R-2 死码死依赖清理(四死方法/chains 三 import/legacy 提取器/openpyxl/xlrd/chardet/四 mime 表归一)
  R-3 前端接 capabilities(T4-1 终局)

裁决后:
  C22/C23 KB 切块与问答集;C24 Docling 引擎槽(形态默认 sidecar);C26 L3;C27 backfill/翻案;C29 soffice 槽;C28 OCRmyPDF 批

挂账事实(非决策):
  F1 生产跑数(plan 文档 SQL:各线 file_type/大小分布/扫描件估数)→ 校准 KB=50/试卷=20/邮件=25MB 限额真值(Q9 口径)、定 .doc/xlsx 触发
  F2 evaluate-auto 有无外部调用方 → 解锁 T1-5 鉴权票
```

## 11. 部署与观测(首期增量小)

- backend 镜像:首期零增重(依赖已全装);Phase 2 +onnx/模型/字体(ADR-0010 账);
- 观测:三态分布、引擎路由命中、每页耗时、degraded 率 → 接 Langfuse 观测面(迁移计划现成);告警吃斜率不吃单次;
- 限额:`MAX_FILE_SIZE`(config.py:158)复活按线注入(简历 10MB 维持现状;其余 Q9 口径,实施随对应票)。

---

*v2.2 定稿;行号会随重构漂移,引用前 grep 复核。开放项只剩两个事实票(F1/F2)与后排分支(切块/Docling/L3/backfill),无未决架构。*
