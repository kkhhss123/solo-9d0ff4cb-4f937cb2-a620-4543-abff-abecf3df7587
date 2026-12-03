"""删源原子性测试：台账写失败保留现场、提交中断重启恢复、重复提交幂等。

覆盖任务点名的三类现场：
1. 正常删源（单键 / 整槽最后一键带槽位切换）；
2. 台账写入失败 -> 接口 503、源键与槽位/版本/成功流水全保留 -> 解除后重试成功；
3. 提交途中进程退出 -> 重启后每个键处于完整提交前/提交后状态，重复提交只记一次成功。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.services import Drill, DrillError
from app.storage import LedgerUnavailable

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CRASH_DRIVER = PROJECT_ROOT / "scripts" / "crash_driver.py"
SLOT = 4877
SLOT_KEYS = [
    "order:{batch-001}:meta",
    "order:{batch-001}:items",
    "order:{batch-001}:payment",
    "order:{batch-001}:shipping",
]
LAST_KEY = "order:{batch-001}:meta"


def _deleted_events(drill: Drill, key: str) -> list[dict]:
    return [e for e in drill.list_events(key=key) if e["result"] == "deleted"]


def _prepare_slot_with_one_source_key(drill: Drill) -> None:
    """复制整槽后逐键删源，使槽 4877 只剩 LAST_KEY 一个源键（用于切槽场景）。"""
    drill.replicate_slot(SLOT)
    for key in SLOT_KEYS:
        if key != LAST_KEY:
            drill.delete_source_key(key)
    assert drill.node_a.count_slot(SLOT) == 1
    assert drill.node_a.get_key(LAST_KEY) is not None


# ------------------------------------------------------------ 1. 正常删源
def test_normal_delete_commits_version_event_and_cutover_together(drill: Drill) -> None:
    _prepare_slot_with_one_source_key(drill)
    version_before = drill.control.get_version()
    registry_before = drill.control.get_slot(SLOT)

    result = drill.delete_source_key(LAST_KEY)

    assert result.outcome == "deleted"
    assert result.source_present is False and result.target_present is True
    # 源端删除 + 版本递增 + 成功流水 + 槽位切换 一起生效
    assert drill.node_a.get_key(LAST_KEY) is None
    assert result.cluster_version == version_before + 1
    events = _deleted_events(drill, LAST_KEY)
    assert len(events) == 1 and events[0]["version"] == result.cluster_version
    registry = drill.control.get_slot(SLOT)
    assert registry["state"] == "target_owned"
    assert registry["cutover_at"] is not None
    assert registry_before["cutover_at"] is None


def test_non_final_key_delete_does_not_cutover(drill: Drill) -> None:
    drill.replicate_slot(SLOT)
    result = drill.delete_source_key(LAST_KEY)  # 槽内还剩 3 个源键
    assert result.outcome == "deleted"
    registry = drill.control.get_slot(SLOT)
    assert registry["state"] == "migrating" and registry["cutover_at"] is None
    assert drill.node_a.count_slot(SLOT) == 3
    assert _deleted_events(drill, LAST_KEY)[0]["detail"]["cutover"] is False


# ------------------------------------------------------------ 2. 台账写入失败
def test_ledger_write_failure_preserves_everything_and_retry_succeeds(drill: Drill) -> None:
    _prepare_slot_with_one_source_key(drill)
    version_before = drill.control.get_version()
    registry_before = drill.control.get_slot(SLOT)

    drill.control.set_write_fault(True)
    with pytest.raises(LedgerUnavailable):
        drill.delete_source_key(LAST_KEY)

    # 现场完整保留：源键、槽位状态、版本、成功流水
    assert drill.node_a.get_key(LAST_KEY) is not None
    assert drill.control.get_version() == version_before
    registry = drill.control.get_slot(SLOT)
    assert registry["state"] == registry_before["state"]
    assert registry["cutover_at"] == registry_before["cutover_at"]
    assert _deleted_events(drill, LAST_KEY) == []
    # 意向也不得残留（阶段一失败 = 完整提交前状态）
    assert drill.control.get_delete_intention(LAST_KEY) is None

    # 故障解除后原样重试：一次成功，且只记一次流水、槽位一同入账
    drill.control.set_write_fault(False)
    result = drill.delete_source_key(LAST_KEY)
    assert result.outcome == "deleted"
    assert drill.node_a.get_key(LAST_KEY) is None
    assert drill.control.get_slot(SLOT)["state"] == "target_owned"
    events = _deleted_events(drill, LAST_KEY)
    assert len(events) == 1 and events[0]["version"] == result.cluster_version


def test_ledger_failure_via_http_returns_503_and_is_retryable(client: TestClient, drill: Drill) -> None:
    _prepare_slot_with_one_source_key(drill)
    r = client.post(
        "/api/drill/faults",
        json={"scope": "ledger", "mode": "block_write"},
    )
    assert r.status_code == 200

    resp = client.post("/api/migration/delete-source", json={"key": LAST_KEY})
    assert resp.status_code == 503
    body = resp.json()
    assert body["error"] == "ledger_unavailable" and body["retryable"] is True

    # 源键仍在，清点仍显示该键在源侧
    assert drill.node_a.get_key(LAST_KEY) is not None

    client.delete("/api/drill/faults")
    resp2 = client.post("/api/migration/delete-source", json={"key": LAST_KEY})
    assert resp2.status_code == 200 and resp2.json()["outcome"] == "deleted"
    assert client.get(f"/api/inventory/slots/{SLOT}").json()["slots"][0]["phase"] == "target_owned"


def test_phase3_commit_failure_leaves_pending_intention_and_resumes(drill: Drill) -> None:
    _prepare_slot_with_one_source_key(drill)
    version_before = drill.control.get_version()

    # 模拟“提交途中”失败：意向已落盘、源键已删、阶段三 COMMIT 前失败
    drill.control.arm_commit_failure()
    with pytest.raises(LedgerUnavailable):
        drill.delete_source_key(LAST_KEY)

    intention = drill.control.get_delete_intention(LAST_KEY)
    assert intention is not None and intention["state"] == "pending"
    assert intention["will_cutover"] == 1
    assert drill.node_a.get_key(LAST_KEY) is None  # 源端删除已生效
    assert drill.control.get_version() == version_before  # 台账未入账
    assert drill.control.get_slot(SLOT)["state"] != "target_owned"
    assert _deleted_events(drill, LAST_KEY) == []

    # 故障开关一次性自动解除；重试幂等续做，只补一条流水
    result = drill.delete_source_key(LAST_KEY)
    assert result.outcome == "deleted"
    assert drill.control.get_slot(SLOT)["state"] == "target_owned"
    events = _deleted_events(drill, LAST_KEY)
    assert len(events) == 1
    assert drill.control.get_delete_intention(LAST_KEY)["state"] == "committed"


# ------------------------------------------------------------ 3. 提交中断后重启
def _run_crash_driver(data_dir: Path, crash_point: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["DRILL_DATA_DIR"] = str(data_dir)
    env["DRILL_CRASH_POINT"] = crash_point
    env["PYTHONPATH"] = str(PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [sys.executable, "-I", str(CRASH_DRIVER), str(SLOT), LAST_KEY],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_restart_after_crash_between_intention_and_source_delete(tmp_path: Path) -> None:
    data_dir = tmp_path / "crash-a"
    proc = _run_crash_driver(data_dir, "after_intention")
    assert proc.returncode == 87, proc.stderr  # 进程在阶段一后立即退出

    # 重启：pending 意向 + 源键仍在 -> 回滚到完整提交前状态
    drill = Drill(data_dir)
    try:
        assert drill.node_a.get_key(LAST_KEY) is not None
        assert drill.control.get_delete_intention(LAST_KEY) is None
        assert _deleted_events(drill, LAST_KEY) == []
        assert drill.node_a.count_slot(SLOT) == 4  # 整槽复制过、一个源键都没删

        # 值班员重新发起删源：完整走一遍，成功且只记一次
        result = drill.delete_source_key(LAST_KEY)
        assert result.outcome == "deleted"
        assert drill.node_a.get_key(LAST_KEY) is None
        assert len(_deleted_events(drill, LAST_KEY)) == 1
    finally:
        drill.close()


def test_restart_after_crash_between_source_delete_and_ledger_commit(tmp_path: Path) -> None:
    data_dir = tmp_path / "crash-b"
    proc = _run_crash_driver(data_dir, "after_source_delete")
    assert proc.returncode == 87, proc.stderr  # 进程在阶段二后、阶段三前退出

    # 重启：pending 意向 + 源键已删 -> 自动幂等续做台账入账
    drill = Drill(data_dir)
    try:
        assert drill.node_a.get_key(LAST_KEY) is None
        intention = drill.control.get_delete_intention(LAST_KEY)
        assert intention is not None and intention["state"] == "committed"
        registry = drill.control.get_slot(SLOT)
        # 崩溃驱动中 LAST_KEY 是整槽第一个删的键 -> 不是最后一键，不应切槽
        assert registry["state"] == "migrating" and registry["cutover_at"] is None
        events = _deleted_events(drill, LAST_KEY)
        assert len(events) == 1
        version_after_recovery = drill.control.get_version()
    finally:
        drill.close()

    # 再次重启：没有 pending 意向，状态保持（不重复入账）
    drill2 = Drill(data_dir)
    try:
        assert drill2.control.get_version() == version_after_recovery
        assert len(_deleted_events(drill2, LAST_KEY)) == 1

        # 重复提交这次删源：幂等回放，不新增版本/流水
        replay = drill2.delete_source_key(LAST_KEY)
        assert replay.outcome == "already_deleted"
        assert replay.cluster_version == version_after_recovery
        assert len(_deleted_events(drill2, LAST_KEY)) == 1
    finally:
        drill2.close()


def test_restart_recovers_cutover_for_last_key_crash(tmp_path: Path) -> None:
    """最后一个源键在阶段三前崩溃：重启续做时槽位切换要一同入账。"""
    data_dir = tmp_path / "crash-c"
    # 先造出现场：整槽复制、删到只剩 LAST_KEY 一个源键
    prep = Drill(data_dir)
    prep.reset()
    _prepare_slot_with_one_source_key(prep)
    prep.close()

    # 用子进程在“源端已删、台账未入账”处立即退出，模拟提交途中掉电
    env = dict(os.environ)
    env["DRILL_DATA_DIR"] = str(data_dir)
    env["DRILL_CRASH_POINT"] = "after_source_delete"
    # -I 隔离模式忽略 PYTHONPATH，改用 sys.path 注入保证能导入仓库内的 app 包
    inline = (
        f"import sys; sys.path.insert(0, {str(PROJECT_ROOT)!r});"
        "from app.services import Drill;"
        f"d=Drill({str(data_dir)!r});"
        "d.debug_crash_point='after_source_delete';"
        f"d.delete_source_key({LAST_KEY!r})"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", inline],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 87, proc.stderr

    drill = Drill(data_dir)  # 构造即恢复
    try:
        assert drill.node_a.count_slot(SLOT) == 0
        registry = drill.control.get_slot(SLOT)
        assert registry["state"] == "target_owned" and registry["cutover_at"] is not None
        events = _deleted_events(drill, LAST_KEY)
        assert len(events) == 1 and events[0]["detail"]["cutover"] is True
        assert drill.control.get_delete_intention(LAST_KEY)["state"] == "committed"
    finally:
        drill.close()


# ------------------------------------------------------------ 4. 幂等与守卫保留
def test_duplicate_delete_is_idempotent_with_single_success_event(drill: Drill) -> None:
    drill.replicate_key(LAST_KEY)
    first = drill.delete_source_key(LAST_KEY)
    assert first.outcome == "deleted"
    version = first.cluster_version

    second = drill.delete_source_key(LAST_KEY)
    assert second.outcome == "already_deleted"
    assert second.cluster_version == version  # 版本未再递增
    assert len(_deleted_events(drill, LAST_KEY)) == 1  # 成功流水只有一条


def test_guards_still_enforced_under_new_flow(client: TestClient, drill: Drill) -> None:
    # 目标键检查保留：未复制删源 -> 409，源键不动，无意向残留
    r = client.post("/api/migration/delete-source", json={"key": LAST_KEY})
    assert r.status_code == 409 and r.json()["error"] == "target_key_missing"
    assert drill.node_a.get_key(LAST_KEY) is not None
    assert drill.control.get_delete_intention(LAST_KEY) is None

    # 可选值校验保留：目标值分叉 + require_value_match -> 409
    drill.replicate_key(LAST_KEY)
    drill.node_b.put_key(SLOT, LAST_KEY, '{"diverged": true}', origin_node="node-a")
    r = client.post(
        "/api/migration/delete-source",
        json={"key": LAST_KEY, "require_value_match": True},
    )
    assert r.status_code == 409 and r.json()["error"] == "target_value_mismatch"
    assert drill.node_a.get_key(LAST_KEY) is not None

    # 源键本来就不存在（且从未删过）仍是 404，而不是幂等回放
    with pytest.raises(DrillError) as exc:
        drill.delete_source_key("never:existed:key")
    assert exc.value.status_code == 404 and exc.value.code == "source_key_missing"


def test_bulk_slot_delete_is_per_key_atomic_and_resumable(client: TestClient, drill: Drill) -> None:
    # 整槽逐键规则保留：只复制 1 键 -> 1 成功 / 3 blocked，blocked 键源键与意向均干净
    client.post("/api/migration/replicate", json={"key": LAST_KEY})
    bulk = client.post(f"/api/slots/{SLOT}/delete-source").json()
    assert len(bulk["succeeded"]) == 1 and len(bulk["blocked"]) == 3
    for blocked in bulk["blocked"]:
        assert drill.node_a.get_key(blocked["key"]) is not None
        assert drill.control.get_delete_intention(blocked["key"]) is None

    # 台账持续故障期间发起整槽删源：503 且一个键都不动；解除后整槽成功
    client.post(f"/api/slots/{SLOT}/replicate")
    client.post("/api/drill/faults", json={"scope": "ledger", "mode": "block_write"})
    fault_resp = client.post(f"/api/slots/{SLOT}/delete-source")
    assert fault_resp.status_code == 503
    assert fault_resp.json()["error"] == "ledger_unavailable"
    client.delete("/api/drill/faults")
    remaining = [k for k in SLOT_KEYS if k != LAST_KEY]
    assert all(drill.node_a.get_key(k) is not None for k in remaining)

    bulk2 = client.post(f"/api/slots/{SLOT}/delete-source").json()
    assert len(bulk2["succeeded"]) == 3 and bulk2["blocked"] == []
    entry = client.get(f"/api/inventory/slots/{SLOT}").json()["slots"][0]
    assert entry["phase"] == "target_owned" and entry["counts"]["source_total"] == 0
