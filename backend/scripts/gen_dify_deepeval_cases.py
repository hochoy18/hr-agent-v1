#!/usr/bin/env python3
"""生成 Dify deepeval 用例集（dify_cases.json → dify_deepeval_cases.json）。

    uv run python scripts/gen_dify_deepeval_cases.py            # 生成/更新
    uv run python scripts/gen_dify_deepeval_cases.py --check     # CI 漂移校验
    uv run python scripts/gen_dify_deepeval_cases.py --help

实现放在套件内 backend/tests/dify_deepeval/dify_eval_generate.py（与用例模型同目录，
pytest 侧也能复用同一套映射逻辑），本脚本只做入口与 sys.path 引导。
"""
from __future__ import annotations

import sys
from pathlib import Path

SUITE_DIR = Path(__file__).resolve().parents[1] / "tests" / "dify_deepeval"
if str(SUITE_DIR) not in sys.path:
    sys.path.insert(0, str(SUITE_DIR))

from dify_eval_generate import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
