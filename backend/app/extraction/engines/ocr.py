"""OCR 引擎**槽位**(Issue #53 M-1a 占位;设计 v2.2 §2/§9,开闸归 P2-a)。

本文件是刻意留空的槽:首期(image_png/image_jpg)链为空,扫描件在管道即判
UnsupportedFormat(§3 文案「暂不支持图片型文件(首期无 OCR)」),**不得**
在这里放任何可用的 OCR 实现或依赖(rapidocr+onnx、fonts-noto-cjk 均在
Phase 2 开闸票进 pyproject,§8「首期新增依赖 = 0」)。

P2-a 接线时的契约(勿提前投机实现):
- 实现 Engine Protocol(name="ocr";can_handle: image_png/image_jpg,
  以及 PDF 无文本层时的页图通道——届时由 pdf 引擎产页图还是本引擎直读,
  在开闸票上定);
- 在线护栏同票落地:to_thread + 信号量(§9),坏图按 errors.py 分界抛
  CorruptedSource,页态无字证据走 quality θ(no_text 需 images>0)。
"""
