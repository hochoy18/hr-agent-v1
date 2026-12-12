"""套件的环境开关与异常分类口径（conftest 与测试共用，避免测试反向 import conftest）。

Prompt A/B（Issue #7 接缝 ③）的预检在本模块：``PROMPT=name@ref[,…]`` 注入经
``preflight_prompt_pins`` 显性预检（畸形/未知名/版本不可达一律 ``EvalSetupError``，
由 conftest 翻成 ``pytest.UsageError``——配置问题必须红，静默兜底冒充钉过的版本
比不跑更有害）。

评估镜像（Issue #20，plan §3 PR-3）:``init_eval_langfuse / eval_trace / flush_eval_traces``
三件套的载体已从 MLflow 换成 Langfuse datasets——评估运行镜像成平台 dataset run
(``environment="evaluation"``),逐 case 挂分、旧版 A/B 数据进 item trace metadata。
纪律与 MLflow 时代相反的地方只有一处:**镜像尽力而为**——平台失联/写入失败记
``mirror_error``(报告留痕),绝不拦门禁;本地 JSON 报告仍是门禁唯一真源
(AC4:未验证绝不冒充绿灯,但绿灯也不欠平台一个)。测试本体只消费 ``eval_trace``;
三套件(dify_deepeval / jd_generate_query / jd_parse_deepeval)的镜像接线全在各自
conftest,套件知识(分数映射表)集中在本文件的 ``_CASE_SCORE_SPECS``/``_SUMMARY_SCORES``。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import uuid
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from app.prompts.loader import PROMPT_PIN_ENV as ENV_PROMPT  # 注入环境变量名单一定义在 loader

ENV_LIVE = "EVAL_RUN_LIVE_DIFY"
ENV_CASES_FILE = "DIFY_EVAL_CASES_FILE"
ENV_CASES_SOURCE = "DIFY_EVAL_CASES_SOURCE"
ENV_PROBE_TIMEOUT = "DIFY_EVAL_PROBE_TIMEOUT"
ENV_INFRA_STATUSES = "DIFY_EVAL_INFRA_STATUSES"
ENV_DISABLE_JUDGE = "EVAL_DISABLE_JUDGE"
ENV_KEEP_PLUGIN = "DIFY_EVAL_KEEP_DEEPEVAL_PLUGIN"

# Prompt A/B（T6）：ENV_PROMPT=注入串名（loader.PROMPT_PIN_ENV 单源，见文件头 import）；
# EVAL_LANGFUSE_TRACE=无注入也开评估镜像/trace（Issue #20 换轨);
# 旧名 EVAL_MLFLOW_TRACE 仍读(运行手册改口径在 #21,过渡期两者等效)
ENV_EVAL_TRACE = "EVAL_LANGFUSE_TRACE"
ENV_EVAL_TRACE_LEGACY = "EVAL_MLFLOW_TRACE"

# 镜像三套件的数据集名(AC2 定死;dataset run 名 = f"{dataset}-{label}-{UTC}")
DATASET_JD_GENERATE = "jd-generate-query"
DATASET_JD_PARSE = "jd-parse"
DATASET_DIFY_DEEPEVAL = "dify-deepeval"
EVAL_ENVIRONMENT = "evaluation"  # AC1:评估侧 trace/score 全部进 evaluation 环境
_RUN_STAMP_FMT = "%Y%m%d_%H%M%S"

# 默认把 5xx/429 视作基础设施抖动（skip）；400/401/403/404 是配置或用例契约问题（fail）。
DEFAULT_INFRA_STATUSES = frozenset({429, 500, 502, 503, 504})
_TRUE = {"1", "true", "yes", "on"}

# 连通性探测的三分类：ok 真跑；unreachable 整组 skip；misconfigured 必须红
PROBE_OK = "ok"
PROBE_UNREACHABLE = "unreachable"
PROBE_MISCONFIGURED = "misconfigured"


def truthy(value: Optional[str]) -> bool:
    return (value or "").strip().lower() in _TRUE


def flag(name: str, default: Optional[str] = None) -> bool:
    return truthy(os.getenv(name, default))


def infra_statuses() -> frozenset:
    raw = os.getenv(ENV_INFRA_STATUSES)
    if not raw:
        return DEFAULT_INFRA_STATUSES
    parsed = {int(part) for part in raw.replace(";", ",").split(",") if part.strip().isdigit()}
    return frozenset(parsed) or DEFAULT_INFRA_STATUSES


def skip_unless_live() -> bool:
    """是否需要真实 Dify：未开开关时返回 False（由调用方 skip）。"""
    return flag(ENV_LIVE)


def eval_trace_flag() -> bool:
    """评估镜像/trace 开关（新名或旧 MLflow 时代的名字都认,过渡期等效）。"""
    return flag(ENV_EVAL_TRACE) or flag(ENV_EVAL_TRACE_LEGACY)


def classify_status(status: Optional[int]) -> str:
    """HTTP 状态的统一口径：<400 正常；抖动集合内算基础设施问题（skip）；其余算配置/契约错误（fail）。

    探测与单条调用共用它，保证「同一类错误不会一处 skip 一处 fail」。
    """
    code = int(status or 0)
    if code < 400:
        return PROBE_OK
    return PROBE_UNREACHABLE if code in infra_statuses() else PROBE_MISCONFIGURED


# ------------------------------------------------------- Prompt A/B（T6，Issue #7）


class EvalSetupError(RuntimeError):
    """评估 A/B 装配失败：PROMPT 注入畸形/名字未登记/钉的版本不可达。

    属配置问题——conftest 翻成 pytest.UsageError，整场会话显性红。
    （Issue #20 起 Langfuse 平台本身失联不再是装配失败——那是镜像故障，
    走 ``mirror_error`` 留痕、门禁照跑。）"""


_prompt_versions: Dict[str, str] = {}  # preflight 产物：{name: "name@vN"}（实际钉到的版本）


def preflight_prompt_pins() -> Dict[str, str]:
    """PROMPT 注入预检：解析 → 名字已登记 → 每个名字真实解析到 registry 版本。

    返回 ``{name: "name@vN"}``（别名注入也记录解析出的数值版本，A/B 报告里是
    硬证据）并缓存进模块状态；无注入返回 {}。任何不成立抛 ``EvalSetupError``——
    loader 对注入失联的纪律是「回退 + pinned 留痕」（业务不破），评估侧据此判
    A/B 无效必须红，绝不能拿着兜底常量当某个版本的成绩。
    """
    global _prompt_versions
    _prompt_versions = {}
    raw = (os.getenv(ENV_PROMPT) or "").strip()
    if not raw:
        return {}
    from app.prompts.catalog import PROMPTS
    from app.prompts.loader import SOURCE_FALLBACK, load_prompt, parse_prompt_pins

    try:
        pins = parse_prompt_pins(raw)
    except ValueError as exc:
        raise EvalSetupError(str(exc)) from exc
    unknown = [n for n in pins if n not in PROMPTS]
    if unknown:
        raise EvalSetupError(f"{ENV_PROMPT} 注入的名字未在 catalog 登记：{unknown}")
    resolved: Dict[str, str] = {}
    for name, ref in pins.items():
        rp = load_prompt(name)  # 注入在 loader 内压过白名单与默认别名
        if rp.source == SOURCE_FALLBACK or rp.version is None or not rp.pinned:
            raise EvalSetupError(
                f"{name}@{ref} 未能从 registry 解析（失联/版本不存在/别名未晋升，"
                f"实得 source={rp.source} version={rp.version}）——Langfuse 起了吗？"
                f"LANGFUSE_* 配置对吗？该版本注册了吗？"
            )
        resolved[name] = f"{name}@v{rp.version}"
    _prompt_versions = resolved
    return resolved


# ------------------------------------------------- 评估镜像（Issue #20，Langfuse datasets）


def _new_state() -> Dict[str, Any]:
    """镜像进程态。字段：client / dataset / dataset_id / run_name / experiment_id /
    items(case_id→条目) / traces(case_id→live trace 坐标) / init_error /
    mirror_errors[] / mirrored。"""
    return {
        "client": None,
        "dataset": None,
        "dataset_id": None,
        "run_name": None,
        "experiment_id": None,
        "run_metadata": {},
        "items": {},
        "traces": {},
        "init_error": None,
        "mirror_errors": [],
        "mirrored": 0,
    }


_state: Dict[str, Any] = _new_state()
_mirror_active = False  # eval_trace/镜像是否生效（init_eval_langfuse 成功后为 True）


def utc_stamp() -> str:
    """run 名里的 UTC 戳——与各套件报告文件名的 `utc_stamp()` 同一形态。"""
    return dt.datetime.now(dt.timezone.utc).strftime(_RUN_STAMP_FMT)


def eval_langfuse_active() -> bool:
    return _mirror_active


def eval_dataset_name() -> Optional[str]:
    return _state["dataset"] if _mirror_active else None


def eval_run_name() -> Optional[str]:
    return _state["run_name"] if _mirror_active else None


def mirror_error() -> Optional[str]:
    """init/镜像/flush 全程留痕（报告 `_meta.mirror_error` 读它）。"""
    errors: List[str] = []
    if _state["init_error"]:
        errors.append(_state["init_error"])
    errors.extend(_state["mirror_errors"])
    return "; ".join(errors) if errors else None


def eval_mirror_state() -> Dict[str, Any]:
    """报告 `_meta.mirror` 段：平台侧对账用的坐标（run/dataset/experiment/条目数）。"""
    return {
        "environment": EVAL_ENVIRONMENT,
        "dataset": _state["dataset"],
        "dataset_id": _state["dataset_id"],
        "run_name": _state["run_name"],
        "experiment_id": _state["experiment_id"],
        "items": len(_state["items"]),
        "mirrored_cases": _state["mirrored"],
    }


def print_mirror_summary(
    state: Optional[Dict[str, Any]], error: Optional[str] = None
) -> None:
    """三套件 conftest 收尾共用的镜像盖章行(原三处逐字重复,收敛单源)。

    只印已验证的事实:激活态才有 dataset/run/镜像数行;平台故障走 [warn] 行,
    未激活则两行皆无——绝不粉饰(AC4 不冒充绿灯)。
    """
    if error:
        print(f"[warn] langfuse mirror:{error}")
    if state:
        print(
            f"[langfuse mirror] evaluation｜dataset={state['dataset']}｜run={state['run_name']}"
            f"｜镜像 {state['mirrored_cases']}/{state['items']} 条"
        )


def _note_mirror_error(msg: str) -> None:
    _state["mirror_errors"].append(msg[:400])


def _build_client() -> Tuple[Any, Optional[str]]:
    """评估专用 Langfuse client（environment=evaluation,与业务门面独立实例）。

    独立于 app.core.observability 的门面:业务 client 带 mask_otel_spans 钩子且
    environment 是业务口径;评估镜像要原文证据 + evaluation 环境,互不牵制。

    原文出网的边界(ADR-0004 脱敏红线):三套 golden 用例全为合成夹具——
    2026-12-11 对 evals/agent_cases/、evals/jd_parse_cases/、dify_eval_cases.py
    形态嗅探,手机号/身份证/个人邮箱 0 命中。若未来混入真实简历用例,本面
    必须复用门面的 mask 口径或先脱敏再入库,不得沿用"原文证据"。
    """
    from app.core.config import settings

    public_key = (settings.LANGFUSE_PUBLIC_KEY or "").strip()
    secret_key = (settings.LANGFUSE_SECRET_KEY or "").strip()
    base_url = (settings.LANGFUSE_BASE_URL or "").strip()
    if not (public_key and secret_key and base_url):
        return None, "LANGFUSE_PUBLIC_KEY/SECRET_KEY/BASE_URL 未配置齐,镜像未激活"
    try:
        from langfuse import Langfuse

        return Langfuse(
            public_key=public_key,
            secret_key=secret_key,
            base_url=base_url,
            environment=EVAL_ENVIRONMENT,
        ), None
    except Exception as exc:
        return None, f"Langfuse client 构造失败: {type(exc).__name__}: {exc}"


def _stable_item_id(dataset: str, case_id: str) -> str:
    """条目 id 按 (dataset, case_id) 稳定 → 重复 run 不堆重复条目(create_dataset_item
    带 id 即 upsert;id 全局唯一,故掺入 dataset 名)。"""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"langfuse-eval-item/{dataset}/{case_id}"))


def _derive_experiment_id(client: Any, dataset_id: str, run_name: str) -> str:
    """experiment(=dataset run) id:优先用 SDK 与服务端逐字节一致的推导
    (``["langfuse-experiment-v1", project, dataset, run]`` SHA-256 前 16 hex),
    保证挂 aggregate 分时 ``dataset_run_id`` 与服务端合成的 run id 对得上。

    ⚠️ SDK 私有耦合(`_get_project_id/_create_experiment_id`):5.3.0 实测存在,
    失联则退自算稳定 id(同 run 名可重入,但跨端 join 不保证)——契约哨兵测试盯它们。
    """
    try:
        project_id = client._get_project_id()
        if project_id:
            eid = client._create_experiment_id(
                project_id=project_id, dataset_id=dataset_id, run_name=run_name
            )
            if eid:
                return str(eid)
    except Exception:
        pass
    payload = json.dumps(
        ["hr-agent-eval-run-fallback", dataset_id, run_name], separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def init_eval_langfuse(
    *,
    dataset: str,
    items: Sequence[Dict[str, Any]],
    label: Optional[str] = None,
    attach_only: bool = False,
    client: Any = None,
) -> Optional[str]:
    """把镜像会话挂上 Langfuse：确保 dataset → upsert dataset items → 定 run 名。

    成功返回 None 并激活 eval_trace/mirror；任何平台问题只返回/记录错误说明并让
    会话保持未激活（镜像故障不拦门禁——与旧 MLflow 时代 init 上抛、conftest 翻
    UsageError 的红线纪律**相反**,这是 Issue #20 的刻意换轨:门禁真源是本地报告）。

    - ``dataset``：三常量名之一（AC2）；同会话二次调用幂等（不重建 run、不重复写）。
    - ``items``：``[{id, input, expected_output, metadata}]``（golden 用例,套件 conftest 组装）。
      controller 侧空集=用例集读取失败,直接软拒(不激活)——否则每条 case 都记
      "不在 dataset items",镜像形同虚设还冒充绿灯。
    - ``attach_only``：xdist worker 会话挂名专用——不写 items(由 controller 单点写),
      只让本进程 eval_trace 能起 live 用例 span。
    - ``client``：注入缝（单测给假 client;生产留 None 走 ``_build_client``）。
    """
    global _state, _mirror_active
    if _mirror_active and _state["dataset"] == dataset:
        return None
    if _mirror_active:
        return f"会话已挂在数据集 {_state['dataset']},不能再挂 {dataset}"

    if client is None:
        client, err = _build_client()
        if err:
            _state["init_error"] = err
            return err
    if not items and not attach_only:
        # 放在 client 构造后、auth 前:keys 缺失的现场留痕优先于空集(与旧测试钉法一致),
        # 空集则在触碰平台前软拒
        err = f"dataset {dataset} items 为空(用例集读取失败?),镜像未激活"
        _state["init_error"] = err
        return err
    try:
        if not client.auth_check():
            err = "Langfuse auth_check 失败(key 不对或平台失联)"
            _state["init_error"] = err
            return err
    except Exception as exc:
        err = f"Langfuse auth_check 异常: {type(exc).__name__}: {exc}"
        _state["init_error"] = err
        return err

    dataset_id: Optional[str] = None
    try:
        ds = client.get_dataset(dataset)
        dataset_id = getattr(ds, "id", None)
    except Exception:
        dataset_id = None
    if dataset_id is None:
        try:
            ds = client.create_dataset(
                name=dataset,
                description="HR-Agent 评估镜像数据集(Issue #20)——本地报告为真源,平台 run 供跨轮对比",
            )
            dataset_id = getattr(ds, "id", None)
        except Exception as exc:
            err = f"dataset {dataset} 初建失败: {type(exc).__name__}: {exc}"
            _state["init_error"] = err
            return err
    if not dataset_id:
        err = f"dataset {dataset} 无 id(get/create 都未取到)"
        _state["init_error"] = err
        return err

    item_map: Dict[str, Dict[str, Any]] = {}
    for entry in items:
        case_id = str(entry.get("id") or "").strip()
        if not case_id:
            _note_mirror_error("item 缺 id,跳过")
            continue
        item_id = _stable_item_id(dataset, case_id)
        try:
            client.create_dataset_item(
                dataset_name=dataset,
                id=item_id,
                input=entry.get("input"),
                expected_output=entry.get("expected_output"),
                metadata=entry.get("metadata") or {},
            )
            item_map[case_id] = {
                "item_id": item_id,
                "input": entry.get("input"),
                "expected_output": entry.get("expected_output"),
                "metadata": entry.get("metadata") or {},
            }
        except Exception as exc:
            _note_mirror_error(f"item {case_id} 写入失败: {type(exc).__name__}: {exc}")
    if items and not item_map:
        err = f"dataset items 初建全部失败({len(items)} 条)"
        _state["init_error"] = _state["init_error"] or err
        return err

    run_name = f"{dataset}-{(label or 'live').strip() or 'live'}-{utc_stamp()}"
    state = _new_state()
    state.update(
        {
            "client": client,
            "dataset": dataset,
            "dataset_id": dataset_id,
            "run_name": run_name,
            "experiment_id": _derive_experiment_id(client, dataset_id, run_name),
            "run_metadata": {
                "dataset": dataset,
                "label": label or "live",
                "prompt_injection": (os.getenv(ENV_PROMPT) or "").strip() or None,
                "resolved_versions": dict(_prompt_versions),
            },
            "items": item_map,
            # 个别 item 失败(mirror_errors)要带进健康会话——那是真账;init_error 不带:
            # 走到这里本轮 init 已成功,早先失败尝试的残留会让 mirror_error() 在健康
            # 镜像上假红(与"未验证绝不冒充绿灯"同源的反向失真)。新态保持 None。
            "mirror_errors": _state["mirror_errors"],
        }
    )
    _state = state
    _mirror_active = True
    return None


@contextmanager
def eval_trace(case_id: str) -> Iterator[Any]:
    """AC1 载体：一条用例 = 一条 trace（span `dify_eval:{case_id}`，evaluation 环境）。

    #20 换轨注记：span 上的 ``eval_case_id/eval_prompt_pin/eval_prompt_versions``
    标签保留(两轮 A/B 按标签筛同一用例);prompt 的 trace 可见性走 Langfuse 原生
    链接(#19,业务门面)。这里**只开观测 span,不做 dataset run 关联**——逐 case
    结果要到 sessionfinish 汇总后才知道,run 关联/挂分在 ``mirror_eval_traces``
    统一做(每 case 另起一条携带完整分数的 run trace)。
    平台起不来 span 时降级为透传(None),绝不把观测故障变成用例失败；未激活时
    原样透传（离线默认路径零平台触碰，纪律不变）。
    """
    if not _mirror_active:
        yield None
        return
    client = _state["client"]
    metadata = {
        "eval_case_id": case_id,
        "eval_prompt_pin": (os.getenv(ENV_PROMPT) or "").strip() or "(none)",
        "eval_prompt_versions": json.dumps(
            _prompt_versions, ensure_ascii=False, sort_keys=True
        ),
        "eval_run": _state["run_name"],
    }
    cm = None
    span = None
    try:
        cm = client.start_as_current_observation(
            as_type="span", name=f"dify_eval:{case_id}", metadata=metadata
        )
        span = cm.__enter__()
    except Exception as exc:
        _note_mirror_error(f"eval_trace {case_id} 起 span 失败: {type(exc).__name__}: {exc}")
        yield None
        return
    _state["traces"][case_id] = (
        getattr(span, "trace_id", None),
        getattr(span, "id", None),
    )
    exc_info: Tuple[Any, ...] = (None, None, None)
    try:
        yield span
    except BaseException as exc:  # 用例异常照常上抛,但 span 必须闭环
        exc_info = (type(exc), exc, exc.__traceback__)
        raise
    finally:
        try:
            cm.__exit__(*exc_info)
        except Exception as close_exc:
            _note_mirror_error(
                f"eval_trace {case_id} 关 span 失败: {type(close_exc).__name__}: {close_exc}"
            )


# ---- 分数映射：本地报告字段 → 平台 score（名字一致,门禁对账「逐指标一致」读名字）----

# 每套件:row 字段 → (score 名, data_type)。NUMERIC 收 int/float(含 bool→显式排除),
# BOOLEAN 收 bool,CATEGORICAL 收 str。缺值/None 跳过(镜像只挂实际跑出的分)。
_CASE_SCORE_SPECS: Dict[str, Sequence[Tuple[str, str, str]]] = {
    DATASET_JD_GENERATE: (
        # 四线(AC3):对齐/规约/合规三线 NUMERIC + arena CATEGORICAL;
        # 其余明细(case_pass/新旧 rule/format/outputs)全进 item trace metadata
        ("alignment_score", "alignment_score", "NUMERIC"),
        ("rubric_score", "rubric_score", "NUMERIC"),
        ("compliance_score", "compliance_score", "NUMERIC"),
        ("arena_winner", "arena_winner", "CATEGORICAL"),
    ),
    DATASET_JD_PARSE: (
        ("rule_score", "rule_score", "NUMERIC"),
        ("judge_score_mean", "judge_score", "NUMERIC"),
        ("case_pass", "case_pass", "BOOLEAN"),
        ("fallback_hits", "fallback_hits", "NUMERIC"),
    ),
    DATASET_DIFY_DEEPEVAL: (
        ("judge_score", "judge_score", "NUMERIC"),
        ("outcome", "outcome", "CATEGORICAL"),
        ("duration_seconds", "duration_seconds", "NUMERIC"),
    ),
}

# run 级 aggregate 分(挂 dataset_run_id,名字 = 报告 summary 键)
_SUMMARY_SCORES: Dict[str, Sequence[str]] = {
    DATASET_JD_GENERATE: (
        "executed",
        "case_pass_rate",
        "compliance_pass_rate",
        "format_pass_rate",
        "avg_alignment",
        "arena_new_win_rate",
        "fidelity_pass_rate",
        "avg_rubric",
        "avg_compliance_judge",
        "avg_new_rule_score",
        "avg_old_rule_score",
        "old_format_pass_rate",
        "old_compliance_pass_rate",
        "arena_new_wins",
        "arena_old_wins",
        "arena_ties",
        "arena_ran",
        "skipped_infra",
    ),
    DATASET_JD_PARSE: (
        "executed",
        "passed",
        "pass_rate",
        "avg_rule_score",
        "avg_judge_score",
        "fallback_case_count",
        "fallback_total_hits",
        "format_violation_case_count",
        "avg_raw_len",
        "avg_llm_ms",
    ),
    DATASET_DIFY_DEEPEVAL: (
        "total_cases",
        "executed_cases",
        "passed_cases",
        "failed_cases",
        "skipped_cases",
        "pass_rate",
        "average_rule_score",
        "average_judge_score",
    ),
}

# item trace metadata 里要留全量行数据;这几项走 span 顶层(input/output),不重复塞
_OUTPUT_FIELD_BY_DATASET = {DATASET_JD_GENERATE: "new_output"}

# 旧版 A/B 侧的字段前缀(AC3:进同 item trace 的 metadata,不是 score)
_OLD_SIDE_PREFIX = "old_"


def _is_number(value: Any) -> bool:
    """NUMERIC 口径:bool 是 int 子类,True 会冒充 1.0 分数——必须显式排除
    (pass/fail 该走 BOOLEAN/CATEGORICAL 线,混进 NUMERIC 即假数据)。"""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def is_executed_row(row: Dict[str, Any]) -> bool:
    """行是否真跑过:dify 报告 case_results 混着 skip/not-run,镜像与统计都不该碰
    (skip 不制造空 trace 噪音)。conftest 与 P6 对账脚本共用——两处口径漂移即对账假红。"""
    return row.get("outcome") not in ("skipped", "not-run", None)


def _row_score_values(dataset: str, row: Dict[str, Any]) -> List[Tuple[str, Any, str]]:
    """行 → [(score 名, value, data_type)]；dify 的 rule_scores dict 也展开。"""
    out: List[Tuple[str, Any, str]] = []
    derived = dict(row)
    if dataset == DATASET_JD_PARSE:
        scores = [s for s in (row.get("judge_scores") or []) if _is_number(s)]
        if scores:
            derived["judge_score_mean"] = round(sum(scores) / len(scores), 4)
    for field, name, dtype in _CASE_SCORE_SPECS.get(dataset, ()):
        value = derived.get(field)
        if value is None:
            continue
        if dtype == "NUMERIC" and not _is_number(value):
            continue
        if dtype == "BOOLEAN" and not isinstance(value, bool):
            continue
        if dtype == "CATEGORICAL" and not isinstance(value, str):
            continue
        out.append((name, value, dtype))
    if dataset == DATASET_DIFY_DEEPEVAL:
        for metric, score in (row.get("rule_scores") or {}).items():
            if _is_number(score):
                out.append((str(metric), float(score), "NUMERIC"))
    return out


def _row_trace_metadata(dataset: str, row: Dict[str, Any]) -> Dict[str, Any]:
    """item trace 的 metadata = 整行结果(含旧版 A/B 数据)+ 对账锚点。"""
    meta: Dict[str, Any] = {
        "case_id": row.get("case_id"),
        "eval_run": _state["run_name"],
        "environment": EVAL_ENVIRONMENT,
    }
    live = _state["traces"].get(str(row.get("case_id")))
    if live:
        meta["live_trace_id"] = live[0]
        meta["live_root_observation_id"] = live[1]
    for key, value in row.items():
        if key == "case_id" or value is None:
            continue
        if key == _OUTPUT_FIELD_BY_DATASET.get(dataset):
            continue  # 新版输出走 span output,不在 metadata 重复
        meta[key] = value
    return meta


def _set_experiment_attributes(span: Any, item: Dict[str, Any]) -> None:
    """在 mirror 根 span 上直写 experiment/item 的 OTel 属性——平台据此合成 dataset run。

    不走 SDK 的 propagate 通道:它见到 root_observation_id 会强改
    environment=sdk-experiment(实测 5.3.0),而 AC1 要 evaluation。属性名是公开常量
    (LangfuseOtelSpanAttributes),写属性这步碰私有 ``span._otel_span``(哨兵测试盯)。
    """
    from langfuse import LangfuseOtelSpanAttributes as _A

    attrs: Dict[str, Any] = {
        _A.EXPERIMENT_ID: _state["experiment_id"],
        _A.EXPERIMENT_NAME: _state["run_name"],
        _A.EXPERIMENT_DATASET_ID: _state["dataset_id"],
        _A.EXPERIMENT_ITEM_ID: item["item_id"],
        _A.EXPERIMENT_ITEM_EXPECTED_OUTPUT: json.dumps(
            item.get("expected_output"), ensure_ascii=False
        ),
        _A.EXPERIMENT_ITEM_METADATA: json.dumps(
            item.get("metadata") or {}, ensure_ascii=False
        ),
        _A.EXPERIMENT_METADATA: json.dumps(_state["run_metadata"], ensure_ascii=False),
        _A.EXPERIMENT_ITEM_ROOT_OBSERVATION_ID: str(span.id),
        _A.ENVIRONMENT: EVAL_ENVIRONMENT,
    }
    otel_span = getattr(span, "_otel_span", None)
    if otel_span is None or not hasattr(otel_span, "set_attribute"):
        raise RuntimeError("SDK span 缺 _otel_span.set_attribute(私有耦合断链,查 5.x 版本文档)")
    for key, value in attrs.items():
        if value is None:
            continue
        try:
            otel_span.set_attribute(key, value if isinstance(value, (str, int, float, bool)) else str(value))
        except Exception:
            pass  # 单属性写不进(OTel 限额)不拖垮整条镜像,run 关联缺了由读回层暴露


def _mirror_case(client: Any, case_id: str, item: Dict[str, Any], row: Dict[str, Any]) -> None:
    output_field = _OUTPUT_FIELD_BY_DATASET.get(_state["dataset"])
    output = row.get(output_field) if output_field else None
    with client.start_as_current_observation(
        as_type="span",
        name=f"eval_run:{case_id}",
        input=item.get("input"),
        output=output,
        metadata=_row_trace_metadata(_state["dataset"], row),
    ) as span:
        _set_experiment_attributes(span, item)
        trace_id = getattr(span, "trace_id", None)
        observation_id = getattr(span, "id", None)
    for name, value, dtype in _row_score_values(_state["dataset"], row):
        client.create_score(
            name=name,
            value=value,
            data_type=dtype,
            trace_id=trace_id,
            observation_id=observation_id,
            environment=EVAL_ENVIRONMENT,
            comment=f"镜像自本地报告 run={_state['run_name']}",
        )


def mirror_eval_traces(
    rows: Sequence[Dict[str, Any]], summary: Optional[Dict[str, Any]] = None
) -> Optional[str]:
    """sessionfinish 镜像:逐 case 起 run trace(input/output/metadata + experiment 属性)
    并挂分,summary 的 run 级指标另挂 dataset_run_id 分(名字=报告键,门禁对账按名比)。

    返回失败说明(同时进 ``mirror_error()``),**永不抛**——镜像故障不许改判用例
    (AC4)。未激活时静默 None(离线/无镜像路径零平台触碰)。单 case 失败不连坐,
    其余照挂;缺 item 的 case 记一条错误跳过。
    """
    if not _mirror_active:
        return None
    client = _state["client"]
    dataset = _state["dataset"]
    mark = len(_state["mirror_errors"])
    for row in rows:
        case_id = str(row.get("case_id") or "").strip()
        if not case_id:
            _note_mirror_error("row 缺 case_id,跳过")
            continue
        item = _state["items"].get(case_id)
        if item is None:
            _note_mirror_error(f"case {case_id} 不在 dataset items,跳过镜像")
            continue
        try:
            _mirror_case(client, case_id, item, row)
            _state["mirrored"] += 1
        except Exception as exc:
            _note_mirror_error(f"mirror case {case_id}: {type(exc).__name__}: {exc}")
    if summary:
        for key in _SUMMARY_SCORES.get(dataset, ()):
            value = summary.get(key)
            # 保持 isinstance 内联(_is_number 不做类型收窄;bool 口径见其 docstring)
            if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            try:
                client.create_score(
                    name=key,
                    value=float(value),
                    data_type="NUMERIC",
                    dataset_run_id=_state["experiment_id"],
                    environment=EVAL_ENVIRONMENT,
                    comment=f"镜像自本地报告 summary(run={_state['run_name']})",
                )
            except Exception as exc:
                _note_mirror_error(f"summary score {key}: {type(exc).__name__}: {exc}")
    new = _state["mirror_errors"][mark:]
    if not new:
        return None
    head = "; ".join(new[:3])
    return f"mirror_eval_traces: {head}" + (f" …(+{len(new) - 3})" if len(new) > 3 else "")


def prompt_meta_section() -> Dict[str, Any]:
    """报告 _meta.prompt 段：两轮 A/B 报告的差异应只剩 resolved_versions 与分数。

    #20 起 ``mlflow_experiment`` 键换成 ``langfuse_eval_run``(镜像 run 名)——
    A/B 轮次的平台侧坐标即在此留痕。"""
    return {
        "injection": (os.getenv(ENV_PROMPT) or "").strip() or None,
        "resolved_versions": dict(_prompt_versions),
        "langfuse_eval_run": eval_run_name(),
    }


def flush_eval_traces() -> Optional[str]:
    """把异步导出队列里的评估 span 落平台（worker/conftest 退出前调，返回失败说明或 None）。

    不抛异常：落盘失败只影响 UI 里缺证据,不该把已跑完的用例改判失败(镜像故障纪律)。
    """
    if not _mirror_active:
        return None
    try:
        client = _state["client"]
        client.flush()
        return None
    except Exception as exc:
        msg = f"flush_eval_traces: {type(exc).__name__}: {exc}"
        _note_mirror_error(msg)
        return msg


def reset_eval_mirror_state() -> None:
    """进程态清零（单测/异常恢复用;生产路径 conftest 一 session 一次 init 不需要）。"""
    global _state, _mirror_active
    _state = _new_state()
    _mirror_active = False
