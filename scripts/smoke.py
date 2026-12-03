#!/usr/bin/env python3
"""端到端冒烟演练：对已启动的服务跑一遍完整迁槽流程并断言关键语义。

只使用 Python 标准库，既可在宿主机运行，也可在容器内运行：

    python3 scripts/smoke.py                      # 默认 http://127.0.0.1:8000
    BASE_URL=http://localhost:8000 python3 scripts/smoke.py

覆盖：
  1. /health 与 /docs 可访问；
  2. 复位 + 种子数据；
  3. 复制后未删源 -> 清点出 now=both 且源库存仍有键；
  4. 目标端无键时删源 -> 409 target_key_missing 且源键仍在；
  5. 复制后删源 -> target_only；
  6. 整槽复制/整槽删源的守卫拦截；
  7. 单槽待查 + 其余槽正常；
  8. 审计事件有记录；
  9. 删源原子性：台账写失败 503 且现场保留、解除后重试成功、重复提交幂等；
  10. 提交中断（一次性提交失败）后重试幂等续做、成功流水唯一。
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")

_passed = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name}  {detail}")
        raise AssertionError(f"check failed: {name} {detail}")


def request(method: str, path: str, body: dict | None = None, expect_json: bool = True):
    url = BASE_URL + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        status = exc.code
    parsed = json.loads(raw) if expect_json and raw else None
    return status, parsed, raw


def find_slot(inv: dict, slot: int) -> dict:
    for item in inv["slots"]:
        if item["slot"] == slot:
            return item
    raise AssertionError(f"slot {slot} not in inventory")


def keys_of(slot_entry: dict, list_name: str) -> list[str]:
    return [k["key"] for k in (slot_entry.get(list_name) or [])]


def main() -> int:
    print(f"== 冒烟演练目标: {BASE_URL} ==")

    status, health, _ = request("GET", "/health")
    check("GET /health -> 200", status == 200 and health["status"] == "ok", f"status={status}")

    status, _docs, raw_docs = request("GET", "/docs", expect_json=False)
    check("GET /docs -> 200 且为 Swagger 页面", status == 200 and "swagger" in raw_docs.lower(), f"status={status}")

    status, _oa, _ = request("GET", "/openapi.json")
    check("GET /openapi.json -> 200", status == 200)

    print("-- 复位演练数据 --")
    status, reset, _ = request("POST", "/api/drill/reset", {})
    check("POST /api/drill/reset -> 200", status == 200 and reset["reset"] is True, str(reset))

    status, overview, _ = request("GET", "/api/overview")
    check("总览：源节点有种子键、目标节点为空",
          overview["nodes"]["node-a"]["key_count"] > 0 and overview["nodes"]["node-b"]["key_count"] == 0,
          str(overview["nodes"]))

    target_slot = 4877  # order:{batch-001}:* 四个键的槽（CRC16 计算值）
    print(f"-- 初始清点槽 {target_slot} --")
    status, inv, _ = request("GET", f"/api/inventory/slots/{target_slot}")
    check("单槽清点 -> 200 且同一快照字段齐全",
          status == 200 and inv["snapshot_id"] and inv["cluster_version"] >= 0, str(inv)[:200])
    slot_entry = find_slot(inv, target_slot)
    check("初始 4 个订单键都在 source_only",
          slot_entry["status"] == "ok"
          and set(keys_of(slot_entry, "source_only")) == {
              "order:{batch-001}:meta", "order:{batch-001}:items",
              "order:{batch-001}:payment", "order:{batch-001}:shipping"}
          and keys_of(slot_entry, "both") == [] and keys_of(slot_entry, "target_only") == [],
          str(slot_entry.get("counts")))

    key_meta = "order:{batch-001}:meta"
    key_items = "order:{batch-001}:items"

    print("-- 步骤一：复制 meta 键（不删源）--")
    status, rep, _ = request("POST", "/api/migration/replicate", {"key": key_meta})
    check("复制 -> 200 replicated", status == 200 and rep["outcome"] in {"replicated", "already_replicated"}, str(rep))

    status, src_keys, _ = request("GET", f"/api/keys?node=node-a&key={urllib.parse.quote(key_meta)}")
    check("复制后源节点库存仍有该键（未删源）",
          status == 200 and src_keys["count"] == 1, str(src_keys)[:200])

    status, inv, _ = request("GET", f"/api/inventory/slots/{target_slot}")
    entry = find_slot(inv, target_slot)
    check("复制后未删源：meta 出现在 both",
          key_meta in keys_of(entry, "both")
          and key_meta not in keys_of(entry, "source_only"),
          f"so={keys_of(entry,'source_only')} both={keys_of(entry,'both')}")

    print("-- 守卫：对未复制的 items 键删源，应被 409 拒绝 --")
    status, blocked, _ = request("POST", "/api/migration/delete-source", {"key": key_items})
    check("目标无键删源 -> 409 target_key_missing",
          status == 409 and blocked.get("error") == "target_key_missing", f"status={status} body={blocked}")
    status, src_keys, _ = request("GET", f"/api/keys?node=node-a&key={urllib.parse.quote(key_items)}")
    check("被拒绝后源键仍然存在", status == 200 and src_keys["count"] == 1)

    print("-- 步骤二：删除已复制的 meta 源键 --")
    status, dele, _ = request("POST", "/api/migration/delete-source", {"key": key_meta})
    check("删源 -> 200 deleted 且 source_present=False",
          status == 200 and dele["outcome"] == "deleted" and dele["source_present"] is False
          and dele["target_present"] is True, str(dele))
    status, src_keys, _ = request("GET", f"/api/keys?node=node-a&key={urllib.parse.quote(key_meta)}")
    check("源节点已无 meta 键", status == 200 and src_keys["count"] == 0)
    status, inv, _ = request("GET", f"/api/inventory/slots/{target_slot}")
    entry = find_slot(inv, target_slot)
    check("删源后 meta 进入 target_only", key_meta in keys_of(entry, "target_only"),
          f"to={keys_of(entry,'target_only')}")

    print("-- 整槽：复制剩余全部键，再删源全部 --")
    status, bulk_rep, _ = request("POST", f"/api/slots/{target_slot}/replicate")
    check("整槽复制 -> 源端剩余 3 键全部复制成功（meta 已先行迁走）",
          status == 200 and bulk_rep["attempted"] == 3
          and len(bulk_rep["succeeded"]) == 3, str(bulk_rep)[:300])
    status, inv, _ = request("GET", f"/api/inventory/slots/{target_slot}")
    entry = find_slot(inv, target_slot)
    check("整槽复制后、删源前：剩余 3 键在 both（meta 已在 target_only）",
          len(keys_of(entry, "both")) == 3 and len(keys_of(entry, "target_only")) == 1
          and len(keys_of(entry, "source_only")) == 0, str(entry.get("counts")))
    status, bulk_del, _ = request("POST", f"/api/slots/{target_slot}/delete-source")
    check("整槽删源 -> 3 删除、0 拦截", status == 200 and len(bulk_del["succeeded"]) == 3
          and bulk_del["blocked"] == [], str(bulk_del)[:300])
    status, inv, _ = request("GET", f"/api/inventory/slots/{target_slot}")
    entry = find_slot(inv, target_slot)
    check("整槽迁完：4 键全部 target_only，阶段 target_owned",
          len(keys_of(entry, "target_only")) == 4 and entry["phase"] == "target_owned"
          and entry["counts"]["source_total"] == 0, str(entry.get("counts")))

    print("-- 审计流水（复位前，应包含全部迁移动作）--")
    status, events, _ = request("GET", "/api/audit/events?limit=100")
    actions = {e["action"] for e in events["events"]}
    check("审计包含 replicate / delete_source 事件",
          {"replicate", "delete_source"} <= actions, str(actions))

    print("-- 待查演练：阻断另一个种子槽，其余槽照常 --")
    # 先复位出一个干净的多槽现场，选另一个种子槽做待查
    request("POST", "/api/drill/reset", {})
    status, inv_all, _ = request("GET", "/api/inventory")
    other_slots = [s["slot"] for s in inv_all["slots"]
                   if s["status"] == "ok" and s["slot"] != target_slot and s["counts"]["source_total"] > 0]
    check("种子数据覆盖多个槽", len(other_slots) >= 2, f"slots={[s['slot'] for s in inv_all['slots']]}")
    pending_slot = other_slots[0]
    status, fault, _ = request("POST", "/api/drill/faults",
                               {"scope": "slot", "slot": pending_slot, "node": "node-b", "mode": "block_read"})
    check("注入故障 -> 200", status == 200, str(fault)[:200])
    status, inv_all, _ = request("GET", "/api/inventory")
    pend = find_slot(inv_all, pending_slot)
    check(f"槽 {pending_slot} 标记 pending_check 且名单为 null",
          pend["status"] == "pending_check" and pend["source_only"] is None
          and pend["target_only"] is None and pend["both"] is None and bool(pend["reason"]), str(pend)[:200])
    ok_others = [s for s in inv_all["slots"] if s["status"] == "ok"]
    check("其余槽仍正常返回三份名单", len(ok_others) >= 2 and all(s["source_only"] is not None for s in ok_others),
          f"ok_slots={[s['slot'] for s in ok_others]}")
    status, inv_one, _ = request("GET", f"/api/inventory/slots/{pending_slot}")
    check("单槽清点同样返回待查", find_slot(inv_one, pending_slot)["status"] == "pending_check")
    status, _clr, _ = request("DELETE", "/api/drill/faults")
    status, inv_all, _ = request("GET", "/api/inventory")
    check("解除故障后该槽恢复 ok", find_slot(inv_all, pending_slot)["status"] == "ok")

    print("-- 故障审计流水（复位后台账只应有故障事件）--")
    status, events, _ = request("GET", "/api/audit/events?limit=50")
    actions = {e["action"] for e in events["events"]}
    check("审计包含 drill_fault 注入/解除事件", "drill_fault" in actions, str(actions))

    print("-- 删源原子性：台账写入失败保留现场，解除后重试成功 --")
    request("POST", "/api/drill/reset", {})
    # 复制整槽并逐键删源，使槽 4877 只剩 meta 一个源键（最后一键要带槽位切换）
    request("POST", f"/api/slots/{target_slot}/replicate")
    for k in ("order:{batch-001}:items", "order:{batch-001}:payment", "order:{batch-001}:shipping"):
        request("POST", "/api/migration/delete-source", {"key": k})
    status, inv, _ = request("GET", f"/api/inventory/slots/{target_slot}")
    entry = find_slot(inv, target_slot)
    check("删源原子性前置：槽内只剩 1 个源键", entry["counts"]["source_total"] == 1, str(entry["counts"]))
    status, health0, _ = request("GET", "/health")
    version_before = health0["cluster_version"]

    # 注入台账持续写故障
    status, fault, _ = request("POST", "/api/drill/faults",
                               {"scope": "ledger", "mode": "block_write"})
    check("注入台账写故障 -> 200", status == 200 and
          any(f.get("scope") == "ledger" for f in fault["active_faults"]), str(fault)[:200])
    status, err, _ = request("POST", "/api/migration/delete-source", {"key": key_meta})
    check("台账写失败删源 -> 503 ledger_unavailable 且标记可重试",
          status == 503 and err.get("error") == "ledger_unavailable" and err.get("retryable") is True,
          f"status={status} body={err}")
    status, src_keys, _ = request("GET", f"/api/keys?node=node-a&key={urllib.parse.quote(key_meta)}")
    check("台账失败后源键保留", src_keys["count"] == 1, str(src_keys)[:200])
    status, health1, _ = request("GET", "/health")
    check("台账失败后版本不变", health1["cluster_version"] == version_before,
          f"{health1['cluster_version']} != {version_before}")
    status, events_fail, _ = request("GET", f"/api/audit/events?key={urllib.parse.quote(key_meta)}")
    check("台账失败后无成功流水",
          all(not (e["action"] == "delete_source" and e["result"] == "deleted")
              for e in events_fail["events"]), str(events_fail)[:200])

    # 解除故障后重试：删源成功，最后一键连同槽位切换一起入账
    request("DELETE", "/api/drill/faults")
    status, dele, _ = request("POST", "/api/migration/delete-source", {"key": key_meta})
    check("故障解除后重试删源 -> 200 deleted",
          status == 200 and dele["outcome"] == "deleted" and dele["cluster_version"] == version_before + 1,
          str(dele))
    status, inv, _ = request("GET", f"/api/inventory/slots/{target_slot}")
    entry = find_slot(inv, target_slot)
    check("重试后槽位切换 target_owned 且源端清空",
          entry["phase"] == "target_owned" and entry["counts"]["source_total"] == 0, str(entry["counts"]))
    status, events_ok, _ = request("GET", f"/api/audit/events?key={urllib.parse.quote(key_meta)}")
    deleted_events = [e for e in events_ok["events"]
                      if e["action"] == "delete_source" and e["result"] == "deleted"]
    check("同一次删源只记一次成功流水", len(deleted_events) == 1, str(deleted_events))

    # 重复提交：幂等回放，不新增版本/流水
    status, replay, _ = request("POST", "/api/migration/delete-source", {"key": key_meta})
    check("重复提交 -> 200 already_deleted 幂等回放",
          status == 200 and replay["outcome"] == "already_deleted"
          and replay["cluster_version"] == version_before + 1, str(replay))
    status, events_replay, _ = request("GET", f"/api/audit/events?key={urllib.parse.quote(key_meta)}")
    check("幂等回放后成功流水仍只有一条",
          len([e for e in events_replay["events"]
               if e["action"] == "delete_source" and e["result"] == "deleted"]) == 1)

    print("-- 提交中断（一次性提交失败）：重试幂等续做 --")
    request("POST", "/api/drill/reset", {})
    request("POST", "/api/migration/replicate", {"key": key_meta})
    status, armed, _ = request("POST", "/api/drill/faults",
                               {"scope": "ledger", "mode": "fail_commit"})
    check("装填一次性提交失败 -> 200", status == 200, str(armed)[:200])
    status, err2, _ = request("POST", "/api/migration/delete-source", {"key": key_meta})
    check("提交途中失败 -> 503", status == 503 and err2.get("error") == "ledger_unavailable", str(err2))
    status, src_after, _ = request("GET", f"/api/keys?node=node-a&key={urllib.parse.quote(key_meta)}")
    check("提交中断后源端已无该键（删除已落盘）", src_after["count"] == 0, str(src_after)[:200])
    # 一次性故障自动解除：重试续做，只补一条流水
    status, resume, _ = request("POST", "/api/migration/delete-source", {"key": key_meta})
    check("中断后重试 -> 200 deleted 幂等续做", status == 200 and resume["outcome"] == "deleted", str(resume))
    status, events_resume, _ = request("GET", f"/api/audit/events?key={urllib.parse.quote(key_meta)}")
    check("续做后成功流水恰好一条",
          len([e for e in events_resume["events"]
               if e["action"] == "delete_source" and e["result"] == "deleted"]) == 1)

    print(f"\n== 全部 {_passed} 项检查通过：{BASE_URL} ==")
    return 0


if __name__ == "__main__":
    sys.exit(main())
