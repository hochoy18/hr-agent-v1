"""由 `evals/dify_cases/dify_cases.json` 生成 deepeval 用例集。

生成物 `evals/dify_cases/dify_deepeval_cases.json` 是 pytest 套件真正消费的文件：
每条 case 呈 LLMTestCase 形状（input / actual_output 占位 / metadata），并显式落地
`markers`（来自 tags 归一化）、`skip`（pending_evaluator_ext）、`judge`（rubric → GEval 阈值与参数）。

用法：
    uv run python scripts/gen_dify_deepeval_cases.py            # 生成/更新
    uv run python scripts/gen_dify_deepeval_cases.py --check     # 只校验是否漂移（CI 用，exit 1）
    uv run python scripts/gen_dify_deepeval_cases.py --stdout    # 打印不落盘

生成是纯函数（只依赖 source 内容与用例模型），不含时间戳，因此重复运行字节级稳定，
diff 里只会出现真正的变化。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from dify_eval_cases import (
    CASE_SET_SCHEMA_VERSION,
    DifyEvalCase,
    build_cases_from_source,
    default_cases_path,
    default_generated_cases_path,
    source_sha256,
)

DOCUMENT_HEADER = (
    "本文件由 backend/scripts/gen_dify_deepeval_cases.py 从 dify_cases.json 生成，"
    "请勿手工编辑；要改用例请改 dify_cases.json 后重新生成。"
    "actual_output 为空是正常的——运行时由 Dify 工作流的回答填充。"
)


def _display_path(path: Path) -> str:
    """相对 backend/ 显示，越界则退回文件名——避免把机器路径写进生成物。"""
    backend_root = Path(__file__).resolve().parents[2]
    try:
        return path.resolve().relative_to(backend_root).as_posix()
    except ValueError:
        return path.name


def build_case_set(cases: List[DifyEvalCase], source_path: Path) -> Dict[str, Any]:
    """用例 → 用例集文档（dict）。"""
    return {
        "_meta": {
            "schema_version": CASE_SET_SCHEMA_VERSION,
            "generated_by": "backend/scripts/gen_dify_deepeval_cases.py",
            "source_file": source_path.name,
            "source_path": _display_path(source_path),
            "source_sha256": source_sha256(source_path),
            "case_count": len(cases),
            "note": DOCUMENT_HEADER,
        },
        "cases": [case.to_case_set_entry() for case in cases],
    }


def render(document: Dict[str, Any]) -> str:
    return json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def write_case_set(
    out_path: Optional[Path] = None, source_path: Optional[Path] = None
) -> Path:
    source_path = Path(source_path) if source_path is not None else default_cases_path()
    out_path = Path(out_path) if out_path is not None else default_generated_cases_path()
    document = build_case_set(build_cases_from_source(source_path), source_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render(document), encoding="utf-8")
    return out_path


def is_fresh(out_path: Optional[Path] = None, source_path: Optional[Path] = None) -> bool:
    """生成物是否与 source 一致（内容与 --check 相同口径：重新渲染后比对字节）。"""
    source_path = Path(source_path) if source_path is not None else default_cases_path()
    out_path = Path(out_path) if out_path is not None else default_generated_cases_path()
    if not out_path.exists():
        return False
    expected = render(build_case_set(build_cases_from_source(source_path), source_path))
    return out_path.read_text(encoding="utf-8") == expected


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="生成 Dify deepeval 用例集")
    parser.add_argument("--source", type=Path, default=None, help="dify_cases.json 路径")
    parser.add_argument("--out", type=Path, default=None, help="生成物路径")
    parser.add_argument("--check", action="store_true", help="只校验是否漂移，不写文件")
    parser.add_argument("--stdout", action="store_true", help="打印到标准输出，不写文件")
    args = parser.parse_args(argv)

    source_path = args.source or default_cases_path()
    out_path = args.out or default_generated_cases_path()

    if args.check:
        if is_fresh(out_path, source_path):
            print(f"用例集与 source 一致：{out_path.name}（{source_path.name}）")
            return 0
        print(
            f"用例集已过期或缺失：{out_path}\n"
            "请运行：uv run python scripts/gen_dify_deepeval_cases.py",
            file=sys.stderr,
        )
        return 1

    if args.stdout:
        document = build_case_set(build_cases_from_source(source_path), source_path)
        sys.stdout.write(render(document))
        return 0
    path = write_case_set(out_path, source_path)
    count = len(json.loads(path.read_text(encoding="utf-8"))["cases"])
    print(f"已生成 {_display_path(path)}：{count} 条用例")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
