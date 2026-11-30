"""设备部署领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import get_store


class EquipmentDeployService(BaseModuleService):
    MODULE = "equipment_deploy"
    ENTITY = "设备记录"
    OPERATION_TERM = "确认部署"
    ACTION_HOLD = None
    LIST_FIELDS = ["设备编号", "设备类型", "部署站点", "部署深度", "回收日期", "负责人", "设备状态", "备注说明"]
    REQUIRED_FIELDS = ["设备编号", "设备类型", "部署站点"]
    STATUS_ORDER = ["待部署", "已部署", "运行中", "已回收"]
    ACTION_RULES = {"确认部署": "已部署", "标记运行": "运行中", "回收设备": "已回收"}
    NEGATIVE_ACTIONS = []

    def deployment_station_audit(self, entry_id: int) -> dict[str, Any] | None:
        """核对一条设备记录的部署站点在新旧台账各自指向哪一个站。

        部署站点按原文保留，不做任何改写；核对只读，精确匹配站点编号。
        """
        record = self.get_entry(entry_id)
        if record is None:
            return None
        code = str(record.get("部署站点") or "")
        return {"entry": record, "station": get_store().audit_station_reference(code)}
