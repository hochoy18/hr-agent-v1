# 提取层双跑三断言报告(Issue #55 · 设计 v2.2 §8 块2)

- 生成时间:2026-12-17T00:26:45+08:00
- 金标准:/Users/cai.he/Desktop/AI/202607_智泊/直播/HR-Agent/codes/hr-agent-v2/hr-agent-v1/backend/evals/extraction_cases(manifest v1,30 件)
- 新包:app.extraction v0.1.0;旧线:text_utils.extract_text_content(PyPDF2 3.0.1 / docx2txt / utf-8 硬读)
- 复跑:`cd backend && .venv/bin/python scripts/extraction_dual_run.py`

## 停线阈值(硬钉在 `scripts/extraction_dual_run.py`,改阈值须回票裁决)

| 断言 | 阈值 | 实测 | 判定 |
|---|---|---|---|
| ① 技能命中率 | ≥ 100.00% | 100.00%(16/16) | ✅ |
| ② 误杀(文件级+技能级) | ≤ 0 | 0(文件级 0 + 技能级 0) | ✅ |
| ③ 三态判定正确率(聚合+逐页) | ≥ 95.00% | 100.00%(24/24) | ✅ |
| 附:错误分类合同(6 件 error) | 逐字命中 | 6/6 | ✅ |
| 附:key/absent_sections 合同 | 0 违例 | 违例 0 条 | ✅ |

## 双跑要点

- 救援件(旧线空文本 → 新包出正文):6 件——T0-1/T2-3 治愈方向的直接证据;
- 技能三值全对账不符(参考项,不停线):0 条(True→False 子集已计入断言②);
- 误杀/未命中/合同违例明细见下;**并存期旧 text_utils 一字不动**(ADR-0009),
  本报告的旧侧数据仅作行为差证据,不构成对旧线的修复义务。

## 逐件明细

| case | 组 | 期望态/错误 | 旧线字符 | 新包态 | 三态一致 | 技能(期望→新实测) | 备注 |
|---|---|---|---|---|---|---|---|
| ex_g1_backend_java_frag_002 | wps_fragment | degraded | 303 | degraded | ✅ | Java:T→T; Spring:T→T; Golang:F→F |  |
| ex_g1_bigdata_frag_001 | wps_fragment | degraded | 339 | degraded | ✅ | 大数据开发:T→T; Spark:T→T; Golang:F→F |  |
| ex_g1_clean_control_004 | wps_fragment | ok | 240 | ok | ✅ | 大数据开发:T→T |  |
| ex_g1_frontend_frag_003 | wps_fragment | degraded | 216 | degraded | ✅ | React:T→T; 大数据开发:F→F |  |
| ex_g1_mojibake_degraded_005 | wps_fragment | degraded | 326 | degraded | ✅ | 大数据开发:T→T |  |
| ex_g2_g2_scan_cn_resume_scan | scan | no_text | 0 | no_text | ✅ | — |  |
| ex_g2_g2_scan_cover_scan | scan | no_text | 0 | no_text | ✅ | — |  |
| ex_g2_g2_scan_en_resume_scan | scan | no_text | 0 | no_text | ✅ | — |  |
| ex_g2_g2_scan_lowdpi_scan | scan | no_text | 0 | no_text | ✅ | — |  |
| ex_g2_g2_scan_multipage_scan | scan | no_text | 0 | no_text | ✅ | — |  |
| ex_g2_g2_scan_rotated_scan | scan | no_text | 0 | no_text | ✅ | — |  |
| ex_g3_big5_006 | encoding | ok | 0 | ok | ✅ | — | 救援✅ |
| ex_g3_gb18030_002 | encoding | ok | 0 | ok | ✅ | 大数据开发:T→T | 救援✅ |
| ex_g3_gbk_001 | encoding | ok | 0 | ok | ✅ | 大数据开发:T→T | 救援✅ |
| ex_g3_utf16le_005 | encoding | ok | 0 | ok | ✅ | 大数据开发:T→T | 救援✅ |
| ex_g3_utf8_004 | encoding | ok | 240 | ok | ✅ | 大数据开发:T→T |  |
| ex_g3_utf8bom_003 | encoding | ok | 240 | ok | ✅ | 大数据开发:T→T |  |
| ex_g4_empty_004 | docx | ok | 0 | ok | ✅ | — |  |
| ex_g4_sections_authored_002 | docx | ok | 83 | ok | ✅ | Spark:T→T |  |
| ex_g4_table_003 | docx | ok | 35 | ok | ✅ | — |  |
| ex_g4_template_backend_001 | docx | ok | 2160 | ok | ✅ | Java:T→T |  |
| ex_g4_textbox_005 | docx | ok | 33 | ok | ✅ | 大数据开发:T→T |  |
| ex_g5_empty_pdf_007 | corrupt | error:CorruptedSource | 0 | CorruptedSource(raise) | — | — |  |
| ex_g5_fake_doc_is_docx_002 | corrupt | ok | 0 | ok | ✅ | Spark:T→T | 救援✅ |
| ex_g5_fake_header_pdf_008 | corrupt | error:CorruptedSource | 0 | CorruptedSource(raise) | — | — |  |
| ex_g5_fake_pdf_is_png_003 | corrupt | error:UnsupportedFormat | 0 | UnsupportedFormat(raise) | — | — |  |
| ex_g5_fake_txt_is_pdf_004 | corrupt | ok | 0 | ok | ✅ | — | 救援✅ |
| ex_g5_garbage_as_docx_006 | corrupt | error:UnsupportedFormat | 0 | UnsupportedFormat(raise) | — | — |  |
| ex_g5_real_doc_unsupported_001 | corrupt | error:UnsupportedFormat | 0 | UnsupportedFormat(raise) | — | — |  |
| ex_g5_truncated_pdf_005 | corrupt | error:CorruptedSource | 0 | CorruptedSource(raise) | — | — |  |

## 结论

**三断言全过(含错误分类/sections 合同零违例)→ 本闸放行,可进 wf3 漂移闸**;最终「放行 M-2b」结论与票评论回填以漂移闸报告一并裁定(Issue #55 AC)。
