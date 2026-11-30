"""海洋环境监测数据分析系统 后端服务入口。

启动：uvicorn app.main:app --host 127.0.0.1 --port 8000
健康检查：GET /api/health
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.routers import ROUTERS
from app.services import service_for
from app.store import get_store


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 启动时续迁站点台账：已完成则空转，中断过则从游标继续，幂等。
    get_store().migrate_station_register()
    yield


app = FastAPI(title="海洋环境监测数据分析系统", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/api/health")
def health() -> dict[str, object]:
    """健康检查：确认服务已经监听、示例数据已经就绪。"""
    return {"ok": True, "app": settings.app_name, "modules": len(get_store().module_names())}


@app.get("/api/overview")
def overview() -> dict[str, object]:
    """运营概览：把各业务模块的待处理量汇总成看板卡片。"""
    return get_store().overview()


@app.get("/api/meta/station-migration")
def station_migration_status() -> dict[str, object]:
    """站点台账迁移进度：游标、状态、镜像与台账表各自条数。"""
    return get_store().station_migration_status()


@app.post("/api/meta/station-migration/run")
def station_migration_run() -> dict[str, object]:
    """执行/续迁站点台账迁移；中断后重试幂等，不产生重复站点。"""
    return get_store().migrate_station_register()


@app.get("/api/meta/station-reference/{code}")
def station_reference(code: str) -> dict[str, object]:
    """核对站点编号在新旧台账各自指向哪一个站（精确匹配，不做替换）。"""
    return get_store().audit_station_reference(code)


@app.get("/api/meta/equipment-reference/{entry_id}")
def equipment_reference(entry_id: int) -> dict[str, object]:
    """核对一条设备记录的部署站点引用在新旧台账的指向。"""
    service = service_for("equipment_deploy")
    audit = service.deployment_station_audit(entry_id) if service else None
    if audit is None:
        return {"error": f"设备记录 {entry_id} 不存在或已归档"}
    return audit


# 资源路由含 /api/{module}，必须放在 health / overview / meta 之后注册，
# 否则固定路径会被动态路径抢先匹配。
for module in ROUTERS:
    app.include_router(module.router)
