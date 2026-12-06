"""一致性闸门(Issue #7 AC2/AC3):事实源改动未 sync → 本测试红;sync 后绿。

两层:
- 机制层(离线,永不跳过):用真实 catalog 演示红绿翻转——判定只认
  ``app.prompts.sync.check_drift``,与 CLI ``--check``、下面的活体门同一实现,
  不存在第二套 hash(AC3);
- 活体门(连真实 registry):先探活,server 不可达整体 skip——一致性检查是
  "有 registry 的环境里防漂移"的 CI 门禁,不该把没起 server 的开发机变红。
  真实环境的红绿双向演练(改→红→sync→绿→清理回 Git 终态)见
  scripts/test_mlflow_p6_deepeval_ab.py。
"""
from __future__ import annotations

from dataclasses import replace

import httpx
import pytest

from app.core.config import settings
from app.prompts.catalog import GLOBAL_SYSTEM, PROMPTS
from app.prompts.sync import (
    STATUS_IN_SYNC,
    RegistryLatest,
    check_drift,
    drift_reason,
    run_check,
)


def _server_reachable() -> bool:
    """GET /health → 200 才算可达;任何异常/超时按不可达(2s 封顶,不拖慢收集)。"""
    try:
        resp = httpx.get(f"{settings.MLFLOW_TRACKING_URI.rstrip('/')}/health", timeout=2.0)
        return resp.status_code == 200
    except Exception:
        return False


def _catalog_registry_latest() -> dict:
    """基线:registry 与事实源全量同内容(模拟"刚 sync 完")。"""
    return {n: RegistryLatest(version=1, template=spec.template) for n, spec in PROMPTS.items()}


class TestDriftGateMechanism:
    """红绿机制(离线):事实源改了没 sync 即红,sync 对齐即绿。"""

    def test_all_green_when_registry_mirrors_catalog(self):
        assert all(f.status == STATUS_IN_SYNC for f in check_drift(PROMPTS, _catalog_registry_latest()))

    def test_unsynced_change_red_until_synced(self):
        """AC2 的离线镜像:改 global.system 文案不 sync → DRIFTED;sync 后 → IN_SYNC。"""
        edited = replace(PROMPTS[GLOBAL_SYSTEM], template=[{"role": "system", "content": "改了没同步"}])
        catalog = {**PROMPTS, GLOBAL_SYSTEM: edited}
        offenders = [f for f in check_drift(catalog, _catalog_registry_latest()) if f.status != STATUS_IN_SYNC]
        assert [f.name for f in offenders] == [GLOBAL_SYSTEM]  # 只揪肇事名字
        assert GLOBAL_SYSTEM in drift_reason(offenders[0])  # 失败信息自含名字,可直接抄进 CI 日志
        synced = _catalog_registry_latest()
        synced[GLOBAL_SYSTEM] = RegistryLatest(2, edited.template)  # sync 的效果 = registry 追上事实源
        assert all(f.status == STATUS_IN_SYNC for f in check_drift(catalog, synced))


@pytest.mark.skipif("not _server_reachable()", reason="MLflow server 不可达:活体一致性门跳过(离线机制层仍执行)")
class TestRegistryConsistencyLive:
    """活体门:真实 registry 必须与 Git 事实源逐字节一致(ADR 0001 的机器执行面)。"""

    def test_catalog_matches_registry(self):
        offenders = [f for f in run_check() if f.status != STATUS_IN_SYNC]
        assert not offenders, (
            "Git 事实源与 MLflow registry 已漂移:\n"
            + "\n".join("  - " + drift_reason(f) for f in offenders)
            + "\n修复:backend/ 下 `python scripts/sync_prompts.py` 后复跑;判据与流程见 docs/runbook-mlflow.md"
        )
