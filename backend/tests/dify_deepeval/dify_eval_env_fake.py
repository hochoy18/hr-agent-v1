"""评估镜像单测的假 Langfuse client（Issue #20）。

shim 的全部平台触碰都收敛为 `client.<method>(...)` 调用（数据集/条目/分数/flush/
start_as_current_observation），本假件把这些调用逐条记录成可对账的清单，并支持
按方法名注入异常/一次性故障——镜像故障注入测试（AC4）的注入缝。

纪律：假件只做「调用记录 + 可控抛错」，绝不模拟平台语义（平台语义由
scripts/test_langfuse_p6_eval_mirror.py 活体读回验证,离线假绿不算数）。
"""
from __future__ import annotations

import itertools
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Dict, List, Optional


class FakeOtelSpan:
    def __init__(self, sink: Dict[str, Any]):
        self._sink = sink

    def set_attribute(self, key: str, value: Any) -> None:
        if not isinstance(value, (str, int, float, bool)):
            raise TypeError(f"OTel set_attribute 不收 {type(value).__name__}")
        self._sink[key] = value


class FakeSpan:
    """记录实验属性直写与生命周期（enter/exit）的假 observation。"""

    def __init__(self, span_id: str, trace_id: str, kwargs: Dict[str, Any]):
        self.id = span_id
        self.trace_id = trace_id
        self.kwargs = kwargs
        self.attributes: Dict[str, Any] = {}
        self._otel_span = FakeOtelSpan(self.attributes)
        self.entered = 0
        self.exits: List[tuple] = []

    def metadata(self) -> Optional[Dict[str, Any]]:
        return self.kwargs.get("metadata")


class FakeLangfuse:
    def __init__(self, *, auth_ok: bool = True, known_datasets: Optional[Dict[str, str]] = None):
        self.auth_ok = auth_ok
        self.known_datasets = dict(known_datasets or {})  # name → dataset id
        self.calls: List[str] = []
        self.datasets_created: List[Dict[str, Any]] = []
        self.items_written: List[Dict[str, Any]] = []
        self.spans: List[FakeSpan] = []
        self.scores: List[Dict[str, Any]] = []
        self.flushes = 0
        self.fail: Dict[str, Any] = {}  # method → exception 或 exception 列表(按次弹出)
        self._ids = itertools.count(1)
        self._exhaust_after: Dict[str, int] = {}  # method → 成功次数后开始抛
        self._ok: Dict[str, int] = {}  # method → 未抛错的调用次数

    # ------------------------------------------------------------------ 故障注入

    def arm(self, method: str, exc: BaseException) -> None:
        self.fail[method] = exc

    def arm_times(self, method: str, exc: BaseException, times: int) -> None:
        self.fail[method] = [exc] * times

    def arm_after(self, method: str, exc: BaseException, succeed_first: int) -> None:
        """前 N 次成功、之后每次抛——测「跑到中途平台失联」不连坐。"""
        self.fail[method] = None
        self._exhaust_after[method] = succeed_first
        self._exhaust_exc = exc

    def _maybe_fail(self, method: str) -> None:
        if method in self._exhaust_after:
            limit = self._exhaust_after[method]
            if self._ok.get(method, 0) >= limit:
                raise self._exhaust_exc
            self._ok[method] = self._ok.get(method, 0) + 1
            return
        spec = self.fail.get(method)
        if isinstance(spec, list):
            if not spec:
                return
            raise spec.pop(0)
        if isinstance(spec, BaseException):
            raise spec

    # ------------------------------------------------------------------ API 面

    def auth_check(self) -> bool:
        self._maybe_fail("auth_check")
        return self.auth_ok

    def get_dataset(self, name: str) -> Any:
        self.calls.append("get_dataset")
        self._maybe_fail("get_dataset")
        if name in self.known_datasets:
            return SimpleNamespace(id=self.known_datasets[name])
        raise RuntimeError(f"404 {name}")

    def create_dataset(self, *, name: str, description: Optional[str] = None, **kw: Any) -> Any:
        self.calls.append("create_dataset")
        self._maybe_fail("create_dataset")
        self.datasets_created.append({"name": name, "description": description, **kw})
        return SimpleNamespace(id=f"ds-{name}")

    def create_dataset_item(self, **kw: Any) -> Any:
        self.calls.append("create_dataset_item")
        self._maybe_fail("create_dataset_item")
        self.items_written.append(kw)
        return SimpleNamespace(id=kw.get("id"))

    def create_score(self, **kw: Any) -> Any:
        self.calls.append("create_score")
        self._maybe_fail("create_score")
        self.scores.append(kw)
        return SimpleNamespace(id=f"score-{next(self._ids)}")

    @contextmanager
    def start_as_current_observation(self, **kw: Any):
        self.calls.append("start_as_current_observation")
        self._maybe_fail("start_as_current_observation")
        span = FakeSpan(
            span_id=f"obs-{next(self._ids):06d}",
            trace_id=f"trace-{next(self._ids):06d}",
            kwargs=kw,
        )
        self.spans.append(span)
        span.entered += 1
        try:
            yield span
        finally:
            span.exits.append((kw.get("name"), "closed"))

    def flush(self) -> None:
        self.calls.append("flush")
        self._maybe_fail("flush")
        self.flushes += 1

    # 读回辅助

    def span_by_name(self, name: str) -> Optional[FakeSpan]:
        return next((s for s in self.spans if s.kwargs.get("name") == name), None)

    def scores_named(self, name: str) -> List[Dict[str, Any]]:
        return [s for s in self.scores if s.get("name") == name]
