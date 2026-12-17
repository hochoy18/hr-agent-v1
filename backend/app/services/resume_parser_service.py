"""
简历文件解析服务：用于从各种文件格式中提取文本的简历解析服务
    校验文件格式和大小，支持 txt、pdf、doc、docx 等格式提取文本，并返回文件基本信息，如文件名、大小、hash、MIME 类型。
    是简历评价的前置能力

提取实现(Issue #56 M-2b / ADR-0009):简历线单点切到 ``app.extraction.extract_bytes``。
    - ``extract_text_from_file`` 签名与「对上游返回 str」不变(其内部由旧的
      text_utils 换成本包的 ``extract_resume``);并存期 ``text_utils.extract_text_content``
      本体一字未动,旧 PyPDF2 链照旧服务其余四线(负回归断言钉住)。
    - 对上层暴露的 ``extraction_columns`` 与 ``has_extracted_content`` 只吃/回传纯
      Python 类型,服务层无需 import 本包即可落库 §7 三列并保持「空件判空→400」
      旧语义(判空须剥规整页码哨兵,见该函数)(简历线的服务/路由之外不得出现该包)。
    - **惰性 import**:#56 负回归同时要求 ①本文件 import ``app.extraction``、
      ②``agent_service`` 的 import 链(经 resume_evaluation_service → 本文件)不含
      该包。二者只有在「import 发生在调用时、而非模块加载时」才并存——故本包
      的运行时 import 下沉进 ``extract_resume`` 方法体(类型注解走 TYPE_CHECKING,
      不在运行时求值)。``grep 'from app.extraction'`` 仍命中本文件,符合票面口径。
"""
from __future__ import annotations

import logging
import os
import hashlib
import re
import tempfile
import dataclasses
from typing import TYPE_CHECKING, Any, BinaryIO, Dict, Tuple, Optional
from uuid import UUID
import mimetypes

if TYPE_CHECKING:  # 仅类型:运行时不触发 app.extraction 加载(见模块 docstring 惰性 import)
    from app.extraction import ExtractionResult

logger = logging.getLogger(__name__)

# 新链规整后的页码哨兵(design v2.2 §5;app/extraction/normalize.py 的输出契约):
# 每页正文前注入 ``<<<page:n>>>`` 标记。判断「有无正文」前必须剥掉,否则纯哨兵串
# 永远非空,会把空简历放进评分链(切换前旧链无哨兵,判空即 400)。
_PAGE_SENTINEL_RE = re.compile(r"<<<page:\d+>>>")


class ResumeParserService:
    """用于解析简历文件和提取文本内容的服务"""
    
    SUPPORTED_EXTENSIONS = {'.pdf', '.txt', '.doc', '.docx', '.md', '.markdown'}
    SUPPORTED_MIME_TYPES = {
        'application/pdf',
        'text/plain',
        'text/markdown',
        'application/msword',
        'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
    }

    def __init__(self):
        self.max_file_size = 10 * 1024 * 1024  # 10MB
    
    def validate_file(self, filename: str, file_size: int) -> Tuple[bool, str]:
        """验证文件是否符合要求"""
        # 检查文件大小
        if file_size > self.max_file_size:
            return False, f"文件大小超过限制 ({self.max_file_size / 1024 / 1024}MB)"
        
        # 检查文件扩展名
        _, ext = os.path.splitext(filename.lower())
        if ext not in self.SUPPORTED_EXTENSIONS:
            return False, f"不支持的文件格式。支持的格式: {', '.join(self.SUPPORTED_EXTENSIONS)}"
        
        return True, "文件验证通过"

    async def extract_resume(self, file_content: bytes, filename: str) -> ExtractionResult:
        """简历线提取主入口:调 ``app.extraction.extract_bytes`` 拿完整结果。

        设计 §2 异步纪律:T4-4 在简历线根治——不再写临时文件(旧同步 IO),
        直接把内存 bytes 交给 ``extract_bytes``,其内部同步 IO 一律经
        ``asyncio.to_thread`` 下推,事件循环不阻塞(批筛混坏件不炸的前提)。

        错误分文案(#50 errors 分界,不被单一异常吞掉区分度):
        - ``UnsupportedFormat`` → 能力边界(如 OLE .doc/图片件):抛 ``ValueError``,
          沿用包内文案(§3 首期唯一用户可见变化:.doc「老版 .doc 暂不支持,请另存为
          .docx」);端点既有 ``ValueError→400`` 通道原样承接,状态不变。
        - ``CorruptedSource`` → 本体损坏(空/坏头/截断):回放旧文案
          「无法从文件中提取到有效内容」——旧链对坏件返回空串、由服务判空抛此句,
          #56 AC「其余扩展名行为与切换前一致」要求用户可见文案不变(仍 400;
          首期唯一用户可见变化 = .doc)。

        其余未预期异常原样上抛(真实 bug 归 500,不伪装成用户输入错误)。
        """
        # 惰性 import(见模块 docstring):把 app.extraction 的加载压到真正调用提取时,
        # 使 agent_service(→ resume_evaluation_service → 本模块)的 import 链不含该包。
        from app.extraction import (
            CorruptedSource,
            UnsupportedFormat,
            extract_bytes,
        )
        try:
            return await extract_bytes(file_content, filename=filename)
        except UnsupportedFormat as e:
            logger.warning("简历格式不支持(%s): %s", filename, e)
            raise ValueError(str(e) or "不支持的文件格式")
        except CorruptedSource as e:
            # 文案回放旧链(见 docstring):坏件用户可见行为切换前后逐字一致。
            logger.warning("简历源损坏(%s): %s", filename, e)
            raise ValueError("无法从文件中提取到有效内容")

    def extraction_columns(self, result: ExtractionResult) -> Dict[str, Any]:
        """把 ``ExtractionResult`` 折叠成 §7 三列的**纯 Python 值**(供服务落库)。

        本方法是简历线解释提取契约的唯一落点:返回的 dict 只含 str/None/dict,
        服务层无需 import ``app.extraction`` 即可写 ORM 列(grep 负回归的成立前提)。

        - ``extraction_quality``:整体三态(= ``aggregate_quality`` 取最差)。
        - ``extraction_engine``:产正文的引擎名按页首次出现序去重、逗号连接
          (如 PDF 主通道 + degraded 页换备通道 → ``pypdfium,pdfplumber``)。
        - ``extraction_meta``:``ExtractionMeta`` 五字段的 JSON 形态(schema_version/
          extraction_version/engine_versions/sniffed_type/warnings)。
        """
        engines: list = []
        for page in result.pages:
            if page.engine and page.engine not in engines:
                engines.append(page.engine)
        return {
            "extraction_quality": result.quality.value,
            "extraction_engine": ",".join(engines) or None,
            "extraction_meta": dataclasses.asdict(result.meta),
        }

    @staticmethod
    def has_extracted_content(text: str) -> bool:
        """剥掉页码哨兵后正文是否仍有实质内容(空→调用方按旧链语义 400)。

        纯函数、只吃 str:服务层据此判空即保住「坏件/空件行为与切换前一致」,
        而无需 import ``app.extraction``(负回归 grep 纪律)。
        """
        return bool(_PAGE_SENTINEL_RE.sub(" ", text).strip())

    async def extract_text_from_file(self, file_content: bytes, filename: str) -> str:
        """从文件中提取文本内容(简历线;对上游返回 str 不变,#56 AC)。

        内部改调本包 ``extract_resume``(→ ``app.extraction.extract_bytes``),不再
        经旧的 ``text_utils.extract_text_content``。评价链需 quality/meta 时直接调
        ``extract_resume``;仅需正文的调用点走本方法。
        """
        result = await self.extract_resume(file_content, filename)
        return result.text

    async def _extract_from_txt(self, file_content: bytes) -> str:
        """从TXT文件提取文本"""
        try:
            # 尝试不同的编码
            encodings = ['utf-8', 'utf-16', 'gbk', 'gb2312', 'big5', 'latin-1']
            
            for encoding in encodings:
                try:
                    return file_content.decode(encoding)
                except UnicodeDecodeError:
                    continue
            
            # 如果所有编码都失败，使用utf-8并忽略错误
            return file_content.decode('utf-8', errors='ignore')
            
        except Exception as e:
            logger.error(f"TXT文件解析失败: {e}")
            raise

    async def _extract_from_pdf(self, file_content: bytes) -> str:
        """从PDF文件提取文本"""
        try:
            # 使用PyPDF2或pdfplumber库
            import PyPDF2
            import io
            
            pdf_reader = PyPDF2.PdfReader(io.BytesIO(file_content))
            text_content = []
            
            for page in pdf_reader.pages:
                page_text = page.extract_text()
                if page_text:
                    text_content.append(page_text)
            
            return '\n'.join(text_content)
            
        except ImportError:
            # 如果没有安装PyPDF2，尝试使用pdfplumber
            try:
                import pdfplumber
                import io
                
                with pdfplumber.open(io.BytesIO(file_content)) as pdf:
                    text_content = []
                    for page in pdf.pages:
                        text = page.extract_text()
                        if text:
                            text_content.append(text)
                    
                    return '\n'.join(text_content)
                    
            except ImportError:
                logger.error("PDF解析库未安装，请安装 PyPDF2 或 pdfplumber")
                raise Exception("PDF解析功能不可用，请联系管理员")
                
        except Exception as e:
            logger.error(f"PDF文件解析失败: {e}")
            raise Exception(f"PDF文件解析失败: {str(e)}")

    async def _extract_from_doc(self, file_content: bytes) -> str:
        """从DOC文件提取文本"""
        try:
            # 写入临时文件
            with tempfile.NamedTemporaryFile(suffix='.doc', delete=False) as temp_file:
                temp_file.write(file_content)
                temp_file_path = temp_file.name

            try:
                # 优先使用 textract（跨平台，支持DOC）
                try:
                    import textract
                    text_bytes = textract.process(temp_file_path)
                    # 尝试多编码解码，避免中文乱码
                    decoded = None
                    for enc in ['utf-8', 'utf-16', 'gbk', 'gb2312', 'big5', 'latin-1']:
                        try:
                            decoded = text_bytes.decode(enc)
                            break
                        except Exception:
                            continue
                    if decoded is None:
                        decoded = text_bytes.decode('utf-8', errors='ignore')
                    text = decoded.strip()
                    if text:
                        return text
                except ImportError:
                    logger.warning("未安装textract，尝试其他方式解析DOC")
                except Exception as e:
                    logger.warning(f"textract解析DOC失败: {e}")

                # Windows 环境下尝试使用 Word COM 自动化
                try:
                    import win32com.client  # type: ignore
                    word = win32com.client.Dispatch("Word.Application")
                    word.Visible = False
                    doc = word.Documents.Open(temp_file_path)
                    # 保存为临时txt
                    temp_txt_path = temp_file_path + ".txt"
                    wdFormatText = 2
                    doc.SaveAs(temp_txt_path, FileFormat=wdFormatText)
                    doc.Close(False)
                    word.Quit()
                    # 读取时尝试多编码，避免中文乱码
                    text = None
                    for enc in ['utf-8', 'utf-16', 'gbk', 'gb2312', 'big5', 'latin-1']:
                        try:
                            with open(temp_txt_path, "r", encoding=enc) as f:
                                content = f.read().strip()
                                if content:
                                    text = content
                                    break
                        except UnicodeDecodeError:
                            continue
                        except Exception:
                            continue
                    if text is None:
                        with open(temp_txt_path, "r", encoding="utf-8", errors="ignore") as f:
                            text = f.read().strip()
                    os.unlink(temp_txt_path)
                    if text:
                        return text
                except ImportError:
                    logger.warning("未安装pywin32，跳过Word COM方式")
                except Exception as e:
                    logger.warning(f"Word COM方式解析DOC失败: {e}")

                # 如果系统安装了 antiword，尝试调用（强制UTF-8输出）
                try:
                    import subprocess
                    result = subprocess.run(
                        ["antiword", "-m", "UTF-8", temp_file_path],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        check=False
                    )
                    # 先按多编码尝试解码stdout
                    text = None
                    for enc in ['utf-8', 'utf-16', 'gbk', 'gb2312', 'big5', 'latin-1']:
                        try:
                            text = result.stdout.decode(enc).strip()
                            if text:
                                break
                        except Exception:
                            continue
                    if text is None:
                        text = result.stdout.decode('utf-8', errors='ignore').strip()
                    if result.returncode == 0 and text:
                        return text
                    else:
                        logger.warning(f"antiword解析失败: {result.stderr.decode('utf-8', errors='ignore')}")
                except Exception as e:
                    logger.warning(f"调用antiword解析DOC失败: {e}")

                # 所有方式失败
                raise Exception("DOC文件解析失败：缺少可用的解析器，请安装textract或pywin32/antiword")

            finally:
                os.unlink(temp_file_path)

        except Exception as e:
            logger.error(f"DOC文件解析失败: {e}")
            raise Exception(f"DOC文件解析失败: {str(e)}")

    async def _extract_from_docx(self, file_content: bytes) -> str:
        """从DOCX文件提取文本"""
        try:
            from docx import Document
            import io
            
            # 从字节流创建Document对象
            doc = Document(io.BytesIO(file_content))
            
            # 提取所有段落的文本
            text_content = []
            for paragraph in doc.paragraphs:
                if paragraph.text.strip():
                    text_content.append(paragraph.text)
            
            # 提取表格中的文本
            for table in doc.tables:
                for row in table.rows:
                    for cell in row.cells:
                        if cell.text.strip():
                            text_content.append(cell.text)
            
            return '\n'.join(text_content)
            
        except ImportError:
            logger.error("DOCX解析库未安装，请安装 python-docx")
            raise Exception("DOCX文件解析功能不可用，请联系管理员")
            
        except Exception as e:
            logger.error(f"DOCX文件解析失败: {e}")
            raise Exception(f"DOCX文件解析失败: {str(e)}")

    def get_file_info(self, filename: str, file_content: bytes) -> dict:
        """获取文件基本信息"""
        file_size = len(file_content)
        file_hash = hashlib.sha256(file_content).hexdigest()
        _, ext = os.path.splitext(filename.lower())
        
        return {
            'filename': filename,
            'file_type': ext.lstrip('.'),
            'file_size': file_size,
            'file_hash': file_hash,
            'mime_type': mimetypes.guess_type(filename)[0]
        }