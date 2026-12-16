"""落盘文件名消毒(Issue #48 止血 T-b / 审计 T1-1 / 设计 v2.2 §10 第一批)。

三条接缝,对应票面 AC:

  1. 共享函数 ``sanitize_upload_filename``:剥路径分隔符、``..``、绝对路径前缀、
     空字节、控制字符;消毒后为空给兜底名。放 ``app.utils.file_utils``,
     不 import ``app.extraction``(与模块票正交,ADR-0009)。
  2. 邮件附件线 ``EmailFetchService.fetch_recent_attachments`` 端到端:
     恶意附件名全部落在用户目录内,正常中文名不回归。
  3. 试卷文档线 ``_save_exam_source_document`` 端到端:同类用例无逃逸,
     sha256 去重与 ``_N`` 唯一名行为不变。

落盘路径用消毒名;业务记录(original_filename / 评价调用)仍存原名——
「除消毒外业务逻辑一字不动」。
"""
from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.services.email_service as email_service_module
from app.agent.chains.resources import _AgentServiceResourcesMixin
from app.core.config import settings
from app.models import Document, ResumeEvaluation  # noqa: F401  (注册全部模型映射,关系解析)
from app.models.email_config import EmailConfig, EmailFetchLog
from app.utils.file_utils import sanitize_upload_filename


class TestSanitizeUploadFilename:
    """纯函数单测:消毒语义 = basename(POSIX+Windows 分隔符) + 控制字符剔除 + 空→兜底。"""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            # 相对路径穿越:取最后一段
            ("../../x.pdf", "x.pdf"),
            ("..\\..\\x.pdf", "x.pdf"),
            ("a/b/../../c.docx", "c.docx"),
            # 绝对路径前缀
            ("/etc/passwd", "passwd"),
            ("/tmp/abs_escape.pdf", "abs_escape.pdf"),
            ("C:\\Windows\\System32\\evil.exe", "evil.exe"),
            # 整名就是点号路径 → 兜底
            ("..", "unnamed_file"),
            ("...", "unnamed_file"),
            (".", "unnamed_file"),
            ("///", "unnamed_file"),
            ("", "unnamed_file"),
            (None, "unnamed_file"),
            # 空字节:剥离后保留其余部分
            ("x\x00.pdf", "x.pdf"),
            ("\x00", "unnamed_file"),
            # 控制字符(换行/制表/DEL)剥离
            ("ev\nil\t.pdf\x7f", "evil.pdf"),
            # 首尾空格与点号剥离
            ("  简历.pdf  ", "简历.pdf"),
            (".hidden.pdf", "hidden.pdf"),
            # 正常中文名:消毒恒等,不回归
            ("张三-简历.pdf", "张三-简历.pdf"),
            ("笔试题库 参考文档V2.docx", "笔试题库 参考文档V2.docx"),
            # 扩展名内含点不误伤
            ("v1.2.3.pdf", "v1.2.3.pdf"),
        ],
    )
    def test_malicious_and_normal_names(self, raw: str, expected: str) -> None:
        assert sanitize_upload_filename(raw) == expected

    def test_custom_fallback(self) -> None:
        assert sanitize_upload_filename("../../", fallback="attachment") == "attachment"

    def test_overlong_name_truncated_with_extension_kept(self) -> None:
        name = sanitize_upload_filename("a" * 300 + ".pdf")
        assert len(name) <= 255
        assert name.endswith(".pdf")

    def test_overlong_cjk_name_truncated_to_utf8_bytes_not_chars(self) -> None:
        # 盘上限是 255 UTF-8 字节:260 个中文 = 780 字节,按字符截会漏
        name = sanitize_upload_filename("简" * 260 + ".pdf")
        assert len(name.encode("utf-8")) <= 255
        assert name.endswith(".pdf")
        assert name.strip(" .") == name and name  # 截断不得引入首尾点/空格、不得截空

    def test_overlong_pathological_extension_stays_within_bytes(self) -> None:
        name = sanitize_upload_filename("a." + "x" * 300)
        assert len(name.encode("utf-8")) <= 255
        assert name

    def test_result_never_contains_path_separators_or_control_chars(self) -> None:
        tricky = "\x00../../C:\\x\x01/..passwd\x7f"
        out = sanitize_upload_filename(tricky)
        assert "/" not in out and "\\" not in out
        assert out == out.strip(" .")
        assert all(ord(ch) >= 32 and ord(ch) != 127 for ch in out)


# ---------------------------------------------------------------------------
# 接缝②:邮件附件线 fetch_recent_attachments 端到端
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def session() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(EmailFetchLog.__table__.create)
        await conn.run_sync(ResumeEvaluation.__table__.create)
        await conn.run_sync(Document.__table__.create)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as db:
        yield db
    await engine.dispose()


def _install_fake_mailbox(monkeypatch: pytest.MonkeyPatch, attachments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """假 EmailReader:单封主题含「简历」的邮件,携带给定附件。返回评价调用记录列表。"""

    eval_calls: List[Dict[str, Any]] = []

    class FakeMsg:
        subject = "简历投递"
        # attachments 直接给 list[dict],与 EmailReader.get_email 的解析产物同形

        def __init__(self) -> None:
            self.attachments = attachments

    class FakeReader:
        def __init__(self, cfg) -> None:
            self.cfg = cfg
            # 真实 EmailReader 连接后挂 imaplib 连接对象;服务层 debug 日志会读
            # reader.connection 属性本身,给个壳避免 AttributeError 改变流程。
            self.connection = SimpleNamespace(state="logged")

        def connect(self) -> bool:
            return True

        def select_folder(self, name: str) -> bool:
            return True

        def search_emails(self, criteria: List[str]) -> List[str]:
            return ["101"]

        def get_email(self, msg_id: str) -> FakeMsg:
            return FakeMsg()

        def disconnect(self) -> None:
            return None

    class RecordingEvalService:
        def __init__(self, db) -> None:
            self.db = db

        async def evaluate_resume_auto(self, **kwargs) -> None:
            eval_calls.append(kwargs)

    monkeypatch.setattr(email_service_module, "EmailReader", FakeReader)
    monkeypatch.setattr(email_service_module, "_resume_evaluation_service", lambda: RecordingEvalService)
    return eval_calls


def _make_email_config() -> EmailConfig:
    return EmailConfig(
        id=uuid.uuid4(),
        name="t48",
        email="recruiter@example.com",
        imap_server="localhost",
        imap_port=993,
        imap_ssl=True,
        password="secret",
    )


class TestEmailAttachmentLine:
    @pytest.mark.asyncio
    async def test_malicious_attachment_names_land_inside_user_dir(
        self, session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user_dir = tmp_path / "email_attachments" / "u1"
        outside = tmp_path / "outside"
        outside.mkdir()

        names = [
            "../../x.pdf",
            "/etc/passwd",
            str(outside / "abs_escape.pdf"),  # 绝对路径指向用户目录之外
            "x\x00.pdf",  # 空字节
            "ev\nil\t.pdf\x7f",  # 控制字符 + DEL
            "..",
            "..\\..\\win.pdf",
        ]
        attachments = [{"filename": n, "content": f"payload-{i}".encode()} for i, n in enumerate(names)]
        eval_calls = _install_fake_mailbox(monkeypatch, attachments)

        svc = email_service_module.EmailFetchService(session)
        log = await svc.fetch_recent_attachments(
            _make_email_config(), create_by=uuid.uuid4(), subject_keyword=["简历"], output_dir=user_dir
        )

        assert log.status == "success"
        assert log.resumes_extracted == len(names)

        # 无逃逸:tmp_path 下一切文件都在用户目录内;绝对目标未被写出
        written = sorted(p for p in tmp_path.rglob("*") if p.is_file())
        assert written, "应有落盘文件"
        for p in written:
            assert user_dir in p.parents, f"{p} 逃逸出用户目录"
        assert not (outside / "abs_escape.pdf").exists()

        # 消毒命名符合预期;消毒后同名者经唯一性循环得到 _1 后缀
        expected = [
            "x.pdf",  # ../../x.pdf
            "passwd",  # /etc/passwd
            "abs_escape.pdf",  # 绝对路径取基名
            "x_1.pdf",  # x\x00.pdf 消毒后与第 1 个同名 → 唯一后缀
            "evil.pdf",  # 控制字符剥离
            "unnamed_file",  # ".." 消毒后为空 → 兜底名
            "win.pdf",  # Windows 分隔符
        ]
        assert sorted(p.name for p in written) == sorted(expected)

        # 内容一一对应(哈希/查重语义未动:按原名顺序逐份落盘)
        by_name = {p.name: p.read_bytes() for p in written}
        assert by_name["x.pdf"] == b"payload-0"
        assert by_name["x_1.pdf"] == b"payload-3"
        assert by_name["unnamed_file"] == b"payload-5"

        # 业务记录仍存原名(票面:除消毒外业务逻辑一字不动)
        assert [c["filename"] for c in eval_calls] == names

    @pytest.mark.asyncio
    async def test_normal_chinese_attachment_names_do_not_regress(
        self, session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user_dir = tmp_path / "email_attachments" / "u2"
        names = ["张三-简历.pdf", "2026校招_李四.docx"]
        attachments = [{"filename": n, "content": f"cv-{i}".encode()} for i, n in enumerate(names)]
        _install_fake_mailbox(monkeypatch, attachments)

        svc = email_service_module.EmailFetchService(session)
        log = await svc.fetch_recent_attachments(
            _make_email_config(), create_by=uuid.uuid4(), subject_keyword=["简历"], output_dir=user_dir
        )

        assert log.status == "success"
        assert log.resumes_extracted == 2
        saved = {p.name: p.read_bytes() for p in user_dir.iterdir()}
        assert saved == {"张三-简历.pdf": b"cv-0", "2026校招_李四.docx": b"cv-1"}

    @pytest.mark.asyncio
    async def test_missing_filename_falls_back_to_attachment(
        self, session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user_dir = tmp_path / "email_attachments" / "u3"
        _install_fake_mailbox(monkeypatch, [{"filename": None, "content": b"no-name"}])

        svc = email_service_module.EmailFetchService(session)
        log = await svc.fetch_recent_attachments(
            _make_email_config(), create_by=uuid.uuid4(), subject_keyword=["简历"], output_dir=user_dir
        )

        assert log.resumes_extracted == 1
        assert [p.name for p in user_dir.iterdir()] == ["attachment"]  # 既有缺名语义不变


# ---------------------------------------------------------------------------
# 接缝③:试卷参考文档线 _save_exam_source_document 端到端
# ---------------------------------------------------------------------------


class TestExamSourceDocumentLine:
    @staticmethod
    def _service(session: AsyncSession) -> _AgentServiceResourcesMixin:
        svc = _AgentServiceResourcesMixin()
        svc.db = session
        return svc

    @pytest.mark.asyncio
    async def test_malicious_document_names_land_inside_user_dir(
        self, session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
        user_id = uuid.uuid4()
        user_dir = tmp_path / str(user_id)
        outside = tmp_path / "outside"
        outside.mkdir()

        names = [
            "../../evil.pdf",
            "/etc/escape.pdf",
            str(outside / "abs_escape.pdf"),
            "x\x00.pdf",
            "..\\..\\win.docx",
        ]
        svc = self._service(session)
        docs = []
        for i, n in enumerate(names):
            doc = await svc._save_exam_source_document(filename=n, content=f"doc-{i}".encode(), user_id=user_id)
            docs.append(doc)

        # 一切落盘文件都在该用户目录内,目录外无逃逸
        written = sorted(p for p in tmp_path.rglob("*") if p.is_file())
        assert len(written) == len(names)
        for p in written:
            assert user_dir in p.parents, f"{p} 逃逸出用户目录"
        assert not (outside / "abs_escape.pdf").exists()

        expected = ["evil.pdf", "escape.pdf", "abs_escape.pdf", "x.pdf", "win.docx"]
        assert sorted(p.name for p in written) == sorted(expected)

        # Document 记录:存储名=消毒名,原始名保真(业务记录不动)
        for doc, raw, safe in zip(docs, names, expected):
            assert doc.filename == safe
            assert doc.original_filename == raw
            assert doc.file_path == str(user_dir / safe)
            assert (user_dir / safe).read_bytes() == f"doc-{names.index(raw)}".encode()

    @pytest.mark.asyncio
    async def test_normal_chinese_document_name_does_not_regress(
        self, session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
        user_id = uuid.uuid4()
        svc = self._service(session)
        doc = await svc._save_exam_source_document(
            filename="笔试题库 参考文档V2.pdf", content=b"bank", user_id=user_id
        )
        saved = tmp_path / str(user_id) / "笔试题库 参考文档V2.pdf"
        assert doc.filename == "笔试题库 参考文档V2.pdf"
        assert saved.read_bytes() == b"bank"

    @pytest.mark.asyncio
    async def test_hash_dedup_and_unique_suffix_semantics_unchanged(
        self, session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
        user_id = uuid.uuid4()
        svc = self._service(session)

        # 同内容不同名 → sha256 去重命中,直接复用既有记录,不再落盘
        first = await svc._save_exam_source_document(filename="a.pdf", content=b"same", user_id=user_id)
        dup = await svc._save_exam_source_document(filename="b.pdf", content=b"same", user_id=user_id)
        assert dup.id == first.id
        assert dup.file_path == first.file_path
        assert not (tmp_path / str(user_id) / "b.pdf").exists()

        # 同名不同内容 → 唯一性循环加 _1 后缀
        other = await svc._save_exam_source_document(filename="a.pdf", content=b"different", user_id=user_id)
        assert other.id != first.id
        assert other.filename == "a_1.pdf"
        assert (tmp_path / str(user_id) / "a_1.pdf").read_bytes() == b"different"

        # 消毒后撞名(穿越名与已存正常名同段)→ 同样走唯一后缀
        collide = await svc._save_exam_source_document(filename="../../a.pdf", content=b"third", user_id=user_id)
        assert collide.filename == "a_2.pdf"
        assert collide.original_filename == "../../a.pdf"
