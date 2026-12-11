"""GEval 裁判：`QwenJudgeModel`（项目 LLM 端点的 DeepEvalBaseLLM 包装）+ `build_geval(case)`。

调用链（已在 deepeval 4.3.7 源码核实，勿凭印象改动）：

    GEval._evaluate / _a_evaluate
      → metrics/utils/decision.py generate_rubric_score
        → no_log_prob_support(judge) 为 True（本类 supports_log_probs() 返回 False）→ AttributeError
        → metrics/utils/generation.py generate_with_schema_and_extract
          → judge.generate_with_schema(prompt, schema=ReasonScore|Steps)
            → models/base_model.py 默认实现 → self.generate(prompt, schema=schema_cls)
          → 返回值不是 schema 实例 → trimAndLoadJson(text) → extract_json(data)

所以自定义模型**只需返回字符串**（JSON 文本即可），不必构造 pydantic 实例；
`schema` 形参只是可选提示。GEval 侧的分数归一化为 `(judge_score - 0) / 10`，
阈值 0.75 等价于旧 dify_llm_judge 的 `score >= 0.75`（旧裁判输出 0-1 浮点）。

健壮性策略（与旧 dify_llm_judge 的差异）：解析不出 JSON 时**返回原文**，
让 deepeval 抛自己的错误——旧实现把「裁判自身故障」静默算成 0 分，等于把基础设施问题
记在工作流头上，CI 里会伪装成质量回归。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from deepeval.metrics import GEval
from deepeval.models import DeepEvalBaseLLM
from deepeval.test_case import SingleTurnParams

from dify_eval_cases import DEFAULT_JUDGE_THRESHOLD, DifyEvalCase
from dify_eval_records import record as _record_score

DEFAULT_JUDGE_MODEL = "qwen3.8-flash"
DEFAULT_TIMEOUT_SECONDS = 60.0
DEFAULT_MAX_RETRIES = 1
DEFAULT_MAX_TOKENS = 700

_JSON_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)
_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)
_JSON_KEYS_RE = re.compile(r"\"(score|steps|reason)\"\s*:")

_judge_singleton: Optional["QwenJudgeModel"] = None
_judge_lock = threading.Lock()


class JudgeConfigError(RuntimeError):
    """裁判端点未配置——配置问题必须显式失败，不能静默降级。"""


def judge_model_id() -> str:
    return (os.getenv("EVAL_JUDGE_MODEL") or DEFAULT_JUDGE_MODEL).strip()


def judge_endpoint() -> Tuple[Optional[str], Optional[str]]:
    """(base_url, api_key)，取自项目配置（OpenAI 兼容端点，与 LLMService 同源）。"""
    from app.core.config import settings

    return settings.LLM_BASE_URL, settings.LLM_API_KEY


def judge_config_error() -> Optional[str]:
    """配置可用返回 None，否则返回可读原因（conftest 用于早失败）。"""
    base_url, api_key = judge_endpoint()
    missing = [
        name
        for name, value in (("LLM_BASE_URL", base_url), ("LLM_API_KEY", api_key))
        if not value
    ]
    if missing:
        return f"裁判模型不可用：未配置 {'、'.join(missing)}（或用 EVAL_DISABLE_JUDGE=1 只跑规则）"
    return None


class QwenJudgeModel(DeepEvalBaseLLM):
    """把项目 LLM 端点接成 deepeval 裁判（temperature=0，超时 + 重试，JSON 容错）。"""

    def __init__(
        self,
        model: Optional[str] = None,
        *,
        temperature: float = 0.0,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        max_tokens: int = DEFAULT_MAX_TOKENS,
    ):
        self._model_id = (model or judge_model_id()).strip()
        self._temperature = temperature
        self._timeout = timeout
        self._max_retries = max(0, int(max_retries))
        self._max_tokens = max_tokens
        self._sync_client: Any = None
        self._client_lock = threading.Lock()
        self._json_mode_ok: Optional[bool] = None  # 端点是否接受 response_format=json_object
        super().__init__(self._model_id)

    # -------------------------------------------------------------- deepeval 契约

    def load_model(self, *args, **kwargs) -> None:
        """客户端懒建：收集阶段不该因为缺 key 就炸。"""
        return None

    def get_model_name(self, *args, **kwargs) -> str:
        return self._model_id

    def supports_log_probs(self) -> bool:
        # 走 schema 文本路径，别让 GEval 尝试 generate_raw_response
        return False

    def supports_temperature(self) -> bool:
        return True

    def supports_structured_outputs(self) -> bool:
        return False

    def generate(self, prompt: str = "", *args, schema: Any = None, **kwargs) -> str:
        return self._run(prompt, schema, sync=True)

    async def a_generate(
        self, prompt: str = "", *args, schema: Any = None, **kwargs
    ) -> str:
        # assert_test 默认异步执行，这条是主路径；同步 SDK 放线程池里跑，避免自造事件循环冲突。
        return await asyncio.to_thread(self._run, prompt, schema)

    # -------------------------------------------------------------- 内部实现

    def _settings_or_raise(self) -> Tuple[str, str]:
        base_url, api_key = judge_endpoint()
        if not base_url or not api_key:
            raise JudgeConfigError(
                judge_config_error() or "裁判模型端点未配置"
            )
        return base_url, api_key

    def _client(self):
        if self._sync_client is None:
            from openai import OpenAI

            base_url, api_key = self._settings_or_raise()
            with self._client_lock:
                if self._sync_client is None:
                    self._sync_client = OpenAI(
                        api_key=api_key, base_url=base_url, timeout=self._timeout
                    )
        return self._sync_client

    @staticmethod
    def _messages(prompt: str) -> List[Dict[str, str]]:
        # GEval 模板自带「只返回 JSON」的要求，这里不重复指令，只补一条 system 稳态约束。
        # T5(Issue #6)：system 按名字 `judge.dify_eval` 引用 catalog 事实源（AC3）；
        # 白名单未含 judge 分组时 loader 直通兜底常量、零网络（离线纪律）。
        from app.prompts.catalog import JUDGE_DIFY_EVAL
        from app.prompts.loader import system_prompt_text

        return [
            {"role": "system", "content": system_prompt_text(JUDGE_DIFY_EVAL)},
            {"role": "user", "content": str(prompt)},
        ]

    def _run(self, prompt: str, schema: Any) -> str:
        text = ""
        last_error: Optional[BaseException] = None
        for attempt in range(self._max_retries + 1):
            try:
                raw = self._chat_once(prompt, schema=schema)
            except Exception as exc:  # 网络/超时/端点错误 → 重试，最后一次抛出
                last_error = exc
                if attempt < self._max_retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise RuntimeError(
                    f"裁判模型 {self._model_id} 调用失败（{type(exc).__name__}: {exc}）"
                ) from exc
            text = _clean_json_text(raw)
            if _looks_like_expected_json(text, schema):
                return text
            # 返回了非 JSON（闲聊/前后缀）：重试一次，仍不行就原样交给 deepeval 报错
            if attempt < self._max_retries:
                continue
            return text if text else raw
        raise RuntimeError(f"裁判模型调用未产生结果：{last_error}")

    def _chat_once(self, prompt: str, *, schema: Any) -> str:
        client = self._client()
        kwargs: Dict[str, Any] = {
            "model": self._model_id,
            "messages": self._messages(prompt),
            "temperature": self._temperature,
            "max_tokens": self._max_tokens,
        }
        attempts = [True, False] if self._json_mode_ok is None else (
            [True] if self._json_mode_ok else [False]
        )
        last_exc: Optional[Exception] = None
        for use_json_mode in attempts:
            try:
                params = dict(kwargs)
                if use_json_mode:
                    params["response_format"] = {"type": "json_object"}
                response = client.chat.completions.create(**params)
                self._json_mode_ok = use_json_mode
                return _content_of(response)
            except Exception as exc:
                last_exc = exc
                if use_json_mode and _is_json_mode_rejected(exc):
                    self._json_mode_ok = False
                    continue
                raise
        raise last_exc  # pragma: no cover - 循环必返回或抛出


def _content_of(response: Any) -> str:
    try:
        message = response.choices[0].message
    except (AttributeError, IndexError, TypeError) as exc:
        raise RuntimeError(f"裁判响应结构异常：{exc}") from exc
    content = getattr(message, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):  # 部分端点返回分段内容
        return "".join(
            part.get("text", "") if isinstance(part, dict) else str(part) for part in content
        )
    reasoning = getattr(message, "reasoning_content", None)
    return str(reasoning or content or "")


def _is_json_mode_rejected(exc: BaseException) -> bool:
    text = f"{type(exc).__name__} {exc}".lower()
    if "response_format" in text or "json_object" in text:
        return True
    status = getattr(exc, "status_code", None)
    return status in (400, 422) and "json" in text


def _clean_json_text(text: str) -> str:
    """剥 ``` 围栏；若不是裸 JSON，抓第一个 {...} 片段（移植旧 _safe_json_loads 的容错，但不兜底造分）。"""
    stripped = _JSON_FENCE_RE.sub("", str(text or "").strip())
    if stripped.startswith("{") and stripped.endswith("}"):
        return stripped
    match = _JSON_OBJECT_RE.search(stripped)
    return match.group(0) if match else stripped


def _looks_like_expected_json(text: str, schema: Any) -> bool:
    if not text or not text.lstrip().startswith("{"):
        return False
    try:
        json.loads(text)
    except json.JSONDecodeError:
        return False
    expected = set(getattr(schema, "model_fields", {}) or {})
    if not expected:
        return True
    return bool(expected & set(re.findall(r'"(\w+)"\s*:', text)))


def get_judge_model(*, reset: bool = False) -> QwenJudgeModel:
    """进程内单例（避免每条用例重建 HTTP 连接池）。"""
    global _judge_singleton
    with _judge_lock:
        if reset:
            _judge_singleton = None
        if _judge_singleton is None:
            _judge_singleton = QwenJudgeModel()
        return _judge_singleton


class RecordingGEval(GEval):
    """GEval + 分数登记：`assert_test` 不会把副本的 score/reason 回填给原对象，报告需要它自己登记。

    ⚠ 属性名必须与 `__init__` 形参**完全同名**（写成 `case_id`，不是 `_case_id`）：
    deepeval 的 `metrics.utils.metrics.copy_metrics()` 按 `vars(metric) ∩ 各 MRO 类的 __init__ 形参名`
    重建副本，而**真正跑分的是那个副本**——下划线前缀的属性不在形参名集合里，复制时会被丢弃，
    登记就静默失效（报告里 judge_score 全为 null）。改动此处请同步跑
    `test_recording_geval_scores_survive_assert_test`。
    """

    def __init__(self, *args, case_id: Optional[str] = None, **kwargs):
        self.case_id = case_id
        super().__init__(*args, **kwargs)

    def measure(self, test_case, *args, **kwargs):  # type: ignore[override]
        result = super().measure(test_case, *args, **kwargs)
        self._record(test_case)
        return result

    async def a_measure(self, test_case, *args, **kwargs):  # type: ignore[override]
        result = await super().a_measure(test_case, *args, **kwargs)
        self._record(test_case)
        return result

    def _record(self, test_case: Any = None) -> None:
        _record_score(
            self.case_id or _metadata_case_id(test_case),
            getattr(self, "name", None) or "裁判",
            getattr(self, "score", None),
            getattr(self, "reason", None),
            getattr(self, "success", None),
            kind="judge",
        )


def _metadata_case_id(test_case: Any) -> Optional[str]:
    """兜底：即使副本丢了 case_id，test_case.metadata 里仍带着它（由 to_metadata 写入）。"""
    metadata = getattr(test_case, "metadata", None)
    return metadata.get("case_id") if isinstance(metadata, dict) else None


# ---------------------------------------------------------------- GEval 组装

_PARAMS_ALIASES = {
    "INPUT": "INPUT",
    "ACTUAL_OUTPUT": "ACTUAL_OUTPUT",
    "EXPECTED_OUTPUT": "EXPECTED_OUTPUT",
    "RETRIEVAL_CONTEXT": "RETRIEVAL_CONTEXT",
    "CONTEXT": "RETRIEVAL_CONTEXT",
}
_CLAUSE_SPLIT_RE = re.compile(r"[；;。\n]+")


def _evaluation_params(case: DifyEvalCase) -> List[SingleTurnParams]:
    params: List[SingleTurnParams] = []
    for name in case.judge_params or ["INPUT", "ACTUAL_OUTPUT"]:
        canonical = _PARAMS_ALIASES.get(str(name).strip().upper())
        if canonical is None:
            raise ValueError(f"用例 {case.id} 的 judge.params 含未知字段名：{name}")
        params.append(getattr(SingleTurnParams, canonical))
    return params


def rubric_to_steps(rubric: str) -> List[str]:
    """把「应…；应包含…。不得…」的中文 rubric 切成 2-4 条可判定的评估步骤。

    这样 GEval 不必再发一次「生成 evaluation steps」的调用：裁判调用数减半，
    步骤内容固定、可复现（CI 里少一处抖动源）。分不出条目时退回整段作为单步。
    """
    clauses = [c.strip(" \t，,") for c in _CLAUSE_SPLIT_RE.split(rubric or "")]
    steps = [c for c in clauses if len(re.sub(r"\s+", "", c)) >= 4]
    if not steps:
        return [rubric.strip()] if rubric and rubric.strip() else []
    if len(steps) > 4:  # 步骤过多会让裁判逐条打分变碎，尾部合并
        steps = steps[:3] + ["；".join(steps[3:])]
    return steps


def judge_steps_mode() -> str:
    """EVAL_GEVAL_STEPS=split(默认) | auto | single"""
    mode = (os.getenv("EVAL_GEVAL_STEPS") or "split").strip().lower()
    return mode if mode in {"split", "auto", "single"} else "split"


def judge_enabled() -> bool:
    return (os.getenv("EVAL_DISABLE_JUDGE") or "").strip() not in {"1", "true", "yes", "on"}


def build_geval(case: DifyEvalCase, *, model: Optional[DeepEvalBaseLLM] = None) -> Optional[GEval]:
    """按用例的 rubric 构造 GEval 指标；无 rubric 或关掉裁判时返回 None。"""
    if not judge_enabled() or not (case.rubric or "").strip():
        return None
    mode = judge_steps_mode()
    kwargs: Dict[str, Any] = dict(
        case_id=case.id,
        name=_judge_name(case),
        evaluation_params=_evaluation_params(case),
        model=model or get_judge_model(),
        threshold=case.judge_threshold or DEFAULT_JUDGE_THRESHOLD,
        strict_mode=False,
        verbose_mode=(os.getenv("EVAL_VERBOSE_JUDGE") or "").strip() in {"1", "true", "yes"},
    )
    if mode == "auto":
        kwargs["criteria"] = case.rubric
    else:
        steps = (
            [case.rubric.strip()]
            if mode == "single"
            else rubric_to_steps(case.rubric)
        )
        kwargs["evaluation_steps"] = steps or None
        if not steps:
            kwargs["criteria"] = case.rubric
    if kwargs.get("criteria") is None and not kwargs.get("evaluation_steps"):
        return None
    return RecordingGEval(**kwargs)


def _judge_name(case: DifyEvalCase) -> str:
    kind = "JD 质量" if case.workflow_type == 1 else "评分标准质量"
    return f"{kind}裁判"
