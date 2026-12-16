# 提取引擎选型:许可干净自托管组(pypdfium2/pdfplumber/RapidOCR),PyMuPDF/marker/云出局

Status: accepted(2026-12-16)

提取主链 = **pypdfium2(主通道)→ pdfplumber(回退通道)+ RapidOCR(onnx,首期仅接口槽)+ charset-normalizer(编码嗅探)+ 文本规整层**;迁出 PyPDF2(上游冻结不再维护 + CJK 逐字插空格在真实 WPS 简历上实证误杀闸门,uploads/ 样本对照 pdfplumber 干净)。选型驱动 = 许可干净(MIT/Apache/BSD/MPL,无商用门槛)且**提取环节零出境**(PII 数据主权,适用面见 ADR-0011)。

## Considered Options

- **PyMuPDF**:技术最强(解析+OCR+版面一体)但 AGPL,商用传染性,被许可一票否。
- **marker**:OpenRAIL 许可带 $5M ARR 权重门槛,公司营收面未知,不赌。
- **云 OCR/文档智能**(阿里/百度等):出境与零出境冲突,出局。
- **Docling**:入选但**降级为 KB 线评估票**——带 torch 2–3GB,首期捆绑必拖垮;将来以引擎槽进(形态默认 sidecar,ADR-0008)。
- **OCRmyPDF**:批处理脚本专用(MPL,ghostscript 链),不进在线请求路径。
- **Unstructured/Dify 原生解析**:许可或能力(无 OCR)不合格,出局。

## Consequences

- pdfminer.six(pdfplumber 底层)升钉 ≥20260107:**CVE-2025-64512**(CMap pickle 反序列化,恶意 PDF→RCE;简历上传/邮件附件正是敌意输入面)——首批止血票,不等模块。
- 换引擎会移分数分布(P13):金标准新旧双跑+漂移闸是切换票的强制义务(ADR-0009),不是可选加固。
- backend 镜像增重:onnxruntime+RapidOCR 模型(+60–80MB,Apache 码+模型)、Dockerfile `fonts-noto-cjk`——缺中文字体时 OCR 出字为空而链路全绿(P2 实证坑),字体包是验收项不是装包顺手事。
- charset-normalizer 接替 chardet(后者 LGPL,死码清理票一并摘,但首期不动依赖清单——Q4 裁决)。
