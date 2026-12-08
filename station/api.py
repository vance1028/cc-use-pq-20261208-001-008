"""FastAPI 入口。站内操作均可在同一文件数据库上恢复。"""

from contextlib import asynccontextmanager
import os
from pathlib import Path
from typing import Annotated

from fastapi import Body, FastAPI, Query, Request
from fastapi.responses import JSONResponse

from .assessment import Assessment
from .contracts import RuleError, key
from .dispatch import Dispatch
from .fieldwork import Fieldwork
from .registry import Registry
from .storage import Store, audit_page, entities
from .telemetry import Telemetry
from .watch import Watch


Record = Annotated[dict, Body()]
PageSize = Annotated[int, Query(ge=1, le=100)]
RowOffset = Annotated[int, Query(ge=0, le=2**63 - 1)]
TextOffset = Annotated[str, Query(max_length=64)]


def create_app(path: str | Path | None = None):
    store = Store(path if path is not None else os.environ.get("STATION_DB", "station.sqlite3"))
    registry = Registry(store)
    telemetry = Telemetry(store)
    assessment = Assessment(store)
    fieldwork = Fieldwork(store)
    dispatch = Dispatch(store)
    watch = Watch(store)

    @asynccontextmanager
    async def lifespan(_):
        store.initialize()
        yield

    app = FastAPI(title="楼宇结构观测值守站", version="1.0.0", lifespan=lifespan)

    @app.exception_handler(RuleError)
    async def rule_error(_request: Request, error: RuleError):
        return JSONResponse(status_code=error.status, content={"code": error.code, "message": str(error)})

    @app.get("/health")
    def health():
        with store.transaction() as db:
            db.execute("SELECT 1 FROM audit LIMIT 1").fetchone()
        return {"station": "available"}

    @app.post("/zones", status_code=201)
    def add_zone(payload: Record):
        return registry.add_zone(payload)

    @app.post("/points", status_code=201)
    def add_point(payload: Record):
        return registry.add_point(payload)

    @app.get("/points/{point}")
    def point_history(point: str):
        return registry.point_history(point)

    @app.post("/points/{point}/bindings", status_code=201)
    def install(point: str, payload: Record):
        return registry.install(point, payload)

    @app.post("/points/{point}/detach")
    def detach(point: str, payload: Record):
        return registry.detach(point, payload)

    @app.post("/bindings/{binding}/calibrations", status_code=201)
    def calibrate(binding: int, payload: Record):
        return registry.calibrate(binding, payload)

    @app.post("/devices", status_code=201)
    def add_device(payload: Record):
        return registry.add_device(payload)

    @app.post("/devices/{device}/boots", status_code=201)
    def boot(device: str, payload: Record):
        return telemetry.boot(device, payload)

    @app.post("/devices/{device}/packets")
    def packet(device: str, payload: Record):
        return telemetry.ingest(device, payload)

    @app.get("/devices/{device}/samples")
    def samples(device: str, after: RowOffset = 0, limit: PageSize = 40):
        return telemetry.trace(device, after, limit)

    @app.post("/reviews", status_code=201)
    def freeze(payload: Record):
        return assessment.freeze(payload)

    @app.get("/reviews/{identifier}")
    def review(identifier: str):
        return assessment.detail(identifier)

    @app.post("/work", status_code=201)
    def open_task(payload: Record):
        return fieldwork.open(payload)

    @app.get("/work/{identifier}")
    def task(identifier: str):
        return fieldwork.detail(identifier)

    @app.post("/work/{identifier}/actions")
    def task_action(identifier: str, payload: Record):
        return fieldwork.change(identifier, payload)

    @app.post("/work/{identifier}/checks", status_code=201)
    def check(identifier: str, payload: Record):
        return fieldwork.check(identifier, payload)

    @app.post("/reports", status_code=201)
    def issue(payload: Record):
        return dispatch.issue(payload)

    @app.get("/reports/{identifier}")
    def report(identifier: str):
        return dispatch.detail(identifier)

    @app.post("/reports/{identifier}/receipt")
    def receive(identifier: str, payload: Record):
        return dispatch.acknowledge(identifier, payload)

    @app.get("/destinations/{destination}/outbox")
    def outbox(destination: str, after: TextOffset = "", limit: PageSize = 40, pending: bool = False):
        return dispatch.outbox(destination, key(after, "游标") if after else "", limit, pending)

    @app.get("/audit")
    def audit(kind: str | None = None, entity: str | None = None, after: RowOffset = 0, limit: PageSize = 40):
        if kind is not None:
            kind = key(kind, "留痕类型")
        if entity is not None:
            entity = key(entity, "留痕对象")
        with store.transaction() as db:
            return audit_page(db, kind, entity, after, limit)

    @app.get("/catalog/{section}")
    def catalog(section: str, after: TextOffset = "", limit: PageSize = 40):
        if section not in {"zones", "points", "devices", "reviews", "work", "reports"}:
            raise RuleError("unknown-section", "未知目录", 404)
        with store.transaction() as db:
            rows, cursor = entities(db, section, key(after, "游标") if after else "", limit)
            entries = []
            for row in rows:
                record = dict(row)
                for bulky in ("body", "closure"):
                    record.pop(bulky, None)
                entries.append(record)
            return {"entries": entries, "cursor": cursor}


    @app.get("/zones/{zone}/readiness")
    def readiness(zone: str, at: int, after: TextOffset = "", limit: PageSize = 40):
        return watch.readiness(zone, at, key(after, "游标") if after else "", limit)

    @app.get("/zones/{zone}/handover")
    def handover(zone: str, now: int, after: TextOffset = "", limit: PageSize = 40):
        return watch.handover(zone, now, key(after, "游标") if after else "", limit)

    return app


app = create_app()
