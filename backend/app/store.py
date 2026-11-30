"""Durable module records; a write transaction holds its snapshot through validation.

站点登记模块在整块 JSON 之外，额外维护按站点持久化的台账表 station_entries：

- 旧版本只读写 modules 表里的整块 JSON。该镜像始终保持完整，切回旧版本可直接核对。
- 新版本以 station_entries 为按站点的台账；读取时与镜像合并（冲突以镜像为准，
  因为只有旧版本会只写镜像），未迁完的站点从镜像补齐完整记录，不会以残缺状态被引用。
- 写入时在同一事务里双写镜像与台账表，两个版本看到的内容一致。
- migrate_station_register 把镜像里的站点逐条迁入台账表，按站点提交并推进游标；
  中断后游标不丢，重试按 id 幂等覆盖，不会产生重复站点。
"""

from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import threading

from app.seed import SEED_ROWS

STATION_MODULE = "station_register"
STATION_CODE_FIELD = "站点编号"


class MigrationInterrupted(RuntimeError):
    """迁移在指定条数后中断（模拟崩溃）。已提交的站点与游标不会回滚。"""

    def __init__(self, processed: int):
        self.processed = processed
        super().__init__(f"站点台账迁移在处理 {processed} 条后中断")


class MigrationConflict(RuntimeError):
    """镜像与台账表出现同编号不同 id 的冲突；拒绝静默合并，需人工核对。"""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str | os.PathLike | None = None):
        self.path = Path(path or os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.active = ContextVar("workbench_transaction", default=None)
        self._migration_lock = threading.Lock()
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            # 按站点持久化的台账表：id 即原始站点 ID，code 即站点编号，payload 为完整记录。
            db.execute(
                "CREATE TABLE IF NOT EXISTS station_entries ("
                "id INTEGER PRIMARY KEY, "
                "code TEXT NOT NULL UNIQUE, "
                "status TEXT NOT NULL, "
                "payload TEXT NOT NULL, "
                "migrated_at TEXT NOT NULL)"
            )
            # 迁移游标：按站点提交，中断后续迁。
            db.execute(
                "CREATE TABLE IF NOT EXISTS store_migration ("
                "module TEXT PRIMARY KEY, "
                "cursor INTEGER NOT NULL DEFAULT 0, "
                "status TEXT NOT NULL DEFAULT 'pending', "
                "processed INTEGER NOT NULL DEFAULT 0, "
                "updated_at TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    # ------------------------------------------------------------------
    # 通用模块读写（整块 JSON，旧版本兼容路径）
    # ------------------------------------------------------------------

    @staticmethod
    def _legacy_rows(db, module):
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    # ------------------------------------------------------------------
    # 站点台账：合并视图与双写
    # ------------------------------------------------------------------

    @staticmethod
    def _station_table_rows(db) -> dict[int, dict]:
        return {
            ident: json.loads(payload)
            for ident, payload in db.execute("SELECT id, payload FROM station_entries")
        }

    def _station_records(self, db) -> list[dict]:
        """站点台账合并视图。

        镜像（modules 整块）与台账表按 id 合并：冲突时以镜像为准——只有旧版本
        会只写镜像，镜像一定更新；台账表缺失的 id（未迁完）直接取镜像里的完整
        记录，保证设备部署等引用看到的永远是完整站点。
        """
        table = self._station_table_rows(db)
        merged, seen = [], set()
        for row in self._legacy_rows(db, STATION_MODULE):
            merged.append(row)
            seen.add(row.get("id"))
        for ident in sorted(table):
            if ident not in seen:
                merged.append(table[ident])
        return merged

    def _read_any(self, db, module):
        if module == STATION_MODULE:
            return self._station_records(db)
        return self._legacy_rows(db, module)

    @staticmethod
    def _upsert_station(db, row, now):
        """按原始 id 幂等写入单站点；同编号不同 id 视为冲突，拒绝静默合并。"""
        ident = int(row["id"])
        code = str(row.get(STATION_CODE_FIELD) or "")
        clash = db.execute(
            "SELECT id FROM station_entries WHERE code=? AND id<>?", (code, ident)
        ).fetchone()
        if clash:
            raise MigrationConflict(
                f"站点编号 {code} 同时对应 id {clash[0]} 与 {ident}，拒绝合并"
            )
        db.execute(
            "INSERT INTO station_entries (id, code, status, payload, migrated_at) "
            "VALUES (?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET code=excluded.code, status=excluded.status, "
            "payload=excluded.payload, migrated_at=excluded.migrated_at",
            (
                ident,
                code,
                str(row.get("status") or ""),
                json.dumps(row, ensure_ascii=False),
                now,
            ),
        )

    def _write_station_records(self, db, records):
        """站点写入：同一事务里双写镜像整块 JSON 与台账表逐行。"""
        db.execute(
            "UPDATE modules SET records=? WHERE name=?",
            (json.dumps(records, ensure_ascii=False), STATION_MODULE),
        )
        now = _utcnow()
        ids = []
        for row in records:
            ids.append(int(row["id"]))
            self._upsert_station(db, row, now)
        if ids:
            marks = ",".join("?" for _ in ids)
            db.execute(f"DELETE FROM station_entries WHERE id NOT IN ({marks})", ids)
        else:
            db.execute("DELETE FROM station_entries")

    # ------------------------------------------------------------------
    # 站点台账迁移：按站点提交，中断可续，重试幂等
    # ------------------------------------------------------------------

    @staticmethod
    def _ensure_migration_row(db):
        db.execute(
            "INSERT OR IGNORE INTO store_migration "
            "(module, cursor, status, processed, updated_at) VALUES (?,?,?,?,?)",
            (STATION_MODULE, 0, "pending", 0, _utcnow()),
        )

    def migrate_station_register(self, fail_after: int | None = None) -> dict:
        """把镜像里的站点逐条迁入台账表。

        每条站点一个事务并推进游标，中断后已迁移部分保留；重跑按 id 幂等覆盖，
        不会产生重复站点。fail_after 用于故障注入：处理 N 条后抛
        MigrationInterrupted 模拟升级中断。
        """
        with self._migration_lock:
            with closing(self.connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                self._ensure_migration_row(db)
                db.execute(
                    "UPDATE store_migration SET status=?, updated_at=? WHERE module=?",
                    ("in_progress", _utcnow(), STATION_MODULE),
                )
                legacy = self._legacy_rows(db, STATION_MODULE)
                table = self._station_table_rows(db)
                cursor = db.execute(
                    "SELECT cursor FROM store_migration WHERE module=?",
                    (STATION_MODULE,),
                ).fetchone()[0]
                todo = [
                    row
                    for row in sorted(legacy, key=lambda r: int(r["id"]))
                    if int(row["id"]) > cursor or table.get(int(row["id"])) != row
                ]
            processed = 0
            for row in todo:
                with closing(self.connect()) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    self._upsert_station(db, row, _utcnow())
                    db.execute(
                        "UPDATE store_migration "
                        "SET cursor=MAX(cursor, ?), processed=processed+1, updated_at=? "
                        "WHERE module=?",
                        (int(row["id"]), _utcnow(), STATION_MODULE),
                    )
                processed += 1
                if fail_after is not None and processed >= fail_after:
                    raise MigrationInterrupted(processed)
            with closing(self.connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "UPDATE store_migration SET status=?, updated_at=? WHERE module=?",
                    ("done", _utcnow(), STATION_MODULE),
                )
            return self.station_migration_status()

    def station_migration_status(self) -> dict:
        with closing(self.connect()) as db, db:
            self._ensure_migration_row(db)
            cursor, status, processed, updated_at = db.execute(
                "SELECT cursor, status, processed, updated_at "
                "FROM store_migration WHERE module=?",
                (STATION_MODULE,),
            ).fetchone()
            legacy = self._legacy_rows(db, STATION_MODULE)
            table_ids = {row[0] for row in db.execute("SELECT id FROM station_entries")}
        return {
            "module": STATION_MODULE,
            "status": status,
            "cursor": cursor,
            "processed": processed,
            "updated_at": updated_at,
            "legacy_total": len(legacy),
            "migrated_total": len(table_ids),
            "pending_total": sum(1 for row in legacy if int(row["id"]) not in table_ids),
        }

    # ------------------------------------------------------------------
    # 站点引用核对：精确匹配，不做模糊替换
    # ------------------------------------------------------------------

    @staticmethod
    def _match_code(rows, code):
        if not code:
            return None
        for row in rows:
            if str(row.get(STATION_CODE_FIELD) or "") == code:
                return row
        return None

    def resolve_station(self, code: str) -> dict | None:
        """按站点编号精确查找实际站点；近似编号与未知编号一律返回 None。"""
        with closing(self.connect()) as db:
            return self._match_code(self._station_records(db), str(code or ""))

    def audit_station_reference(self, code: str) -> dict:
        """核对一个站点编号在新旧台账里各自指向哪一个站。"""
        code = str(code or "")
        with closing(self.connect()) as db:
            legacy = self._match_code(self._legacy_rows(db, STATION_MODULE), code)
            migrated = self._match_code(
                list(self._station_table_rows(db).values()), code
            )
            effective = self._match_code(self._station_records(db), code)

        def brief(row):
            if row is None:
                return None
            return {
                "id": row.get("id"),
                STATION_CODE_FIELD: row.get(STATION_CODE_FIELD),
                "站点名称": row.get("站点名称"),
                "status": row.get("status"),
            }

        # 一致 = 两边都查不到，或查到同一站点且记录内容完全相同；
        # 只写镜像的旧版本造成内容漂移时，这里会报不一致，续迁后恢复一致。
        consistent = (legacy is None and migrated is None) or (
            legacy is not None and migrated is not None and legacy == migrated
        )
        return {
            "code": code,
            "legacy": brief(legacy),
            "migrated": brief(migrated),
            "effective": brief(effective),
            "consistent": consistent,
        }

    # ------------------------------------------------------------------
    # 通用读写骨架
    # ------------------------------------------------------------------

    @contextmanager
    def edit(self, module):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            records = self._read_any(db, module)
            token = self.active.set((db, module, records))
            try:
                yield
                if module == STATION_MODULE:
                    self._write_station_records(db, records)
                else:
                    db.execute(
                        "UPDATE modules SET records=? WHERE name=?",
                        (json.dumps(records, ensure_ascii=False), module),
                    )
            finally:
                self.active.reset(token)

    def module_names(self):
        return sorted(SEED_ROWS)

    def rows(self, module):
        active = self.active.get()
        if active:
            db, current, records = active
            return records if module == current else self._read_any(db, module)
        with closing(self.connect()) as db:
            return self._read_any(db, module)

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    def overview(self):
        with closing(self.connect()) as db:
            modules = []
            for key, encoded in db.execute(
                "SELECT name, records FROM modules ORDER BY name"
            ):
                rows = json.loads(encoded)
                modules.append(
                    dict(
                        name=key,
                        created=len(rows),
                        pending=sum(bool(r.get("pending")) for r in rows),
                        abnormal=sum(bool(r.get("abnormal")) for r in rows),
                    )
                )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}


store = Store()


def get_store() -> Store:
    """当前生效的数据仓库；测试可经 set_store 替换以模拟重启/换库。"""
    return store


def set_store(instance: Store) -> None:
    global store
    store = instance
