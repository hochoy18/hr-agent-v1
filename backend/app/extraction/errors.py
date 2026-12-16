"""提取错误语义(Issue #50 T-d / 设计 v2.2 §2·§3;分界由金标准 #49 g5 组钉死)。

两类错误**语义分离**,不得互相继承、不得合并 catch 后丢失区分
(#49 manifest 的 expected.error 值域 = UnsupportedFormat | CorruptedSource):

- ``UnsupportedFormat``:能力边界——真实类型不在能力清单,或引擎链耗尽仍无正文
  (例:OLE .doc、PNG 冒充 PDF、垃圾流)。文件本体没坏,是这期不支持它。
  调用方处置:请用户换格式(§3 .doc 文案「老版 .doc 暂不支持,请另存为 .docx」);
  对同一文件重试无意义。
- ``CorruptedSource``:文件本体损坏——类型在能力清单内,但无法从内容还原合法结构
  (例:空文件、坏头部、截断流)。调用方处置:请用户重新导出/重新上传,
  一次干净的重传可能就好。

接线票(M-2)按类型分文案(400),不得用单一异常吞掉区分度。
"""
from __future__ import annotations


class ExtractionError(Exception):
    """app/extraction 错误基类:调用方兜底捕这个,而不是捕 ``Exception``。"""


class UnsupportedFormat(ExtractionError):
    """真实类型不在能力清单 / 引擎链耗尽(能力边界,非文件损坏)。"""


class CorruptedSource(ExtractionError):
    """文件本体损坏(空/坏头/截断等),支持的引擎也无法完成提取。"""
