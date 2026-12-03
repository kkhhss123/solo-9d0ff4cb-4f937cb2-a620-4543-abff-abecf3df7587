#!/usr/bin/env python3
"""崩溃演练驱动（仅供 tests/test_delete_atomicity.py 以子进程方式调用）。

用法::

    DRILL_DATA_DIR=<数据目录> DRILL_CRASH_POINT=<崩溃点> \\
        python3 scripts/crash_driver.py <槽号> <键名>

流程：复位 -> 整槽复制 -> 对指定键发起删源；``DRILL_CRASH_POINT`` 让删源在
协调事务的指定阶段 ``os._exit`` 模拟进程立即退出（不跑任何 finally/缓冲刷盘）。

崩溃点：
- ``after_intention``    阶段一意向落盘后、源端删除前退出；
- ``after_source_delete`` 阶段二源端删除后、阶段三台账入账前退出。

退出码 87 表示崩溃钩子按预期触发；其余非 0 表示驱动本身出错。
"""
from __future__ import annotations

import os
import sys

# 以 -I 之外的方式运行时也确保从仓库根导入；路径由测试参数控制，数据不可信目录。
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.services import Drill


def main() -> int:
    if len(sys.argv) != 3:
        print("usage: crash_driver.py <slot> <key>", file=sys.stderr)
        return 2
    slot = int(sys.argv[1])
    key = sys.argv[2]

    data_dir = os.environ.get("DRILL_DATA_DIR")
    if not data_dir:
        print("DRILL_DATA_DIR is required", file=sys.stderr)
        return 2
    crash_point = os.environ.get("DRILL_CRASH_POINT")
    if crash_point not in {"after_intention", "after_source_delete"}:
        print(f"bad DRILL_CRASH_POINT: {crash_point!r}", file=sys.stderr)
        return 2

    drill = Drill(data_dir)
    drill.reset()
    drill.replicate_slot(slot)
    drill.debug_crash_point = crash_point
    drill.delete_source_key(key)  # 预期在钩子内 os._exit(87)，不会返回
    print("ERROR: crash hook did not fire", file=sys.stderr)
    return 3


if __name__ == "__main__":
    sys.exit(main())
