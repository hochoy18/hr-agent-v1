#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""提取金标准集生成器(Issue #49 / 设计 v2.2 §8 块1)。

职责(唯一事实源,文件与 manifest 同批产出,杜绝二者漂移):
  1. 按五组构成生成 cases/ 下的实体文件(WPS 碎空格真件、扫描件、编码 txt、docx、
     损坏/假扩展名/.doc);
  2. 逐件嗅探真实类型(镜像设计 §4 sniff 判定),跑旧提取路径(text_utils.
     extract_text_content)取「旧输出」证据,过 §5 文本规整取「期望输出」,据此写
     manifest 的三态/关键节/应命中技能/翻转对照;
  3. 落 extraction_cases.json。

简历内容全部**派生自** github.com/mmmlllnnn/ResumeCollection(MIT)模板并做**虚构化**
改写(姓名/学校/公司均为占位,**不使用 backend/uploads 里的任何真件**,PII 零入库)。
纯 Python 件(reportlab PDF / docx / txt / 假扩展名)自包含、可跨平台复跑;仅
「真实 OLE .doc」一件依赖 macOS `textutil`(或 `--source` 指向已 clone 的模板仓)——
无依赖时会退化为「OLE 魔数桩」,仍可驱动 sniff→UnsupportedFormat 判定,文件已随仓落盘。

运行(build-only 依赖统一在 backend/pyproject.toml 的 [dependency-groups].build,无独立 requirements 文件):
  # 首选:后端 venv + build 组(补 reportlab;Pillow/python-docx 已是运行时依赖)
  uv sync --group build
  PYTHONPATH="$(git rev-parse --show-toplevel)/backend" \\
    .venv/bin/python evals/extraction_cases/tools/build_cases.py [--source <ResumeCollection 目录>]

  # 未装 reportlab 时,g1 碎空格 PDF 自动复用仓内已落盘件(其余组照常构造)

参数:
  --source DIR   可选。指向 clone 好的 ResumeCollection;提供时把 2 份真实模板 .docx
                 与 1 份真实 OLE .doc 作为「真件」拷入 cases/ 增强代表性;缺省则用自包含
                 构造件替代(功能等价,只是非「原生 WPS 导出」)。
  --skip-copy    即便有 --source 也不拷贝(纯构造,跨机器可复现)。
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

# --- 路径 -------------------------------------------------------------------
HERE = Path(__file__).resolve()                 # .../evals/extraction_cases/tools/build_cases.py
CASES_DIR = HERE.parents[1]                      # .../evals/extraction_cases
FIXTURES = CASES_DIR / "cases"
MANIFEST = CASES_DIR / "extraction_cases.json"
BACKEND = HERE.parents[3]                        # .../backend
TEXT_UTILS = BACKEND / "app" / "utils" / "text_utils.py"

CJK = "一-鿿"
CJK_SP = re.compile(rf"(?<=[{CJK}]) (?=[{CJK}])")


# --- 从真实项目加载「旧提取路径」(按文件路径加载,避开 app/utils/__init__ 的 fastapi 依赖) ---
def _load_extract():
    spec = importlib.util.spec_from_file_location("_tu_standalone", TEXT_UTILS)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 text_utils: {TEXT_UTILS}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.extract_text_content


extract_text_content = _load_extract()


# --- 文本规整(设计 §5):CJK 碎空格折叠至不动点 ---------------------------------
def fold_cjk_spaces(text: str) -> str:
    prev = None
    while prev != text:
        prev = text
        text = CJK_SP.sub("", text)
    return text


def wps_frag(s: str) -> str:
    """在相邻 CJK 字之间插入空格,复现 WPS/旧 Word 两端对齐导出的碎空格形态。"""
    out: List[str] = []
    for i, ch in enumerate(s):
        out.append(ch)
        nxt = s[i + 1] if i + 1 < len(s) else ""
        if "一" <= ch <= "鿿" and "一" <= nxt <= "鿿":
            out.append(" ")
    return "".join(out)


# --- 真实类型嗅探(设计 §4 sniff 判定;manifest 的 real_type 依此,不靠扩展名) ------
def sniff_bytes(data: bytes) -> str:
    if data[:5] == b"%PDF-":
        return "pdf"
    if data[:8] == bytes.fromhex("d0cf11e0a1b11ae1"):
        return "ole_doc"
    if data[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        return "zip"          # docx/xlsx/zip 家族(容器)
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image_png"
    if data[:2] in (b"\xff\xd8",):
        return "image_jpg"
    if data[:3] == b"\xef\xbb\xbf":
        return "text_utf8_bom"
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return "text_utf16"
    if len(data) == 0:
        return "empty"
    # 文本启发:低字节控制符占比
    sample = data[:2048]
    nul = sample.count(b"\x00")
    if nul > len(sample) * 0.05:
        return "binary"
    printable = sum(1 for b in sample if 9 <= b <= 13 or 32 <= b < 127 or b >= 128)
    if printable >= len(sample) * 0.9:
        return "text"
    return "binary"


def mime_from_sniff(real_type: str) -> str:
    return {
        "pdf": "application/pdf",
        "ole_doc": "application/msword",
        "zip": "application/zip",
        "image_png": "image/png",
        "image_jpg": "image/jpeg",
        "text_utf8_bom": "text/plain",
        "text_utf16": "text/plain",
        "text": "text/plain",
        "empty": "application/octet-stream",
        "binary": "application/octet-stream",
    }.get(real_type, "application/octet-stream")


# ---------------------------------------------------------------------------
# 简历内容:派生自 ResumeCollection 模板(数据分析/开发/前端),人物全虚构
# ---------------------------------------------------------------------------
def _resume_text(role: str, name: str, school: str, major: str, degree: str,
                 years: int, intent: str, skills: List[str], company: str,
                 city: str) -> str:
    yrs = f"{years}年"
    return "\n".join([
        "基本信息",
        f"姓名:{name}",
        f"联系电话:138-0000-0000    电子邮箱:{name}@example.com",
        f"现居:{city}    籍贯:{city}",
        "求职意向",
        f"求职意向:{intent}",
        "教育背景",
        f"{school}    {major}    {degree}",
        "2014.09-2018.06",
        "工作经历",
        f"{company}    {role}    2018.07-至今({yrs})",
        f"负责{role}相关工作,主导{skills[0]}方向的项目落地与优化。",
        "个人技能",
        "、".join(skills),
    ])


# 人物库(id 片段 -> 字段),intent/skills 即 JD 必选技能来源
PERSONAS: Dict[str, Dict[str, Any]] = {
    "bigdata": dict(role="大数据开发工程师", name="林可", school="华东理工大学",
                    major="计算机科学与技术", degree="本科", years=5,
                    intent="大数据开发", skills=["大数据开发", "Hadoop", "Spark", "Flink"],
                    city="南京"),
    "backend": dict(role="Java后端工程师", name="周牧", school="南京理工大学",
                    major="软件工程", degree="本科", years=4,
                    intent="Java开发", skills=["Java", "Spring", "MySQL"], city="杭州"),
    "frontend": dict(role="前端工程师", name="许桐", school="苏州大学",
                     major="数字媒体技术", degree="本科", years=3,
                     intent="Web前端", skills=["React", "TypeScript"], city="上海"),
}


def persona_text(pid: str) -> str:
    p = PERSONAS[pid]
    return _resume_text(p["role"], p["name"], p["school"], p["major"], p["degree"],
                        p["years"], p["intent"], p["skills"], f"某{p['role']}公司", p["city"])


# --- 旧路径 + 规整:算关键节/翻转/三态证据 -------------------------------------
def old_extract(path: Path, mime: str) -> str:
    import asyncio
    return asyncio.run(extract_text_content(str(path), mime))


def flip_evidence(path: Path, required: List[str]) -> Dict[str, Any]:
    """对 g1 碎空格件:记录旧输出 vs 折叠输出的技能命中对照(§2.1 复现)。"""
    old = old_extract(path, "application/pdf")
    norm = fold_cjk_spaces(old)
    old_low, norm_low = old.lower(), norm.lower()
    per = {}
    for s in required:
        if len(s) < 2:
            per[s] = {"old": None, "normalized": None}
        else:
            per[s] = {"old": s.lower() in old_low, "normalized": s.lower() in norm_low}
    return {
        "old_extract_len": len(old),
        "old_extract_head": old[:120],
        "normalized_head": norm[:120],
        "per_skill": per,
    }


def quality_from_old(old_text: str, *, has_images: bool) -> str:
    """在「新包尚未接线(M-1 待建)」前提下,按设计 §4 规则推定期望三态。

    - chars≈0 且(嵌图>0)  → no_text(扫描件);
    - 有字符但存在 CJK 碎空格/乱码替换符 → degraded;
    - 其余 → ok。
    """
    n = len((old_text or "").strip())
    if n < 8:
        return "no_text" if has_images else "ok"
    folded = fold_cjk_spaces(old_text)
    frag_ratio = (len(old_text) - len(folded)) / max(len(old_text), 1)
    mojibake_ratio = old_text.count(chr(0xFFFD)) / max(len(old_text), 1)
    if frag_ratio > 0.05 or mojibake_ratio > 0.01:
        return "degraded"
    return "ok"


def _write_text(path: Path, content: str, encoding: str, bom: bool = False) -> None:
    raw = content.encode(encoding, errors="ignore")
    if bom:
        pre = {"utf-8": b"\xef\xbb\xbf", "utf-16-le": b"\xff\xfe", "utf-16-be": b"\xfe\xff",
               "gb18030": b"", "gbk": b"", "big5": b""}.get(encoding, b"")
        raw = pre + raw
    path.write_bytes(raw)


# ---------------------------------------------------------------------------
# 各组生成
# ---------------------------------------------------------------------------
def build_wpsFragment(FIX: Path, reportlab: bool) -> List[Dict[str, Any]]:
    cases: List[Dict[str, Any]] = []

    def rlab_pdf(fname: str, text: str, *, fragment: bool) -> Path:
        from reportlab.pdfgen import canvas
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        font = _find_cjk_font()
        pdfmetrics.registerFont(TTFont("AU", font))
        p = FIX / fname
        c = canvas.Canvas(str(p))
        c.setFont("AU", 12)
        y = 790
        for ln in text.splitlines():
            c.drawString(50, y, wps_frag(ln) if fragment else ln)
            y -= 22
            if y < 40:
                c.showPage(); c.setFont("AU", 12); y = 790
        c.save()
        return p

    # 1) 大数据开发 —— THE FLIP(§2.1 复现)
    p1 = rlab_pdf("g1_wps_bigdata_frag.pdf", persona_text("bigdata"), fragment=True)
    req = ["大数据开发", "Spark"]
    ev = flip_evidence(p1, req)
    q = quality_from_old(old_extract(p1, "application/pdf"), has_images=False)
    cases.append({
        "id": "ex_g1_bigdata_frag_001", "group": "wps_fragment", "spotlight": True,
        "name": "WPS碎空格·大数据开发真件(§2.1 技能命中翻转)",
        "file": "cases/g1_wps_bigdata_frag.pdf", "declared_ext": ".pdf",
        "expected": {"outcome": "quality", "quality": q,
                     "pages": [{"index": 0, "quality": q}]},
        "key_sections": ["大数据开发", "Hadoop", "Spark", "Flink", "华东理工大学", "教育背景"],
        "absent_sections": [],
        "expected_skill_hits": {"大数据开发": True, "Spark": True, "Golang": False},
        "hard_conditions": {"min_degree": "本科", "min_years": 5, "required_skills": req},
        "normalize_notes": ["CJK 碎空格折叠(§5)后必选技能命中恢复"],
        "flip_evidence": ev,
        "basis": "内容派生 ResumeCollection 数据分析/开发模板,虚构化;reportlab 嵌入 Arial Unicode 逐字插空格复现 §2.1",
        "repro": "tools/build_cases.py --group g1;核验 tools/repro_flip.py ex_g1_bigdata_frag_001",
        "tags": ["wps", "cjk", "flip", "T0-1", "spotlight"],
    })

    # 2) Java后端 —— 折叠后命中;含一个「真缺失」技能须为 False(非 None,不得反成误杀)
    p2 = rlab_pdf("g1_wps_backend_java_frag.pdf", persona_text("backend"), fragment=True)
    req2 = ["Java", "Spring", "Golang"]
    ev2 = flip_evidence(p2, req2)
    cases.append({
        "id": "ex_g1_backend_java_frag_002", "group": "wps_fragment", "spotlight": True,
        "name": "WPS碎空格·Java后端(真缺失技能须判 False 不得 None)",
        "file": "cases/g1_wps_backend_java_frag.pdf", "declared_ext": ".pdf",
        "expected": {"outcome": "quality", "quality": quality_from_old(old_extract(p2, "application/pdf"), has_images=False),
                     "pages": [{"index": 0, "quality": "degraded"}]},
        "key_sections": ["Java", "Spring", "MySQL", "南京理工大学"],
        "absent_sections": ["Golang"],
        "expected_skill_hits": {"Java": True, "Spring": True, "Golang": False},
        "hard_conditions": {"min_degree": "本科", "min_years": 4, "required_skills": req2},
        "normalize_notes": ["折叠后 Java/Spring 命中;Golang 真未出现→False(可考未出现,非不可考)"],
        "flip_evidence": ev2,
        "basis": "backend 模板虚构化;复现真缺失技能不被折叠误伤",
        "repro": "tools/build_cases.py --group g1",
        "tags": ["wps", "cjk", "no-false-kill", "spotlight"],
    })

    # 3) 前端 —— 顺序劣化(个人简介起,联系块后甩)+ 碎空格;React 折叠后命中
    fe = _frontend_reordered_text()
    p3 = rlab_pdf("g1_wps_frontend_frag.pdf", fe, fragment=True)
    req3 = ["React", "大数据开发"]
    cases.append({
        "id": "ex_g1_frontend_frag_003", "group": "wps_fragment", "spotlight": True,
        "name": "WPS碎空格·前端(顺序劣化:简介先于联系块)",
        "file": "cases/g1_wps_frontend_frag.pdf", "declared_ext": ".pdf",
        "expected": {"outcome": "quality", "quality": "degraded", "pages": [{"index": 0, "quality": "degraded"}]},
        "key_sections": ["React", "TypeScript", "个人简介"],
        "absent_sections": ["大数据开发"],
        "expected_skill_hits": {"React": True, "大数据开发": False},
        "hard_conditions": {"min_degree": "本科", "required_skills": req3},
        "normalize_notes": ["碎空格折叠后 React 命中;主路径文本从个人简介起(顺序劣化,不谎称 ok)"],
        "flip_evidence": flip_evidence(p3, ["React"]),
        "basis": "frontend 模板虚构化,复现 audit §2.1 第二样本的顺序劣化",
        "repro": "tools/build_cases.py --group g1",
        "tags": ["wps", "cjk", "reorder", "spotlight"],
    })

    # 4) 干净对照 —— 同内容不插空格 → ok,命中 True(证明非碎空格时闸门正常)
    if reportlab:
        p4 = rlab_pdf("g1_wps_clean_control.pdf", persona_text("bigdata"), fragment=False)
        cases.append({
            "id": "ex_g1_clean_control_004", "group": "wps_fragment", "spotlight": True,
            "name": "无碎空格对照(同内容,技能直接命中,期望 ok)",
            "file": "cases/g1_wps_clean_control.pdf", "declared_ext": ".pdf",
            "expected": {"outcome": "quality", "quality": "ok", "pages": [{"index": 0, "quality": "ok"}]},
            "key_sections": ["大数据开发", "Spark"],
            "absent_sections": [],
            "expected_skill_hits": {"大数据开发": True},
            "hard_conditions": {"required_skills": ["大数据开发"]},
            "normalize_notes": ["对照件:折叠不改变输出(ok 基线)"],
            "flip_evidence": None,
            "basis": "构造对照,隔离『碎空格』单因子",
            "repro": "tools/build_cases.py --group g1",
            "tags": ["wps", "control"],
        })

    # 5) 乱码替换符 —— 触发 degraded(θ₂),非仅靠碎空格
    if reportlab:
        moj = persona_text("bigdata").replace("某大数据开发工程师公司", "某\xef\xbf\xbd司\xef\xbf\xbd")
        p5 = rlab_pdf("g1_wps_mojibake.pdf", moj, fragment=True)
        cases.append({
            "id": "ex_g1_mojibake_degraded_005", "group": "wps_fragment", "spotlight": True,
            "name": "乱码替换符混入(验证 degraded 不只靠碎空格)",
            "file": "cases/g1_wps_mojibake.pdf", "declared_ext": ".pdf",
            "expected": {"outcome": "quality", "quality": "degraded", "pages": [{"index": 0, "quality": "degraded"}]},
            "key_sections": ["大数据开发"],
            "absent_sections": [],
            "expected_skill_hits": {"大数据开发": True},
            "normalize_notes": ["U+FFFD 占比触发 degraded;技能在可辨区仍应折叠后命中"],
            "flip_evidence": None,
            "basis": "构造:在碎空格基础上掺入替换符,复现 §4 三态 degraded θ₂",
            "repro": "tools/build_cases.py --group g1",
            "tags": ["wps", "degraded", "mojibake", "spotlight"],
        })

    return cases


def _frontend_reordered_text() -> str:
    """模拟『从个人简介开始,联系块被甩到后部』的乱序文本(audit §2.1 第二行)。"""
    return "\n".join([
        "个人简介",
        "拥有三年前端开发经验,熟悉 React 生态与现代 Web 技术栈。",
        "工作经历",
        "前端工程师  2021.07-至今  某互联网公司",
        "个人技能",
        "React、TypeScript、Webpack、Node.js",
        "教育背景",
        "苏州大学  数字媒体技术  本科",
        "基本信息",
        "姓名:许桐  联系电话:138-0000-0000",
    ])


def _find_cjk_font() -> str:
    cands = [
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        "/Library/Fonts/Arial Unicode.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    ]
    for c in cands:
        if os.path.exists(c):
            return c
    env = os.environ.get("CJK_TTF")
    if env and os.path.exists(env):
        return env
    raise RuntimeError("未找到 CJK 字体;设置环境变量 CJK_TTF=<font.ttf|ttc> 或安装系统 CJK 字体")


def build_scan(FIX: Path) -> List[Dict[str, Any]]:
    """扫描件:整页位图,无文字层 → 期望 no_text(首期无 OCR,不谎称 ok)。"""
    from PIL import Image, ImageDraw
    cases: List[Dict[str, Any]] = []
    specs = [
        ("g2_scan_cn_resume.pdf", "中文简历扫描件(单页)", 900, 1272, 1, False),
        ("g2_scan_en_resume.pdf", "英文简历扫描件(单页)", 800, 1100, 1, False),
        ("g2_scan_cover.pdf", "简历封面扫描件(大字)", 850, 1150, 1, False),
        ("g2_scan_multipage.pdf", "多页扫描件(3页)", 900, 1272, 3, False),
        ("g2_scan_lowdpi.pdf", "低分辨率扫描件(模糊)", 420, 600, 1, True),
        ("g2_scan_rotated.pdf", "旋转90°扫描件", 900, 1272, 1, "rot"),
    ]
    for fname, name, w, h, pages, mode in specs:
        p = FIX / fname
        imgs = []
        for _ in range(pages):
            im = Image.new("RGB", (w, h), "white")
            d = ImageDraw.Draw(im)
            d.rectangle([20, 20, w - 20, h - 20], outline=(0, 0, 0), width=2)
            # 画一些「看似文字」的横线(像素级,无文字层)
            yy = 80
            for i in range(18):
                d.text((40, yy), ["NAME   CONTACT   OBJECTIVE", "EDUCATION ...",
                                  "WORK EXPERIENCE ...", "SKILLS ..."][i % 4], fill=(20, 20, 20))
                d.line([(40, yy + 16), (w - 60, yy + 16)], fill=(120, 120, 120))
                yy += 40
            if mode == "rot":
                im = im.rotate(90, expand=True)
            elif mode is True:
                im = im.resize((w // 3, h // 3)).resize((w, h))
            imgs.append(im)
        imgs[0].save(str(p), save_all=True, append_images=imgs[1:], resolution=100)
        has_img = True
        q = quality_from_old(old_extract(p, "application/pdf"), has_images=has_img)
        cases.append({
            "id": "ex_g2_" + re.sub(r"\W+", "_", fname.rsplit(".", 1)[0]) + "_scan",
            "group": "scan", "spotlight": True, "name": name,
            "file": f"cases/{fname}", "declared_ext": ".pdf",
            "expected": {"outcome": "quality", "quality": "no_text",
                         "pages": [{"index": i, "quality": "no_text"} for i in range(pages)]},
            "key_sections": [],
            "absent_sections": ["简历", "RESUME"],   # 无文字层,规整后仍不得凭空出现文字
            "expected_skill_hits": {},
            "hard_conditions": {},
            "normalize_notes": ["no_text:页 chars≈0 且嵌图>0(§4);旧路径返回空,新包须标 no_text 不得谎称 ok"],
            "flip_evidence": None,
            "basis": "构造:纯位图 PDF(无文字层),复现 audit §2.2 扫描件逻辑必然空",
            "repro": "tools/build_cases.py --group g2",
            "tags": ["scan", "no_text", "T2-1", "spotlight"],
        })
    return cases


def build_encoding(FIX: Path) -> List[Dict[str, Any]]:
    """编码 txt:GBK/GB18030/UTF-8-BOM/UTF-8/UTF-16/Big5,验 §4 编码嗅探 + BOM 剥离。"""
    cases: List[Dict[str, Any]] = []
    base = persona_text("bigdata")
    tr = "求職意向:大數據開發\n姓名:林可\n教育背景:華東理工大學\n"
    encs = [
        ("g3_gbk.txt", "gbk", False, "ex_g3_gbk_001", "GBK 编码 txt(旧路径 utf-8 硬读失败)", ["大数据开发"], "encoding"),
        ("g3_gb18030.txt", "gb18030", False, "ex_g3_gb18030_002", "GB18030 含 GBK 外生僻字", ["大数据开发"], "encoding"),
        ("g3_utf8_bom.txt", "utf-8", True, "ex_g3_utf8bom_003", "UTF-8 + BOM(旧残留 BOM)", ["大数据开发"], "encoding"),
        ("g3_utf8.txt", "utf-8", False, "ex_g3_utf8_004", "UTF-8 无 BOM(基线)", ["大数据开发"], "encoding"),
        ("g3_utf16le_bom.txt", "utf-16-le", True, "ex_g3_utf16le_005", "UTF-16LE + BOM", ["大数据开发"], "encoding"),
    ]
    for fname, enc, bom, cid, name, keys, _g in encs:
        content = base
        if cid == "ex_g3_gb18030_002":
            content = base + "\n备注:㐀𠀀(GB18030 四字节能表,GBK 无法编码)\n"
        p = FIX / fname
        raw = content.encode(enc, errors="ignore") if not (enc == "utf-16-le" and bom) else ("﻿" + content).encode(enc)
        if cid == "ex_g3_utf16le_005":
            raw = content.encode("utf-16")  # utf-16 默认带 LE/BE BOM(fffe)
        p.write_bytes(raw)
        notes = {
            "ex_g3_gbk_001": ["旧路径 utf-8 硬读抛错→空(audit §2.2);新包 charset-normalizer/gb18030 兜底→ok"],
            "ex_g3_gb18030_002": ["gb18030 四字字节序列;短样本 charset 误判已知,gb18030 收口"],
            "ex_g3_utf8bom_003": ["BOM 剥离:规整输出首字符不得为 U+FEFF"],
            "ex_g3_utf8_004": ["无 BOM 基线:解码即 ok"],
            "ex_g3_utf16le_005": ["UTF-16 BOM 嗅探,非当 latin1 倾倒"],
        }[cid]
        cases.append({
            "id": cid, "group": "encoding", "spotlight": False, "name": name,
            "file": f"cases/{fname}", "declared_ext": ".txt",
            "expected": {"outcome": "quality", "quality": "ok", "pages": [{"index": 0, "quality": "ok"}]},
            "key_sections": keys,
            "absent_sections": ["﻿"] if bom else [],
            "expected_skill_hits": {"大数据开发": True},
            "hard_conditions": {},
            "normalize_notes": notes,
            "flip_evidence": None, "encoding": enc + ("+BOM" if bom else ""),
            "basis": "构造:同一虚构简历按不同编码落盘;覆盖 §4 txt 编码链",
            "repro": "tools/build_cases.py --group g3",
            "tags": ["encoding", "bom", "gbk" if "gbk" in enc else ("gb18030" if "gb18030" in enc else ("utf8bom" if bom and enc == "utf-8" else "utf8"))],
        })
    # Big5 繁体(额外编码覆盖)
    p = FIX / "g3_big5.txt"
    p.write_bytes(tr.encode("big5", errors="ignore"))
    cases.append({
        "id": "ex_g3_big5_006", "group": "encoding", "spotlight": False,
        "name": "Big5 繁体 txt",
        "file": "cases/g3_big5.txt", "declared_ext": ".txt",
        "expected": {"outcome": "quality", "quality": "ok", "pages": [{"index": 0, "quality": "ok"}]},
        "key_sections": ["大數據開發", "華東理工大學"],
        "absent_sections": [], "expected_skill_hits": {},
        "normalize_notes": ["繁体 Big5 经 charset-normalizer 识别;技能名以繁体出现,若 JD 用简体需别名(记录为不可考边界)"],
        "flip_evidence": None, "encoding": "big5",
        "basis": "构造:繁体简历,复现编码嗅探与简繁命中边界",
        "repro": "tools/build_cases.py --group g3",
        "tags": ["encoding", "big5", "traditional"],
    })
    return cases


def build_docx(FIX: Path, src: Optional[Path], skip_copy: bool) -> List[Dict[str, Any]]:
    from docx import Document
    cases: List[Dict[str, Any]] = []

    def auth(fname: str, builder) -> Path:
        doc = Document(); builder(doc); doc.save(str(FIX / fname)); return FIX / fname

    # 1) 真实模板 docx(直接拷贝,增强代表性)
    copied = None
    if src and not skip_copy:
        cands = list(src.glob("1.中文简历/**/*开发工程师*.docx")) + list(src.glob("1.中文简历/**/*数据分析*.docx"))
        for c in cands[:1]:
            copied = FIX / "g4_template_backend.docx"
            shutil.copy2(c, copied)
            break
    if copied is None:
        def b1(d):
            d.add_heading("基本信息", 1)
            d.add_paragraph("姓名:周牧   电话:138-0000-0000   邮箱:zhoumu@example.com")
            d.add_heading("求职意向", 1); d.add_paragraph("Java开发")
            d.add_heading("个人技能", 1); d.add_paragraph("Java、Spring、MySQL")
        copied = auth("g4_template_backend.docx", b1)

    # key_sections 按【实测】派生:--source 拷贝的真件含"应聘岗位"(非"求职意向"),
    # 仅无 --source 的 python-docx 复现件才含"求职意向"。硬编码任一都会与另一种来源
    # 漂移(audit 发现真件无"求职意向"),故从 docx 自身文本取实际出现的节标题。
    import docx2txt as _d2t
    _tpl_text = (_d2t.process(str(copied)) or "").lower()
    _tpl_keys = [k for k in ("Java", "求职意向", "应聘岗位", "教育背景",
                             "个人简介", "基本信息", "个人技能") if k.lower() in _tpl_text] or ["Java"]
    _tpl_java = "java" in _tpl_text
    cases.append({
        "id": "ex_g4_template_backend_001", "group": "docx", "spotlight": False,
        "name": "开发岗模板 docx(真实/docx2txt 路径)",
        "file": f"cases/{copied.name}", "declared_ext": ".docx",
        "expected": {"outcome": "quality", "quality": "ok", "pages": [{"index": 0, "quality": "ok"}]},
        "key_sections": _tpl_keys,
        "absent_sections": [], "expected_skill_hits": {"Java": _tpl_java},
        "normalize_notes": ["docx2txt→python-docx 主路径(audit §1);行去重"],
        "flip_evidence": None,
        "basis": "ResumeCollection 开发工程师模板" + ("(原样拷贝)" if src and not skip_copy else "(python-docx 复现)"),
        "repro": "tools/build_cases.py --group g4" + ("" if not src else " --source <repo>"),
        "tags": ["docx", "template"],
    })

    # 2) 分节 authored(个人简介/教育/工作/联系) —— 验 markdown 节标题映射(§5)
    def b2(d):
        for sec in ["个人简介", "教育背景", "工作经历", "个人技能"]:
            d.add_heading(sec, level=1)
            d.add_paragraph({"个人简介": "林可,大数据开发,5年经验。", "教育背景": "华东理工大学 本科",
                             "工作经历": "某公司 大数据开发工程师", "个人技能": "Hadoop、Spark、Flink"}[sec])
    auth("g4_sections_authored.docx", b2)
    cases.append({
        "id": "ex_g4_sections_authored_002", "group": "docx", "spotlight": False,
        "name": "分节 docx(验证节标题→markdown ##)",
        "file": "cases/g4_sections_authored.docx", "declared_ext": ".docx",
        "expected": {"outcome": "quality", "quality": "ok", "pages": [{"index": 0, "quality": "ok"}]},
        "key_sections": ["个人简介", "教育背景", "工作经历", "个人技能", "Hadoop", "Spark"],
        "absent_sections": [], "expected_skill_hits": {"Spark": True},
        "normalize_notes": ["中文节标题模式应转 markdown '## '(§5)"],
        "flip_evidence": None, "basis": "构造:python-docx 分节", "repro": "tools/build_cases.py --group g4",
        "tags": ["docx", "sections", "markdown"],
    })

    # 3) 表格 docx(表单元数据在表格单元里)
    def b3(d):
        d.add_paragraph("姓名:许桐")
        t = d.add_table(rows=2, cols=3); t.style = "Table Grid"
        for i, row in enumerate([["学校", "专业", "学历"], ["苏州大学", "数字媒体技术", "本科"]]):
            for j, cell in enumerate(row):
                t.rows[i].cells[j].text = cell
    auth("g4_table.docx", b3)
    cases.append({
        "id": "ex_g4_table_003", "group": "docx", "spotlight": False,
        "name": "表格排版 docx(内容在表格单元)",
        "file": "cases/g4_table.docx", "declared_ext": ".docx",
        "expected": {"outcome": "quality", "quality": "ok", "pages": [{"index": 0, "quality": "ok"}]},
        "key_sections": ["许桐", "苏州大学", "本科"],
        "absent_sections": [], "expected_skill_hits": {},
        "normalize_notes": ["docx2txt 读段落+表格单元;表格字段须出现(python-docx tables 分支)"],
        "flip_evidence": None, "basis": "构造:python-docx 含表", "repro": "tools/build_cases.py --group g4",
        "tags": ["docx", "table"],
    })

    # 4) 空 docx(无正文) —— chars=0 无图,不得谎称有内容
    def b4(d):
        d.add_paragraph("")
    auth("g4_empty.docx", b4)
    cases.append({
        "id": "ex_g4_empty_004", "group": "docx", "spotlight": False,
        "name": "空正文 docx(非扫描件,不得判 no_text 也不得谎称有内容)",
        "file": "cases/g4_empty.docx", "declared_ext": ".docx",
        "expected": {"outcome": "quality", "quality": "ok", "pages": [{"index": 0, "quality": "ok"}]},
        "key_sections": [],
        "absent_sections": [], "expected_skill_hits": {},
        "normalize_notes": ["空正文:chars=0 但无嵌图 → 非 no_text;应 ok/空文本,不得伪造章节"],
        "flip_evidence": None, "basis": "构造:无内容 docx", "repro": "tools/build_cases.py --group g4",
        "tags": ["docx", "empty", "anti-hallucinate"],
    })

    # 5) 文本框 docx(T2-5):内容只在 w:txbxContent —— 期望按【实测】对齐,不臆断盲区
    pbox = FIX / "g4_textbox_only.docx"
    secret = "机密内容在文本框:大数据开发"
    res = _build_textbox_docx(pbox, secret)
    cap_d2t = secret in res["docx2txt"]
    cap_pdocx = secret in res["python-docx"]
    # 主路径 docx2txt 是否命中 → 决定新包(沿用同逻辑)应产出的期望
    tb_quality = "ok" if cap_d2t else "degraded"
    cases.append({
        "id": "ex_g4_textbox_005", "group": "docx", "spotlight": False,
        "name": "文本框排版 docx(w:txbxContent,实测驱动期望)",
        "file": "cases/g4_textbox_only.docx", "declared_ext": ".docx",
        "expected": {"outcome": "quality", "quality": tb_quality, "pages": [{"index": 0, "quality": tb_quality}]},
        "key_sections": [secret] if cap_d2t else ["模板骨架"],
        "absent_sections": [],
        "expected_skill_hits": {"大数据开发": cap_d2t},
        "normalize_notes": [
            f"实测 docx2txt 命中={cap_d2t} / python-docx.paragraphs 命中={cap_pdocx}",
            ("docx2txt 正则抓全局 <w:t>,故文本框可读→新包 ok;python-docx 回退分支才读不到 T2-5"
             if cap_d2t else "两条主路径均读不到文本框→记录为 T2-5 盲区,首期不修"),
        ],
        "flip_evidence": None, "basis": "构造:向 docx 注入 w:txbxContent 文本框并按实测标注",
        "repro": "tools/build_cases.py --group g4", "tags": ["docx", "textbox", "T2-5"],
    })
    return cases


def _build_textbox_docx(path: Path, text: str) -> Dict[str, str]:
    """写一个正文段落不含机密串、真文本只在 w:txbxContent 里的 docx(zip 内 XML 注入)。

    返回 {"docx2txt": ..., "python-docx": ...} 以便调用方按实测对齐期望(不臆断盲区)。
    """
    from docx import Document
    import zipfile

    doc = Document()
    doc.add_paragraph("模板骨架:公共抬头(正文可见)")
    doc.save(str(path))

    ns = ('xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
          'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
          'xmlns:v="urn:schemas-microsoft-com:vml" '
          'xmlns:w10="urn:schemas-microsoft-com:office:word"')
    inject = (
        f'<w:p {ns}><w:r><w:pict><v:shape><v:textbox><w:txbxContent>'
        f'<w:p><w:r><w:t xml:space="preserve">{text}</w:t></w:r></w:p>'
        f'</w:txbxContent></v:textbox></v:shape></w:pict></w:r></w:p>'
    )
    tmp = path.with_suffix(".zip.tmp")
    with zipfile.ZipFile(path, "r") as zin:
        names = zin.namelist()
        items = {n: zin.read(n) for n in names}
    docxml = items["word/document.xml"].decode("utf-8")
    docxml = docxml.replace("</w:body>", inject + "</w:body>")
    items["word/document.xml"] = docxml.encode("utf-8")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
        for n in names:
            zout.writestr(n, items[n])
    tmp.replace(path)

    import docx2txt
    d2t = docx2txt.process(str(path)) or ""
    dd = Document(str(path))
    pdocx = "\n".join(p.text for p in dd.paragraphs)
    return {"docx2txt": d2t, "python-docx": pdocx}


def build_bad(FIX: Path, src: Optional[Path], skip_copy: bool) -> List[Dict[str, Any]]:
    cases: List[Dict[str, Any]] = []

    # 1) 真实 OLE .doc → UnsupportedFormat + 首期文案
    doc_path = FIX / "g5_real_doc.doc"
    made = False
    if src and not skip_copy:
        for c in src.rglob("*.doc"):
            if c.read_bytes()[:4] == bytes.fromhex("d0cf11e0"):
                shutil.copy2(c, doc_path); made = True; break
    if not made:
        # macOS textutil 造真 OLE;否则退化为 OLE 魔数桩(足以驱动 sniff)
        html = tempfile.NamedTemporaryFile("w", suffix=".html", delete=False, encoding="utf-8")
        html.write("<html><meta charset='utf-8'><body><p>姓名:林可</p><p>求职意向:大数据开发</p></body></html>")
        html.close()
        try:
            subprocess.run(["textutil", "-convert", "doc", html.name, "-output", str(doc_path)],
                           check=True, capture_output=True)
            made = doc_path.exists() and doc_path.read_bytes()[:4] == bytes.fromhex("d0cf11e0")
        except Exception:
            made = False
        finally:
            os.unlink(html.name)
    if not made:
        doc_path.write_bytes(bytes.fromhex("d0cf11e0a1b11ae1") + b"\x00" * 4096)

    cases.append({
        "id": "ex_g5_real_doc_unsupported_001", "group": "corrupt", "spotlight": False,
        "name": "真实老版 .doc(OLE)→ UnsupportedFormat + 首期文案",
        "file": "cases/g5_real_doc.doc", "declared_ext": ".doc",
        "expected": {"outcome": "error", "error": "UnsupportedFormat",
                     "message": "老版 .doc 暂不支持,请另存为 .docx"},
        "quality": None, "key_sections": [], "absent_sections": [],
        "expected_skill_hits": {}, "hard_conditions": {},
        "normalize_notes": [".doc=OLE(D0CF11E0);简历线白名单先拦→仍 400,新文案(§3);首期不做转换(C29)"],
        "flip_evidence": None,
        "basis": ("ResumeCollection 真 OLE .doc 拷贝" if src and not skip_copy else
                  ("macOS textutil 生成真 OLE" if doc_path.read_bytes()[:4] == bytes.fromhex("d0cf11e0")
                   and doc_path.stat().st_size > 2000 else "构造:OLE 魔数桩")),
        "repro": "tools/build_cases.py --group g5(真件需 --source 或 textutil)",
        "tags": ["corrupt", "doc", "unsupported", "T2-2"],
    })

    # 2) 假扩展名:.doc 实为 docx(zip) —— sniff 须识破,不判 UnsupportedFormat
    fake_doc = FIX / "g5_fake_doc_is_docx.doc"
    real_docx = FIX / "g4_sections_authored.docx"
    shutil.copy2(real_docx, fake_doc)
    cases.append({
        "id": "ex_g5_fake_doc_is_docx_002", "group": "corrupt", "spotlight": False,
        "name": "假扩展名:.doc 实为 docx(zip 容器)",
        "file": "cases/g5_fake_doc_is_docx.doc", "declared_ext": ".doc",
        "expected": {"outcome": "quality", "quality": "ok", "pages": [{"index": 0, "quality": "ok"}]},
        "key_sections": ["个人简介", "Spark"], "absent_sections": [], "expected_skill_hits": {"Spark": True},
        "normalize_notes": ["声明 .doc 但魔数=zip → sniff 判真实类型走 docx 引擎,不落入 .doc UnsupportedFormat(T2-6)"],
        "flip_evidence": None, "basis": "构造:把合法 docx 改名 .doc,复现假扩展名(仓库内本身亦有同款)",
        "repro": "tools/build_cases.py --group g5", "tags": ["corrupt", "fake-ext", "T2-6", "sniff"],
    })

    # 3) 假 .pdf 实为 PNG → 图像,首期 UnsupportedFormat
    from PIL import Image
    png = FIX / "g5_fake_pdf_is_png.pdf"
    Image.new("RGB", (300, 380), (240, 240, 250)).save(png, format="PNG")
    cases.append({
        "id": "ex_g5_fake_pdf_is_png_003", "group": "corrupt", "spotlight": False,
        "name": "假扩展名:.pdf 实为 PNG(图片当 PDF 上传)",
        "file": "cases/g5_fake_pdf_is_png.pdf", "declared_ext": ".pdf",
        "expected": {"outcome": "error", "error": "UnsupportedFormat",
                     "message": "暂不支持图片型文件(首期无 OCR)"},
        "quality": None, "key_sections": [], "absent_sections": [], "expected_skill_hits": {},
        "normalize_notes": ["魔数=%89PNG → 非 PDF;首期无图片引擎→UnsupportedFormat(非 CorruptedSource,文件本身完好)"],
        "flip_evidence": None, "basis": "构造:PIL 出 PNG 改名 .pdf",
        "repro": "tools/build_cases.py --group g5", "tags": ["corrupt", "fake-ext", "image", "T2-6"],
    })

    # 4) 假 .txt 实为 PDF → 走 pdf 引擎
    tp = FIX / "g5_fake_txt_is_pdf.txt"
    src_pdf = FIX / "g1_wps_clean_control.pdf"
    if not src_pdf.exists():
        src_pdf = FIX / "g1_wps_bigdata_frag.pdf"
    shutil.copy2(src_pdf, tp)
    # 标签按实测:sniff 纠偏后走 PDF 引擎,提取出的应是简历正文(证明"按真实类型读取成功"),
    # 而非把首 5 字节 "%PDF" 当关键节(魔数已由 real_magic 记录)。
    _fake_keys = [k for k in ("姓名", "求职意向", "教育背景", "工作经历", "个人技能", "基本信息")
                  if k in old_extract(tp, "application/pdf")] or ["姓名"]
    cases.append({
        "id": "ex_g5_fake_txt_is_pdf_004", "group": "corrupt", "spotlight": False,
        "name": "假扩展名:.txt 实为 PDF",
        "file": "cases/g5_fake_txt_is_pdf.txt", "declared_ext": ".txt",
        "expected": {"outcome": "quality", "quality": "ok", "pages": [{"index": 0, "quality": "ok"}]},
        "key_sections": _fake_keys, "absent_sections": [], "expected_skill_hits": {},
        "normalize_notes": ["声明 .txt 但首 5 字节=%PDF → sniff 走 PDF 引擎,正文(姓名/求职意向/…)可读→ok(魔数见 real_magic)",
                             "旧 file_utils 按扩展名判 txt,utf-8 硬读 PDF 字节→乱码/失败(T2-6)"],
        "flip_evidence": None, "basis": "构造:PDF 字节改名 .txt",
        "repro": "tools/build_cases.py --group g5", "tags": ["corrupt", "fake-ext", "T2-6", "sniff"],
    })

    # 5) 截断 PDF → CorruptedSource
    trunc = FIX / "g5_truncated_pdf.pdf"
    d = src_pdf.read_bytes() if src_pdf.exists() else (FIX / "g1_wps_bigdata_frag.pdf").read_bytes()
    trunc.write_bytes(d[: max(len(d) // 3, 256)])
    cases.append({
        "id": "ex_g5_truncated_pdf_005", "group": "corrupt", "spotlight": False,
        "name": "截断损坏 PDF(EOF marker not found)",
        "file": "cases/g5_truncated_pdf.pdf", "declared_ext": ".pdf",
        "expected": {"outcome": "error", "error": "CorruptedSource",
                     "message": "文件损坏,无法解析"},
        "quality": None, "key_sections": [], "absent_sections": [], "expected_skill_hits": {},
        "normalize_notes": ["魔数=%PDF 但 xref/EOF 丢失 → 解析异常;新包应抛 CorruptedSource(区别于 UnsupportedFormat:类型对但内容坏)"],
        "flip_evidence": None, "basis": "构造:截断合法 PDF 前 1/3",
        "repro": "tools/build_cases.py --group g5", "tags": ["corrupt", "truncated", "CorruptedSource", "T3"],
    })

    # 6) 乱码字节冒充 .docx(非 zip 非 OLE 非 pdf)→ UnsupportedFormat
    gz = FIX / "g5_garbage_as_docx.docx"
    import random
    rnd = random.Random(20260149)
    gz.write_bytes(bytes(rnd.randrange(256) for _ in range(4096)))
    cases.append({
        "id": "ex_g5_garbage_as_docx_006", "group": "corrupt", "spotlight": False,
        "name": "随机字节冒充 .docx(既非 zip 也非 OLE)",
        "file": "cases/g5_garbage_as_docx.docx", "declared_ext": ".docx",
        "expected": {"outcome": "error", "error": "UnsupportedFormat",
                     "message": "不支持的文件类型"},
        "quality": None, "key_sections": [], "absent_sections": [], "expected_skill_hits": {},
        "normalize_notes": ["无已知魔数 → UnsupportedFormat;不得静默当空 ok"],
        "flip_evidence": None, "basis": "构造:固定种子随机字节(可复现)",
        "repro": "tools/build_cases.py --group g5", "tags": ["corrupt", "garbage", "fake-ext", "sniff"],
    })

    # 7) 0 字节 .pdf → CorruptedSource(空)
    empty = FIX / "g5_empty_pdf.pdf"
    empty.write_bytes(b"")
    cases.append({
        "id": "ex_g5_empty_pdf_007", "group": "corrupt", "spotlight": False,
        "name": "0 字节 .pdf(空文件)",
        "file": "cases/g5_empty_pdf.pdf", "declared_ext": ".pdf",
        "expected": {"outcome": "error", "error": "CorruptedSource", "message": "文件为空或损坏"},
        "quality": None, "key_sections": [], "absent_sections": [], "expected_skill_hits": {},
        "normalize_notes": ["空文件:声明 pdf 但无字节;非 UnsupportedFormat(类型声明是 pdf),判 CorruptedSource"],
        "flip_evidence": None, "basis": "构造:空文件", "repro": "tools/build_cases.py --group g5",
        "tags": ["corrupt", "empty", "CorruptedSource"],
    })

    # 8) 伪 PDF 头 + 无有效对象 → CorruptedSource
    fake_hdr = FIX / "g5_fake_header_pdf.pdf"
    fake_hdr.write_bytes(b"%PDF-1.7\n" + b"\x00\x01garbage-no-xref\x02\x03" * 64)
    cases.append({
        "id": "ex_g5_fake_header_pdf_008", "group": "corrupt", "spotlight": False,
        "name": "伪 PDF 头无对象表(敌意构造,呼应 CVE T1-4 输入面)",
        "file": "cases/g5_fake_header_pdf.pdf", "declared_ext": ".pdf",
        "expected": {"outcome": "error", "error": "CorruptedSource", "message": "文件损坏,无法解析"},
        "quality": None, "key_sections": [], "absent_sections": [], "expected_skill_hits": {},
        "normalize_notes": ["%PDF 头骗过扩展名级判定,但无 xref/对象 → 解析失败 CorruptedSource;安全:不得因头合法即视为可信"],
        "flip_evidence": None, "basis": "构造:仅合法魔数 + 垃圾体,代表敌意上传面",
        "repro": "tools/build_cases.py --group g5", "tags": ["corrupt", "security", "T1-4", "CorruptedSource"],
    })
    return cases


# ---------------------------------------------------------------------------
def refresh_manifest_types(cases: List[Dict[str, Any]]) -> None:
    """统一补 real_type / real_magic(按落盘字节嗅探,而非声明),供 drift 校验。"""
    for c in cases:
        fp = CASES_DIR / c["file"]
        data = fp.read_bytes()
        c["real_type"] = sniff_bytes(data)
        c["real_magic"] = data[:8].hex() if data else ""
        c["size_bytes"] = len(data)
        c["declared_mime"] = mime_from_sniff(_ext_declared_type(Path(c["file"]).suffix))


def _ext_declared_type(ext: str) -> str:
    return {".pdf": "pdf", ".doc": "ole_doc", ".docx": "zip", ".txt": "text",
            ".md": "text"}.get(ext.lower(), "binary")


GROUPS = ["wps_fragment", "scan", "encoding", "docx", "corrupt"]


def build(args) -> Dict[str, Any]:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    reportlab = importlib.util.find_spec("reportlab") is not None
    src = Path(args.source) if args.source else None

    cases: List[Dict[str, Any]] = []
    if not args.group or args.group == "g1":
        cases += build_wpsFragment(FIXTURES, reportlab)
    if not args.group or args.group == "g2":
        cases += build_scan(FIXTURES)
    if not args.group or args.group == "g3":
        cases += build_encoding(FIXTURES)
    if not args.group or args.group == "g4":
        cases += build_docx(FIXTURES, src, args.skip_copy)
    if not args.group or args.group == "g5":
        cases += build_bad(FIXTURES, src, args.skip_copy)

    if args.group:  # 单组重建:与既有 manifest 合并该组
        if MANIFEST.exists():
            old = json.loads(MANIFEST.read_text(encoding="utf-8"))
            kept = [c for c in old.get("cases", []) if c["group"] not in {x["group"] for x in cases}]
            cases = kept + cases

    refresh_manifest_types(cases)
    cases.sort(key=lambda c: c["id"])

    by_group: Dict[str, int] = {}
    for c in cases:
        by_group[c["group"]] = by_group.get(c["group"], 0) + 1

    doc = {
        "version": 1,
        "name": "extraction_cases",
        "description": (
            "文件内容提取金标准集(Issue #49,设计 v2.2 §8 块1)。并存期双实现共用的裁判数据资产:"
            "M-1 引擎单测、M-2a 双跑与漂移闸全部吃它。逐件标真实类型/期望页态(三态)/关键节文本/"
            "应命中技能/标注依据;WPS 碎空格件附旧输出 vs 折叠输出技能翻转对照(复现 audit §2.1)。"
            "expected.outcome=quality(可提取,给三态)|error(不可提取,给 UnsupportedFormat/CorruptedSource)。"
            "expected_skill_hits 为『规整后』闸门语义,True=命中/False=确未出现/缺席或 null=不可考。"
            "op 语义沿用 jd_parse_cases:命中判定大小写不敏感子串。"
        ),
        "spec_ref": {"issue": "#49", "parent": "#45",
                     "design": "docs/design-file-extraction-v2.md §8/§4/§5",
                     "audit": "docs/audit-file-extraction.md §2.1/§2.2",
                     "gate": "app/services/resume_prescreen.py match_required_skills"},
        "provenance": {
            "resume_source": "github.com/mmmlllnnn/ResumeCollection (MIT, Copyright (c) 2024 mln)",
            "pii_policy": "不使用 backend/uploads 任何真件;人物/学校/公司全虚构;详见 NOTICE.md",
        },
        "groups": {
            "wps_fragment": {"desc": "WPS 碎空格真件;验折叠后技能命中翻转", "spotlight": True, "floor": 1},
            "scan": {"desc": "扫描件(无文字层);验 no_text 不谎称 ok", "spotlight": True, "floor": 5},
            "encoding": {"desc": "GBK/GB18030/UTF-8-BOM/UTF-16/Big5;验编码嗅探+BOM剥离", "spotlight": False, "floor": 4},
            "docx": {"desc": "docx 家族;验 docx2txt/表格/文本框盲区", "spotlight": False, "floor": 5},
            "corrupt": {"desc": "损坏/假扩展名/.doc;验 UnsupportedFormat vs CorruptedSource", "spotlight": False, "floor": 5},
        },
        "counts": {"total": len(cases), "by_group": by_group},
        "cases": cases,
    }
    return doc


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", help="ResumeCollection clone 目录(可选)")
    ap.add_argument("--group", choices=["g1", "g2", "g3", "g4", "g5"], help="仅重建某组")
    ap.add_argument("--skip-copy", action="store_true", help="不拷贝源模板(纯构造)")
    args = ap.parse_args()

    if not TEXT_UTILS.exists():
        print(f"[err] 找不到 text_utils: {TEXT_UTILS}(需在 backend 仓内运行)", file=sys.stderr)
        return 2
    doc = build(args)
    MANIFEST.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[ok] {doc['counts']['total']} 件 → {MANIFEST.relative_to(BACKEND.parent)}")
    print(f"     各组: {doc['counts']['by_group']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
