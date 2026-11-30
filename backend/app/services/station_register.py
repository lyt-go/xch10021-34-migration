"""站点登记领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import get_store


class StationRegisterService(BaseModuleService):
    MODULE = "station_register"
    ENTITY = "监测站点"
    OPERATION_TERM = "确认建站"
    ACTION_HOLD = None
    LIST_FIELDS = ["站点编号", "站点名称", "所属海域", "经纬坐标", "站点类型", "建站日期", "登记人", "备注说明"]
    REQUIRED_FIELDS = ["站点编号", "站点名称", "所属海域"]
    STATUS_ORDER = ["待建站", "已建站", "运行中", "已停用"]
    ACTION_RULES = {"确认建站": "已建站", "启用站点": "运行中", "停用站点": "已停用"}
    NEGATIVE_ACTIONS = ["停用站点"]

    def resolve_by_code(self, code: str) -> dict[str, Any] | None:
        """按站点编号精确查找站点；近似编号与未知编号返回 None，不做替换。"""
        return get_store().resolve_station(code)

    def audit_reference(self, code: str) -> dict[str, Any]:
        """核对编号在新旧台账各自指向哪一个站，供设备部署等模块校验引用。"""
        return get_store().audit_station_reference(code)
