"""提取引擎包(Issue #53 M-1a / 设计 v2.2 §2)。

首期两颗:``plain_text``(txt/md 编码链)、``docx``(现状 docx 逻辑拷贝入包)。
M-1b(#54)追加 ``pdf`` 双通道并预留 ``ocr.py`` 占位槽(不引依赖)。

纪律:引擎只依赖 stdlib+三方,不 import ``app.*``;异常按 errors.py 语义映射
(坏容器=CorruptedSource,能力外/垃圾=UnsupportedFormat)。
"""
