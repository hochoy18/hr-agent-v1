# 文件内容提取金标准集(Issue #49)

> 这是**验收裁判数据**,不是提取器实现。设计 v2.2 §8 块1;决策见
> `docs/design-file-extraction-v2.md`、证据见 `docs/audit-file-extraction.md`、
> 来源与 PII 政策见 `NOTICE.md`。`app/extraction` 模块由后续票 M-1/M-2 建,本目录先行落地。

提取层重构没有"对错判据"就无从收口。本集用 30 个可控样本,把 audit 里逐条实测过的
失败模式钉成**可断言的期望**:每件标了期望页态(ok/degraded/no_text 三态,§4)、
关键节文本、应命中的必选技能(喂 `resume_prescreen.match_required_skills`)、以及标注依据。

## 目录结构

```
extraction_cases/
  extraction_cases.json     # manifest(30 件,唯一裁判数据;由 build_cases.py 生成)
  cases/                    # 实体样本文件(同样由 build_cases.py 生成)
  tools/
    build_cases.py          # 生成器:文件与 manifest 同批产出,杜绝二者漂移
    repro_flip.py           # 独立核验 §2.1 碎空格技能命中翻转(现跑旧提取器+真实闸门)
  NOTICE.md                 # ResumeCollection MIT 署名 + PII 零真件政策
  README.md                 # 本文件
```

**单一事实源**:`cases/` 与 `extraction_cases.json` 都由 `tools/build_cases.py` 产出——
不要手改 manifest。要改期望,改生成器再复跑。

## 五组构成与验收目标

| 组 | 下限 | 实际 | 覆盖问题 | 关键断言 |
|---|---|---|---|---|
| `wps_fragment` | 1(翻转真件) | 5 | T0-1/T0-2 | §5 折叠后,`ex_g1_bigdata_frag_001` 必选技能「大数据开发」由旧 `False`→折叠 `True`(§2.1 翻转);`java_frag` 验真缺失技能折叠后仍判 `False`(不误伤、不误升) |
| `scan` | 5 | 6 | T2-1 | 纯位图 PDF:新包须判 `no_text`,**不得谎称 ok**;旧路径返回空。首期不跑 OCR |
| `encoding` | 4 | 6 | T2-3 | GBK/GB18030/UTF-8-BOM/UTF-16LE/Big5:编码嗅探 + BOM 剥离;旧路径 GBK 返回空、BOM 原样入库 |
| `docx` | 5 | 5 | T2-5 | 模板正文/分节/表格/空正文/文本框;空正文不得判 no_text 也不得伪造章节(anti-hallucinate);文本框盲区按**实测**标注 |
| `corrupt` | 5 | 8 | T2-2/T2-6/T1-4 | 假扩展名(`real_type≠名义类型`,sniff 纠偏)、损坏(`CorruptedSource`)、真 OLE `.doc`(`UnsupportedFormat`+收紧文案) |

聚合质量取页级最差(§4)。错误分两类:`UnsupportedFormat`(类型根本不支持,如 PNG/OLE .doc)
vs `CorruptedSource`(声明的类型对但字节坏了,如空/截断/坏头 PDF)。

## 重新生成

> build-only 依赖统一在 **`backend/pyproject.toml` 的 `[dependency-groups].build`**
> (`reportlab==5.0.0`)——不再有独立的 `requirements-build.txt`。`Pillow` / `python-docx`
> 本就是 `[project.dependencies]` 运行时依赖,`uv sync` 时已就位。
> (钉 5.0.0:reportlab≥5.1 会把 pillow 抬到 ≥13,与运行时 `pillow==12.0.0` 冲突。)

```bash
cd backend
# 方式 A(推荐):后端 venv + build 组
uv sync --group build          # 在运行时依赖之上补装 reportlab
CJK_TTF=/System/Library/Fonts/Supplemental/Arial\ Unicode.ttf \
PYTHONPATH="$(pwd)" .venv/bin/python \
    evals/extraction_cases/tools/build_cases.py [--source <ResumeCollection 目录>]

# 方式 B:不用 uv 的干净 venv(手动装与 build 组等价的三件)
python -m venv /tmp/build312 && /tmp/build312/bin/pip install \
    reportlab==5.0.0 pillow python-docx
CJK_TTF=/System/Library/Fonts/Supplemental/Arial\ Unicode.ttf \
PYTHONPATH="$(pwd)" /tmp/build312/bin/python \
    evals/extraction_cases/tools/build_cases.py

# 只重建某组
.venv/bin/python evals/extraction_cases/tools/build_cases.py --group g1
```

- `--source` 指向已 clone 的 [ResumeCollection](https://github.com/mmmlllnnn/ResumeCollection):
  拷 2 份真实模板 .docx + 1 份真 OLE .doc 增强代表性;缺省用自包含构造件(功能等价)。
- `--skip-copy`:即便有 `--source` 也只纯构造(跨机器可复现)。

## manifest 字段速查(每件)

- `id` `ex_g<组>_<语义>_<序号>`;`group`;`spotlight`(用户抽查组:碎空格/扫描)。
- `file` `cases/…`;`declared_ext`;`declared_mime`(**旧 file_utils 按扩展名**猜测,非魔数——T2-6 盲区即在此)。
- `real_type` / `real_magic` / `size_bytes`:现读字节嗅探(§4 镜像),`real_magic`=首 8 字节 hex。
- `expected`:
  - `outcome: quality` → `quality`(三态)+ `pages[{index,quality}]`;
  - `outcome: error` → `error`(UnsupportedFormat|CorruptedSource)+ `message`。
- `key_sections`(应出现文本)/ `absent_sections`(不应出现)/ `expected_skill_hits`(True|False|None)。
- `hard_conditions`{min_degree,min_years,required_skills}(喂闸门用)。
- `flip_evidence`{old_extract_head,normalized_head,per_skill{skill:{old,normalized}}}(仅 g1 翻转件)。
- `encoding`(g3 件)、`basis`(标注依据)、`repro`(复跑命令)、`normalize_notes`(裁定说明)、`tags`。

## 并存期双跑契约(M-1/M-2 消费本集的方式)

设计 §3:并存期 `text_utils`(旧)与 `app/extraction`(新)**共用本集作裁判**。分工:

1. **`expected.*`(quality/error)是"新包应然"**——旧 `text_utils` **无三态、无错误分类**,
   旧路径跑不出 `no_text`/`CorruptedSource`,这不是旧路径 bug,是它根本不具备该契约。
   新包(M-1)落地后须逐件命中这些 `expected`。
2. **`flip_evidence` 是"旧→新行为差"**——它是唯一两侧都能实测、且必须**不一致**的证据:
   旧路径技能 `False`(误杀),折叠后 `True`。M-2 简历线换 `extract_bytes` 后,过闸结果必须
   等于 `normalized` 侧;`repro_flip.py` 现跑钉住这一点。
3. **技能命中 100%、误杀 0、三态判定 ≥95%**(§8 块2)在 M-2 双跑时按本集全量核对;
   阈值不达**停下出报告**,不自动切。

`repro_flip.py` 只核验 (2);(1)(3) 待 `app/extraction` 存在后由 M-2 的双跑测试吃本集断言
(负回归:`enhanced_document_service`/`agent_service`/`transcription_service`/`document_service`
的 import 链不得出现 `app.extraction`,§3)。

## 校验

```bash
cd backend
# 结构与真实性(文件存在、real_type 不漂移、契约形状、下限、PII 守卫)+ 翻转可复现
.venv/bin/python -m pytest tests/test_evals_extraction_cases.py -v

# 单独跑翻转核验(等价 pytest 里的翻转断言,便于人工抽查)
PYTHONPATH="$(pwd)" .venv/bin/python evals/extraction_cases/tools/repro_flip.py
```

## 已知边界 / 后续票

- 真 OLE `.doc` 的代表性依赖 macOS `textutil`;非该环境时该件为 OLE 魔数构造桩(sniff 判定等价)。
- `.doc` 终局(转换 vs 摘除)、OFD、转曲 PDF 的 OCR 开闸,均在 §10 队列,不在本票。
- 扫描件 `no_text` 首期只验"不谎称 ok",OCR 实跑归 Phase 2(ADR-0010)。
