"""站点台账迁移核对脚本（不依赖 pytest，直接运行）。

覆盖三个场景：
1. 完整迁移：旧库（整块 JSON）→ 按站点持久化，原始 id/站点编号/停用记录保留，
   STAT-0001、STAT-0010 精确解析，未知编号与近似编号不被替换。
2. 中断与恢复：迁移到第 2 条站点时中断，中断窗口内设备台账录入同一编号
   （STAT-0010）的两笔部署请求并受理一条站点动作；重启后续迁至完成，
   重试不产生重复站点；切回旧版本（只读整块镜像）可核对这笔登记处置。
3. 回滚后再升级：旧版本在镜像里新增/停用站点，再升级时合并视图立即可见，
   续迁后新旧台账重新一致。

运行：cd backend && .venv/bin/python -I tests/station_migration_check.py
退出码 0 表示全部通过。
"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

import app.store as store_mod  # noqa: E402
from app.seed import SEED_ROWS  # noqa: E402
from app.services import service_for  # noqa: E402
from app.store import MigrationInterrupted, Store  # noqa: E402

STATION_FIELDS = ["站点编号", "站点名称", "所属海域", "经纬坐标", "站点类型", "建站日期", "登记人", "备注说明"]
EQUIPMENT_FIELDS = ["设备编号", "设备类型", "部署站点", "部署深度", "回收日期", "负责人", "设备状态", "备注说明"]
STATION_RULES = {"确认建站": "已建站", "启用站点": "运行中", "停用站点": "已停用"}
STATION_STATUS_ORDER = ["待建站", "已建站", "运行中", "已停用"]
STATION_NEGATIVE = {"停用站点"}

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(cond), detail))
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {name}" + ("" if cond else f"  -- {detail}"))


# ----------------------------------------------------------------------
# 旧版本模拟：只有 modules 整块表，读写与旧版 Store 完全一致
# ----------------------------------------------------------------------

def make_legacy_db(path: Path, stations: list[dict], equipment: list[dict]) -> None:
    """造一个旧版格式的库：只有 modules 表，没有 station_entries / store_migration。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    modules = dict(SEED_ROWS)
    modules["station_register"] = stations
    modules["equipment_deploy"] = equipment
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
        db.executemany(
            "INSERT OR IGNORE INTO modules VALUES (?,?)",
            [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in modules.items()],
        )


def legacy_read(path: Path, module: str) -> list[dict]:
    """旧版本的读取路径：只认 modules 整块 JSON。"""
    with sqlite3.connect(path) as db:
        row = db.execute("SELECT records FROM modules WHERE name=?", (module,)).fetchone()
    return json.loads(row[0]) if row else []


def legacy_write(path: Path, module: str, rows: list[dict]) -> None:
    with sqlite3.connect(path) as db:
        db.execute(
            "UPDATE modules SET records=? WHERE name=?",
            (json.dumps(rows, ensure_ascii=False), module),
        )


def legacy_run_station_action(path: Path, entry_id: int, action: str) -> None:
    """旧版本受理站点动作（与 BaseModuleService 同一套状态规则，只写镜像）。"""
    rows = legacy_read(path, "station_register")
    entry = next(row for row in rows if row["id"] == entry_id)
    target = STATION_RULES[action]
    entry["status"] = target
    entry["pending"] = target not in ("已确认", STATION_STATUS_ORDER[-1])
    entry["abnormal"] = action in STATION_NEGATIVE
    legacy_write(path, "station_register", rows)


def legacy_create_station(path: Path, values: dict) -> dict:
    """旧版本登记站点（只写镜像）。"""
    rows = legacy_read(path, "station_register")
    entry = {"id": max(int(row["id"]) for row in rows) + 1}
    entry.update({field: values.get(field) for field in STATION_FIELDS})
    entry["status"] = STATION_STATUS_ORDER[0]
    entry["pending"] = True
    entry["abnormal"] = False
    rows.append(entry)
    legacy_write(path, "station_register", rows)
    return entry


def legacy_resolve(path: Path, code: str) -> dict | None:
    """旧版本的编号定位：在镜像里精确匹配站点编号。"""
    for row in legacy_read(path, "station_register"):
        if str(row.get("站点编号") or "") == code:
            return row
    return None


# ----------------------------------------------------------------------
# 测试数据
# ----------------------------------------------------------------------

def station(i: int, status: str = "待建站", pending: bool = True, abnormal: bool = False) -> dict:
    return {
        "id": i,
        "status": status,
        "pending": pending,
        "abnormal": abnormal,
        "站点编号": f"STAT-{i:04d}",
        "站点名称": f"监测站{i:02d}",
        "所属海域": "渤海湾" if i % 2 else "黄海北部",
        "经纬坐标": f"12{i}.5E,38.{i}N",
        "站点类型": "浮标站" if i % 3 else "岸基站",
        "建站日期": f"2026-09-{i:02d}",
        "登记人": "台账员",
        "备注说明": f"旧库台账{i}",
    }


def equipment(i: int, code: str, station_code: str, note: str) -> dict:
    return {
        "id": i,
        "status": "已部署",
        "pending": True,
        "abnormal": False,
        "设备编号": code,
        "设备类型": "温盐深仪",
        "部署站点": station_code,
        "部署深度": "30m",
        "回收日期": "2026-10-01",
        "负责人": "设备员",
        "设备状态": "完好",
        "备注说明": note,
    }


def build_legacy_db(path: Path) -> tuple[list[dict], list[dict]]:
    """旧库：10 个站点 + 3 笔存量设备引用（精确/近似/未知各一）。"""
    stations = [station(i) for i in range(1, 11)]
    equipment_rows = [
        equipment(1, "EQUI-0001", "STAT-0001", "存量引用：精确编号"),
        equipment(2, "EQUI-0002", "STAT-0010 ", "存量引用：近似编号（尾随空格）"),
        equipment(3, "EQUI-0003", "STAT-9999", "存量引用：未知编号"),
    ]
    make_legacy_db(path, stations, equipment_rows)
    # 升级前旧版本已受理的动作：确认建站 STAT-0002、停用 STAT-0007
    legacy_run_station_action(path, 2, "确认建站")
    legacy_run_station_action(path, 7, "停用站点")
    return stations, equipment_rows


def open_new_store(path: Path) -> Store:
    instance = Store(path)
    store_mod.set_store(instance)
    return instance


def table_dump(path: Path) -> list[tuple[int, str, str]]:
    with sqlite3.connect(path) as db:
        return sorted(db.execute("SELECT id, code, status FROM station_entries ORDER BY id"))


def audit_by_code(store: Store, code: str) -> dict:
    return store.audit_station_reference(code)


# ----------------------------------------------------------------------
# 场景 1：完整迁移
# ----------------------------------------------------------------------

def scenario_full_migration(root: Path) -> None:
    print("\n== 场景 1：完整迁移（STAT-0001 / STAT-0010 / 未知编号）==")
    db_path = root / "full" / "workbench.sqlite3"
    stations, _ = build_legacy_db(db_path)

    store = open_new_store(db_path)
    status = store.station_migration_status()
    check("旧库打开后迁移状态为 pending", status["status"] == "pending", str(status))
    check("旧库打开后镜像 10 条、台账表 0 条",
          status["legacy_total"] == 10 and status["migrated_total"] == 0, str(status))
    check("迁移前合并视图已能列出全部 10 站", len(store.rows("station_register")) == 10)

    result = store.migrate_station_register()
    check("迁移完成，状态 done", result["status"] == "done", str(result))
    check("迁移后镜像 10 条、台账表 10 条、待迁 0 条",
          (result["legacy_total"], result["migrated_total"], result["pending_total"]) == (10, 10, 0),
          str(result))

    rows = table_dump(db_path)
    check("台账表 id 为原始站点 ID 1..10", [r[0] for r in rows] == list(range(1, 11)), str(rows))
    check("台账表站点编号 STAT-0001..STAT-0010 无一重复",
          [r[1] for r in rows] == [f"STAT-{i:04d}" for i in range(1, 11)], str(rows))

    by_code = {row["站点编号"]: row for row in store.rows("station_register")}
    check("STAT-0007 停用记录保留（已停用 + 异常标记）",
          by_code["STAT-0007"]["status"] == "已停用" and by_code["STAT-0007"]["abnormal"] is True,
          json.dumps(by_code["STAT-0007"], ensure_ascii=False))
    check("STAT-0002 升级前已受理的确认建站保留",
          by_code["STAT-0002"]["status"] == "已建站", json.dumps(by_code["STAT-0002"], ensure_ascii=False))
    src7 = next(s for s in stations if s["id"] == 7)
    keep = {k: by_code["STAT-0007"].get(k) for k in STATION_FIELDS}
    check("STAT-0007 全部业务字段与旧库一致", keep == {k: src7[k] for k in STATION_FIELDS},
          json.dumps(keep, ensure_ascii=False))

    svc = service_for("station_register")
    check("STAT-0001 解析到 id=1", (svc.resolve_by_code("STAT-0001") or {}).get("id") == 1)
    check("STAT-0010 解析到 id=10", (svc.resolve_by_code("STAT-0010") or {}).get("id") == 10)
    check("未知编号 STAT-9999 解析为 None", svc.resolve_by_code("STAT-9999") is None)
    check("近似编号「STAT-0010 」（尾随空格）解析为 None", svc.resolve_by_code("STAT-0010 ") is None)

    audit1 = audit_by_code(store, "STAT-0001")
    audit10 = audit_by_code(store, "STAT-0010")
    check("STAT-0001 新旧台账同指 id=1 且一致",
          audit1["consistent"] and audit1["legacy"]["id"] == 1 and audit1["migrated"]["id"] == 1,
          json.dumps(audit1, ensure_ascii=False))
    check("STAT-0010 新旧台账同指 id=10 且一致",
          audit10["consistent"] and audit10["legacy"]["id"] == 10 and audit10["migrated"]["id"] == 10,
          json.dumps(audit10, ensure_ascii=False))
    audit_unknown = audit_by_code(store, "STAT-9999")
    check("未知编号新旧台账均无指向且一致",
          audit_unknown["consistent"] and audit_unknown["legacy"] is None and audit_unknown["migrated"] is None,
          json.dumps(audit_unknown, ensure_ascii=False))

    deploy = service_for("equipment_deploy")
    audit_eq1 = deploy.deployment_station_audit(1)
    check("EQUI-0001（STAT-0001）有效指向 id=1",
          (audit_eq1["station"]["effective"] or {}).get("id") == 1, json.dumps(audit_eq1, ensure_ascii=False))
    audit_eq2 = deploy.deployment_station_audit(2)
    check("EQUI-0002 近似编号不被替换：无指向且原文保留",
          audit_eq2["station"]["effective"] is None and audit_eq2["entry"]["部署站点"] == "STAT-0010 ",
          json.dumps(audit_eq2, ensure_ascii=False))
    audit_eq3 = deploy.deployment_station_audit(3)
    check("EQUI-0003 未知编号不被替换：无指向且原文保留",
          audit_eq3["station"]["effective"] is None and audit_eq3["entry"]["部署站点"] == "STAT-9999",
          json.dumps(audit_eq3, ensure_ascii=False))

    again = store.migrate_station_register()
    rows_after = table_dump(db_path)
    check("重试迁移不产生重复站点（仍 10 行）",
          len(rows_after) == 10 and again["migrated_total"] == 10, str(rows_after))

    reopened = open_new_store(db_path)  # 模拟重启
    check("重启后迁移状态仍 done、10 站可查",
          reopened.station_migration_status()["status"] == "done"
          and len(reopened.rows("station_register")) == 10)


# ----------------------------------------------------------------------
# 场景 2：中断与恢复 + 回滚核对
# ----------------------------------------------------------------------

def scenario_interrupted(root: Path) -> Path:
    print("\n== 场景 2：第 2 条站点处中断 → 窗口内受理 → 恢复 → 回滚核对 ==")
    db_path = root / "interrupted" / "workbench.sqlite3"
    stations, _ = build_legacy_db(db_path)

    store = open_new_store(db_path)
    try:
        store.migrate_station_register(fail_after=2)
        check("迁移在第 2 条站点处中断", False, "未抛出 MigrationInterrupted")
    except MigrationInterrupted as exc:
        check("迁移在第 2 条站点处中断", exc.processed == 2, str(exc))
    status = store.station_migration_status()
    check("中断后游标停在 2、状态 in_progress",
          status["cursor"] == 2 and status["status"] == "in_progress", str(status))
    check("中断后台账表只有前 2 站",
          [r[0] for r in table_dump(db_path)] == [1, 2], str(table_dump(db_path)))

    # 中断窗口内：设备台账录入同一编号 STAT-0010 下的两笔部署请求
    deploy = service_for("equipment_deploy")
    entry4, missing4 = deploy.create_entry({
        "设备编号": "EQUI-1001", "设备类型": "温盐深仪", "部署站点": "STAT-0010",
        "部署深度": "30m", "回收日期": "", "负责人": "设备员甲", "设备状态": "完好",
        "备注说明": "中断窗口内受理第一笔"})
    entry5, missing5 = deploy.create_entry({
        "设备编号": "EQUI-1002", "设备类型": "声学剖面仪", "部署站点": "STAT-0010",
        "部署深度": "50m", "回收日期": "", "负责人": "设备员乙", "设备状态": "完好",
        "备注说明": "中断窗口内受理第二笔"})
    check("两笔部署请求均被受理", not missing4 and not missing5
          and entry4["部署站点"] == "STAT-0010" and entry5["部署站点"] == "STAT-0010",
          f"{missing4} {missing5}")

    # 未迁完的 STAT-0010 必须以完整记录可用，而不是残缺状态
    resolved = store.resolve_station("STAT-0010")
    src10 = next(s for s in stations if s["id"] == 10)
    check("未迁完的 STAT-0010 解析出完整站点（id=10，全字段）",
          resolved is not None and resolved["id"] == 10
          and all(resolved.get(f) == src10[f] for f in STATION_FIELDS),
          json.dumps(resolved or {}, ensure_ascii=False))
    audit_mid = audit_by_code(store, "STAT-0010")
    check("中断窗口内核对：旧台账指向 id=10、新台账暂未迁入、有效指向完整",
          audit_mid["legacy"]["id"] == 10 and audit_mid["migrated"] is None
          and audit_mid["effective"]["id"] == 10 and audit_mid["consistent"] is False,
          json.dumps(audit_mid, ensure_ascii=False))

    # 中断窗口内：升级后已受理的站点动作仍可用（STAT-0004 确认建站）
    svc = service_for("station_register")
    acted, message = svc.run_action(4, "确认建站")
    check("中断窗口内站点动作（STAT-0004 确认建站）可用", acted is not None and acted["status"] == "已建站", message)
    check("该动作同步写回旧镜像（旧版本可见）",
          (legacy_resolve(db_path, "STAT-0004") or {}).get("status") == "已建站")
    check("该动作同步写入台账表",
          dict((r[1], r[2]) for r in table_dump(db_path)).get("STAT-0004") == "已建站")

    # 重启后续迁
    reopened = open_new_store(db_path)
    status = reopened.station_migration_status()
    check("重启后游标仍是 2、状态 in_progress", status["cursor"] == 2 and status["status"] == "in_progress", str(status))
    result = reopened.migrate_station_register()
    check("续迁完成，状态 done", result["status"] == "done", str(result))
    rows = table_dump(db_path)
    check("续迁后台账表恰好 10 站、id 与编号无重复",
          len(rows) == 10 and [r[0] for r in rows] == list(range(1, 11))
          and [r[1] for r in rows] == [f"STAT-{i:04d}" for i in range(1, 11)], str(rows))
    check("窗口内的 STAT-0004 已建站在台账表保留",
          dict((r[1], r[2]) for r in table_dump(db_path)).get("STAT-0004") == "已建站")

    audit10 = audit_by_code(reopened, "STAT-0010")
    check("恢复后 STAT-0010 新旧台账同指 id=10 且一致",
          audit10["consistent"] and audit10["migrated"]["id"] == 10 and audit10["legacy"]["id"] == 10,
          json.dumps(audit10, ensure_ascii=False))
    for eid in (entry4["id"], entry5["id"]):
        audit_eq = deploy.deployment_station_audit(eid)
        check(f"设备记录 {eid}（STAT-0010）新旧台账均指向 id=10",
              audit_eq["station"]["consistent"] and audit_eq["station"]["effective"]["id"] == 10,
              json.dumps(audit_eq, ensure_ascii=False))

    # 升级前受理的设备引用仍可用：对窗口内受理的部署执行动作
    acted_eq, message_eq = deploy.run_action(entry4["id"], "确认部署")
    check("窗口内受理的部署请求可继续流转（确认部署）",
          acted_eq is not None and acted_eq["status"] == "已部署", message_eq)

    # 切回旧版本核对：只读整块镜像
    legacy_stations = legacy_read(db_path, "station_register")
    legacy_equipment = legacy_read(db_path, "equipment_deploy")
    check("旧版本看到全部 10 站且停用/建站记录在位",
          len(legacy_stations) == 10
          and (legacy_resolve(db_path, "STAT-0007") or {}).get("status") == "已停用"
          and (legacy_resolve(db_path, "STAT-0004") or {}).get("status") == "已建站")
    legacy_deploys = {row["设备编号"]: row for row in legacy_equipment}
    check("旧版本看到窗口内两笔部署且编号原文为 STAT-0010",
          legacy_deploys.get("EQUI-1001", {}).get("部署站点") == "STAT-0010"
          and legacy_deploys.get("EQUI-1002", {}).get("部署站点") == "STAT-0010",
          json.dumps(list(legacy_deploys), ensure_ascii=False))
    check("旧版本把 STAT-0010 定位到同一实际站点 id=10",
          (legacy_resolve(db_path, "STAT-0010") or {}).get("id") == 10)
    check("旧版本里 EQUI-1001 的确认部署可见",
          legacy_deploys.get("EQUI-1001", {}).get("status") == "已部署")

    again = reopened.migrate_station_register()
    check("恢复后重试迁移仍不产生重复站点",
          len(table_dump(db_path)) == 10 and again["migrated_total"] == 10, str(table_dump(db_path)))
    return db_path


# ----------------------------------------------------------------------
# 场景 3：回滚后旧版本写入，再升级
# ----------------------------------------------------------------------

def scenario_rollback_writes(root: Path, db_path: Path) -> None:
    print("\n== 场景 3：切回旧版本写入 → 再升级 → 新旧台账重新一致 ==")
    # 旧版本：新增 STAT-0011，并停用 STAT-0002（只写镜像）
    legacy_create_station(db_path, {
        "站点编号": "STAT-0011", "站点名称": "监测站11", "所属海域": "南海北部",
        "经纬坐标": "113.2E,21.1N", "站点类型": "岸基站", "建站日期": "2026-10-11",
        "登记人": "台账员", "备注说明": "回滚期间旧版本登记"})
    legacy_run_station_action(db_path, 2, "停用站点")

    store = open_new_store(db_path)  # 再升级：重启进新版本
    check("旧版本新增的 STAT-0011 迁移前即可见（合并视图 11 站）",
          len(store.rows("station_register")) == 11
          and (store.resolve_station("STAT-0011") or {}).get("id") == 11)
    drift = audit_by_code(store, "STAT-0002")
    check("续迁前核对可见漂移：旧台账 STAT-0002 已停用、新台账滞后",
          drift["legacy"]["status"] == "已停用" and drift["migrated"]["status"] == "已建站"
          and drift["consistent"] is False,
          json.dumps(drift, ensure_ascii=False))

    result = store.migrate_station_register()
    rows = table_dump(db_path)
    check("续迁后 11 站、无重复编号",
          result["status"] == "done" and len(rows) == 11
          and [r[1] for r in rows] == [f"STAT-{i:04d}" for i in range(1, 12)], str(rows))
    fixed = audit_by_code(store, "STAT-0002")
    check("续迁后 STAT-0002 新旧台账同指 id=2 且均为已停用",
          fixed["consistent"] and fixed["migrated"]["status"] == "已停用"
          and fixed["legacy"]["status"] == "已停用",
          json.dumps(fixed, ensure_ascii=False))
    check("STAT-0011 原始 id=11、编号保留",
          (store.resolve_station("STAT-0011") or {}).get("id") == 11
          and dict((r[1], r[0]) for r in rows).get("STAT-0011") == 11)

    # 全程设备引用原文不被批量替换
    final_equipment = legacy_read(db_path, "equipment_deploy")
    texts = {row["设备编号"]: row["部署站点"] for row in final_equipment}
    check("设备引用原文全程未被改写（含近似/未知编号）",
          texts.get("EQUI-0002") == "STAT-0010 " and texts.get("EQUI-0003") == "STAT-9999"
          and texts.get("EQUI-0001") == "STAT-0001",
          json.dumps(texts, ensure_ascii=False))
    check("未知编号 STAT-9999 始终无指向、未生成对应站点",
          store.resolve_station("STAT-9999") is None
          and all(r[1] != "STAT-9999" for r in rows))


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="station-migration-") as tmp:
        root = Path(tmp)
        scenario_full_migration(root)
        db_path = scenario_interrupted(root)
        scenario_rollback_writes(root, db_path)

    failed = [item for item in CHECKS if not item[1]]
    print(f"\n共 {len(CHECKS)} 项核对，通过 {len(CHECKS) - len(failed)} 项，失败 {len(failed)} 项")
    if failed:
        for name, _, detail in failed:
            print(f"  FAIL {name} -- {detail}")
        return 1
    print("全部核对通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
