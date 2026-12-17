"""Issue #56 M-2b:简历线单点切换验收测试。

覆盖票面验收清单(逐条对应):
- AC1 简历线切 app.extraction:``extract_text_from_file`` 返回 str 不变、内部不再走旧
  text_utils(旧链对坏件返回空串不抛;新链对坏件抛 ValueError→400)。
- AC2 degraded 打标入库:金标准碎空格件评一份 → 三列(quality/engine/meta)随
  resume_evaluations 落库可读;degraded 照评不拦。
- AC3 .doc 文案:OLE .doc → 400 文案「老版 .doc 暂不支持,请另存为 .docx」;白名单不改;
  其余坏件行为与切换前一致(400 + 旧文案「无法从文件中提取到有效内容」逐字不变)。
- AC4 异步纪律:extract_resume 经 extract_bytes→asyncio.to_thread,事件循环不被同步 IO 卡住。
- AC-schema:+3 列存在、存量行读 'legacy';init_db 幂等 ALTER + 回填。
- AC5 负回归:四个旧服务 import 链不含 app.extraction;grep 仅命中 resume_parser + 路由。
"""
from __future__ import annotations

import asyncio
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

import app.core.database as dbmod
from app.models.resume_evaluation import ResumeEvaluation
from app.services.resume_parser_service import ResumeParserService
import app.services.resume_evaluation_service as resmod

BACKEND = Path(__file__).resolve().parent.parent
FRAG_PDF = (BACKEND / "evals" / "extraction_cases" / "cases" / "g1_wps_backend_java_frag.pdf").read_bytes()
# OLE 复合文档头(magic d0cf11e0a1b11ae1)——真实类型 ole_doc,首期能力边界。
OLD_DOC = bytes.fromhex("d0cf11e0a1b11ae1") + b"\x00" * 2048
# PNG 头 → real_type image_png,首期无 OCR,同样能力边界。
PNG = bytes.fromhex("89504e470d0a1a0a") + b"\x00" * 2048


# ------------------------------------------------------------------ 切开关

class TestSwitch:
    def test_extract_resume_returns_rich_result(self):
        svc = ResumeParserService()
        res = asyncio.run(svc.extract_resume("张三 后端 5年 Python".encode("utf-8"), "r.txt"))
        assert hasattr(res, "text") and hasattr(res, "quality") and hasattr(res, "meta")
        assert res.quality.value == "ok"

    def test_extract_text_from_file_returns_str(self):
        """对上游返回 str 不变(#56 AC1);且与 extract_resume.text 同源。"""
        svc = ResumeParserService()
        content = "李四 前端 3年 Vue".encode("utf-8")
        text = asyncio.run(svc.extract_text_from_file(content, "r.txt"))
        assert isinstance(text, str)
        rich = asyncio.run(svc.extract_resume(content, "r.txt"))
        assert text == rich.text

    def test_extract_text_from_file_no_longer_uses_old_chain(self):
        """坏件行为反证:旧 text_utils 对空/坏件返回 '' 不抛;新链抛 ValueError(→400)。

        若 extract_text_from_file 仍偷偷走 text_utils,这里会拿到 ''(不抛),测试失败。
        """
        svc = ResumeParserService()
        with pytest.raises(ValueError):
            asyncio.run(svc.extract_text_from_file(b"", "e.pdf"))


# ------------------------------------------------------------------ .doc 文案 + 行为一致

class TestDocAndBadFiles:
    def test_old_doc_surfaces_new_copy(self):
        """§3 首期唯一用户可见变化:.doc → ValueError,文案逐字「老版 .doc 暂不支持,请另存为 .docx」。"""
        svc = ResumeParserService()
        with pytest.raises(ValueError) as ei:
            asyncio.run(svc.extract_resume(OLD_DOC, "resume.doc"))
        msg = str(ei.value)
        assert "老版 .doc" in msg and "另存为 .docx" in msg
        # 端点既有 ValueError→400 通道据此承接,状态码不变。

    def test_whitelist_unchanged(self):
        """Q13 裁「先不做」:白名单不动,.doc 仍在 SUPPORTED_EXTENSIONS(过了校验再被提取器拒)。"""
        assert ".doc" in ResumeParserService.SUPPORTED_EXTENSIONS
        ok, _ = ResumeParserService().validate_file("a.doc", 128)
        assert ok is True

    def test_image_bad_file_is_400_not_crash(self):
        """其余坏件行为与切换前一致:能力边界 → ValueError(400),而非未捕获异常(500)。"""
        svc = ResumeParserService()
        with pytest.raises(ValueError):
            asyncio.run(svc.extract_resume(PNG, "x.png"))

    def test_corrupted_source_keeps_pre_switch_copy(self):
        """AC「其余扩展名行为与切换前一致」:坏件文案逐字回放旧链句,首期唯一变化仅 .doc。"""
        svc = ResumeParserService()
        with pytest.raises(ValueError) as ei:
            asyncio.run(svc.extract_resume(b"", "e.pdf"))
        assert str(ei.value) == "无法从文件中提取到有效内容"

    def test_sentinel_only_text_is_not_content(self):
        """规整后正文每页带 <<<page:n>>>,纯哨兵串必须判「无内容」(design §5 输出契约)。"""
        assert ResumeParserService.has_extracted_content("<<<page:0>>>\n") is False
        assert ResumeParserService.has_extracted_content("<<<page:0>>>\n<<<page:1>>>") is False
        assert ResumeParserService.has_extracted_content("<<<page:0>>>\n张三 后端 5年") is True


# ------------------------------------------------------------------ degraded 打标入库

class TestDegradedPersisted:
    def test_gold_standard_frag_is_degraded(self):
        """金标准碎空格件:整体三态 degraded;engine/meta 齐备可读。"""
        svc = ResumeParserService()
        res = asyncio.run(svc.extract_resume(FRAG_PDF, "resume.pdf"))
        cols = svc.extraction_columns(res)
        assert cols["extraction_quality"] == "degraded"
        assert cols["extraction_engine"] and "pypdfium" in cols["extraction_engine"]
        meta = cols["extraction_meta"]
        assert set(meta) == {
            "schema_version", "extraction_version", "engine_versions", "sniffed_type", "warnings",
        }
        assert meta["sniffed_type"] == "pdf"

    def test_columns_are_plain_types(self):
        """extraction_columns 只回传 str/None/dict —— 服务层无需 import app.extraction。"""
        svc = ResumeParserService()
        res = asyncio.run(svc.extract_resume(FRAG_PDF, "resume.pdf"))
        cols = svc.extraction_columns(res)
        assert isinstance(cols["extraction_quality"], str)
        assert isinstance(cols["extraction_engine"], str)
        assert isinstance(cols["extraction_meta"], dict)
        # JSON 可序列化(落 JSONB 不炸)
        import json
        json.dumps(cols["extraction_meta"])

    def test_saved_row_reads_columns_back(self):
        """degraded 标记与三列随 resume_evaluations 对象可读(ORM 属性可回读)。"""
        svc = ResumeParserService()
        res = asyncio.run(svc.extract_resume(FRAG_PDF, "resume.pdf"))
        cols = svc.extraction_columns(res)
        row = ResumeEvaluation(
            original_filename="resume.pdf", file_type="pdf", resume_content=res.text,
            job_description_id=uuid4(), user_id=uuid4(), **cols,
        )
        assert row.extraction_quality == "degraded"
        assert "pypdfium" in row.extraction_engine
        assert row.extraction_meta["sniffed_type"] == "pdf"


# ------------------------------------------------------------------ 三个文件入口回归(离线,桩 Dify/DB/落盘)

def _make_service(monkeypatch, *, parser=None):
    """搭全桩服务:__new__ 绕 __init__,只换 Dify/JD/落盘/DB;resume_parser 默认用真实实例。"""
    svc = resmod.ResumeEvaluationService.__new__(resmod.ResumeEvaluationService)
    svc.db = None
    svc.llm_service = None
    svc.resume_parser = parser or ResumeParserService()
    svc._backfilled_scoring_keys = set()

    class _FakeDify:
        async def call_workflow_sync(self, **kwargs):
            return {"answer": '{"evaluation_metrics":[{"name":"技能","score":85,"max":100}],'
                             '"total_score":85,"name":"周牧","position":"后端","workYears":"5",'
                             '"education":"本科","age":30,"sex":"男","school":"某大学"}'}
    svc.dify_service = _FakeDify()

    async def _fake_get_jd(jd_id, uid):
        return SimpleNamespace(title="后端开发工程师", conversation_id=None, content="", requirements="", skills="")
    svc._get_job_description = _fake_get_jd

    saved: list = []
    async def _fake_save_file(filename, content, user_id):
        return f"/tmp/saved/{filename}"
    async def _fake_save_result(**kwargs):
        saved.append(kwargs)
        now = datetime.now(timezone.utc)
        return SimpleNamespace(id=uuid4(), created_at=now, updated_at=now, file_path="/tmp/saved/x.pdf")
    async def _fake_fetch(jd_id):
        return None
    svc._save_uploaded_file_content = _fake_save_file
    svc._save_evaluation_result = _fake_save_result
    svc._fetch_scoring_criteria_record = _fake_fetch

    # 无 confirmed → 现状链(不触预筛/回填)
    async def _no_requirement(db, jd, request_conv=None):
        return None
    monkeypatch.setattr(resmod, "resolve_confirmed_for_jd", _no_requirement)
    return svc, saved


class TestThreeEntries:
    def test_single_entry_evaluate_threads_columns(self, monkeypatch):
        """入口1 hr-workflows/evaluate(单传):真实提取 → 三列随落库参数传入(可查询)。"""
        svc, saved = _make_service(monkeypatch)
        result = asyncio.run(svc.evaluate_resume(
            user_id=uuid4(), file_content=FRAG_PDF, filename="resume.pdf",
            job_description_id=uuid4(), conversation_id=None,
        ))
        assert result["total_score"] == pytest.approx(85)
        assert len(saved) == 1
        assert saved[0]["extraction_quality"] == "degraded"
        assert "pypdfium" in saved[0]["extraction_engine"]
        assert saved[0]["extraction_meta"]["sniffed_type"] == "pdf"

    def test_batch_mixed_bad_files_do_not_crash(self, monkeypatch):
        """入口2 agent/resume-screen:批筛混坏件 → 逐件 try/except 吞掉坏件、不炸。

        复刻 agent_service 批筛的 per-file try/except 契约:#56 把 .doc/坏件从「返回空串」
        改成「抛 ValueError」后,批筛必须仍把它归为 failed 而不中断整批。
        """
        svc, saved = _make_service(monkeypatch)
        files = [
            ("good.pdf", FRAG_PDF),
            ("bad.doc", OLD_DOC),           # 混入的坏件
            ("bad2.png", PNG),              # 另一类坏件
            ("good.txt", "王五 算法 7年 C++".encode("utf-8")),
        ]
        outcomes = []
        for name, content in files:
            try:
                r = asyncio.run(svc.evaluate_resume(
                    user_id=uuid4(), file_content=content, filename=name,
                    job_description_id=uuid4(), conversation_id=None,
                ))
                outcomes.append(("ok", r["total_score"]))
            except Exception as exc:  # noqa: BLE001 — 与 agent_service 同口径
                outcomes.append(("failed", str(exc)))

        assert len(outcomes) == 4                        # 全批跑完,未中断
        assert [o[0] for o in outcomes] == ["ok", "failed", "failed", "ok"]
        assert any("老版 .doc" in o[1] for o in outcomes if o[0] == "failed")

    def test_email_line_surfaces_valueerror(self, monkeypatch):
        """入口3 邮件附件线:坏件在匹配 JD 前即抛 ValueError(email_service 既有 try 兜住)。"""
        svc, saved = _make_service(monkeypatch)
        with pytest.raises(ValueError) as ei:
            asyncio.run(svc.evaluate_resume_auto(
                user_id=uuid4(), file_content=OLD_DOC, filename="resume.doc", subject="简历-后端-周牧",
            ))
        assert "老版 .doc" in str(ei.value)
        assert saved == []                               # 坏件不落库(不炸更不写脏行)

    def test_whitespace_only_txt_gated_to_400(self, monkeypatch):
        """哨兵旁路钉:空白 txt 提取「成功」且非空串(纯哨兵),但必须仍 400 不落库
        ——切换前旧链返回空串由服务判空拦截,#56 要求此行为逐字保持。"""
        svc, saved = _make_service(monkeypatch)
        with pytest.raises(ValueError) as ei:
            asyncio.run(svc.evaluate_resume(
                user_id=uuid4(), file_content="   \n\t  ".encode("utf-8"), filename="blank.txt",
                job_description_id=uuid4(), conversation_id=None,
            ))
        assert str(ei.value) == "无法从文件中提取到有效内容"
        assert saved == []

    def test_event_loop_not_blocked(self):
        """AC4 异步纪律:提取走 to_thread,同步 IO 期间事件循环仍能推进(并发 ticker 计数)。"""
        svc = ResumeParserService()

        async def _run():
            ticks = 0
            stop = False

            async def _ticker():
                nonlocal ticks
                while not stop:
                    ticks += 1
                    await asyncio.sleep(0)

            task = asyncio.create_task(_ticker())
            await svc.extract_resume(FRAG_PDF, "resume.pdf")
            stop = True
            await task
            return ticks

        ticks = asyncio.run(_run())
        assert ticks >= 1  # 提取期间循环交出过控制权 → 未被同步 IO 独占(根治点 T4-4)


# ------------------------------------------------------------------ +3 列 schema / 存量回填

class TestSchema:
    def test_model_has_three_columns(self):
        cols = {c.name: c for c in ResumeEvaluation.__table__.columns}
        assert {"extraction_quality", "extraction_engine", "extraction_meta"} <= set(cols)
        q = cols["extraction_quality"]
        assert q.nullable is False
        # 存量行读出 'legacy':server_default 让 ALTER/create_all 把旧行回填成 legacy
        assert str(q.server_default.arg) == "legacy"
        from sqlalchemy.dialects import postgresql
        from sqlalchemy.dialects.postgresql import JSONB
        assert isinstance(
            cols["extraction_meta"].type.dialect_impl(postgresql.dialect()), JSONB
        )

    def test_sqlite_ddl_compiles(self):
        """回归钉:存量测试 fixture 在内存 SQLite 建 resume_evaluations 表
        (test_filename_sanitize 邮件线 3 条),JSONB 无 SQLite 渲染器会 CompileError。"""
        from sqlalchemy.dialects.sqlite import base as sqlb
        from sqlalchemy.schema import CreateTable
        ddl = str(CreateTable(ResumeEvaluation.__table__).compile(dialect=sqlb.dialect()))
        assert "extraction_meta" in ddl and "extraction_quality" in ddl

    def test_init_db_emits_idempotent_alter_and_backfill(self, monkeypatch):
        captured: list = []

        class _Conn:
            async def execute(self, stmt, *a, **k):
                captured.append(str(stmt))
            async def run_sync(self, fn, *a, **k):
                pass

        class _Begin:
            def __init__(self): self._c = _Conn()
            async def __aenter__(self): return self._c
            async def __aexit__(self, *exc): return False

        class _Engine:
            def begin(self): return _Begin()

        monkeypatch.setattr(dbmod, "engine", _Engine())
        asyncio.run(dbmod.init_db())

        joined = "\n".join(captured)
        for col in ("extraction_quality", "extraction_engine", "extraction_meta"):
            assert f"ALTER TABLE resume_evaluations ADD COLUMN IF NOT EXISTS {col}" in joined
        assert "DEFAULT 'legacy'" in joined
        assert "UPDATE resume_evaluations SET extraction_quality='legacy' WHERE extraction_quality IS NULL" in joined


# ------------------------------------------------------------------ 负回归:import 链隔离

_NEG_TARGETS = [
    "app.services.enhanced_document_service",
    "app.services.agent_service",
    "app.services.transcription_service",
    "app.services.document_service",
]


class TestNegativeRegression:
    @pytest.mark.parametrize("module", _NEG_TARGETS)
    def test_service_import_chain_excludes_extraction(self, module):
        """四旧服务的 import 链(新进程实际加载)不得含 app.extraction。

        退出码语义必须分离:0=干净、1=泄漏、≥2(含崩溃/非零)=失败——若写成
        「非 0 即通过」,目标模块 import 崩溃也会绿灯(空断言)。
        """
        code = (
            f"import sys; import {module}; "
            "sys.exit(3 if 'app.extraction' in sys.modules else 0)"
        )
        r = subprocess.run([sys.executable, "-c", code], cwd=str(BACKEND), capture_output=True, text=True)
        reason = "泄漏 app.extraction" if r.returncode == 3 else f"导入崩溃/异常(rc={r.returncode})"
        assert r.returncode == 0, f"{module} 的 import 链{reason}\n{r.stderr}"

    def test_app_extraction_importers_are_only_parser_and_route(self):
        """``grep -rl 'from app.extraction' backend/app`` 仅命中 resume_parser + 路由(端点)。

        包内互引走相对 import(不含 'app.extraction' 字面),故按文件文本命中即可;
        排除包自身目录 app/extraction/**(那里出现该串属实现内部,不算外部 importer)。
        """
        hits = set()
        pkg_prefix = "app/extraction/"
        for path in (BACKEND / "app").rglob("*.py"):
            rel = path.relative_to(BACKEND).as_posix()
            if rel.startswith(pkg_prefix):
                continue
            text = path.read_text(encoding="utf-8")
            if "from app.extraction" in text or "import app.extraction" in text:
                hits.add(rel)
        assert hits == {
            "app/services/resume_parser_service.py",
            "app/api/v1/endpoints/extraction.py",
        }

    def test_text_utils_not_a_delegation_shell(self):
        """并存期纪律:#56 不动 text_utils 本体——其内不应引用 app.extraction。"""
        tu = (BACKEND / "app" / "utils" / "text_utils.py").read_text(encoding="utf-8")
        assert "app.extraction" not in tu
        assert "def extract_text_content" in tu
        # 旧实现本体仍在(PyPDF2 链未删)
        assert "PyPDF2" in tu
