"""FastAPI 入口：归档接口、查询接口、勘误接口。"""

import os
import threading
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from . import db, network, service
from .schemas import CorrectionSubmission, DaySubmission

DB_PATH = os.environ.get("DB_PATH", "water.db")


def create_app(db_path: str = DB_PATH) -> FastAPI:
    write_lock = threading.Lock()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        conn = db.connect(db_path)
        db.init_db(conn)
        db.seed_network(conn, network.NODES, network.METERS)
        nodes, meters = service.load_network(conn)
        conn.close()
        internal = service.internal_nodes(nodes)
        kept, dropped = service.compute_retention_policy(meters, internal)
        forest = service.build_dropped_forest(meters, internal, dropped)
        app.state.net = service.NetworkContext(
            nodes, meters, internal, kept, dropped, forest
        )
        yield

    app = FastAPI(title="水务抄表归档服务", version="1.0.0", lifespan=lifespan)

    def get_conn():
        conn = db.connect(db_path)
        try:
            yield conn
        finally:
            conn.close()

    def get_net(request: Request) -> service.NetworkContext:
        return request.app.state.net

    @app.exception_handler(service.DomainError)
    async def domain_error_handler(_request: Request, exc: service.DomainError):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    def archive_payload(conn, archive_id: int) -> dict:
        meta, kept = service.get_archive(conn, archive_id)
        return {
            "archive_id": meta["archive_id"],
            "archive_date": meta["archive_date"],
            "kind": meta["kind"],
            "parent_id": meta["parent_id"],
            "created_at": meta["created_at"],
            "kept_count": len(kept),
            "kept_readings": kept,
            "dropped_meter_ids": app.state.net.dropped,
        }

    @app.get("/")
    def root():
        return {
            "service": "水务抄表归档服务",
            "endpoints": [
                "GET  /network",
                "POST /archives",
                "GET  /archives",
                "GET  /archives/{id}",
                "GET  /archives/{id}/full",
                "GET  /archives/{id}/full?meter_ids=M01,M08  # 抽查：只回所选表",
                "POST /archives/{id}/corrections",
            ],
        }

    @app.get("/network")
    def get_network(net: service.NetworkContext = Depends(get_net)):
        return {
            "nodes": [
                {"node_id": n, "kind": k, "is_boundary": k != "internal"}
                for n, k in sorted(net.nodes.items())
            ],
            "internal_nodes": net.internal,
            "meters": net.meters,
            "retention_policy": {
                "total_meters": len(net.meters),
                "kept_count": len(net.kept),
                "kept_meter_ids": net.kept,
                "dropped_meter_ids": net.dropped,
                "note": "dropped 集合的读数不存档，可由留存读数 + 内部节点平衡等式唯一复原",
            },
        }

    @app.post("/archives", status_code=201)
    def submit_day(
        payload: DaySubmission,
        conn=Depends(get_conn),
        net: service.NetworkContext = Depends(get_net),
    ):
        known = {m["meter_id"] for m in net.meters}
        got = set(payload.readings)
        if got != known:
            raise service.DomainError(
                {
                    "error": "readings must cover every meter exactly once",
                    "missing": sorted(known - got),
                    "unknown": sorted(got - known),
                }
            )
        with write_lock:
            archive_id = service.create_archive(
                conn, net, payload.archive_date.isoformat(), "original", payload.readings
            )
        return archive_payload(conn, archive_id)

    @app.get("/archives")
    def list_archives(conn=Depends(get_conn)):
        rows = conn.execute(
            "SELECT archive_id, archive_date, kind, parent_id, created_at "
            "FROM archives ORDER BY archive_id"
        ).fetchall()
        return [dict(r) for r in rows]

    @app.get("/archives/{archive_id}")
    def get_archive_stored(archive_id: int, conn=Depends(get_conn)):
        """档号查询：返回库里实际留存的内容（最少条数的原始读数）。"""
        return archive_payload(conn, archive_id)

    @app.get("/archives/{archive_id}/full")
    def get_archive_full(
        archive_id: int,
        request: Request,
        meter_ids: str | None = None,
        conn=Depends(get_conn),
        net: service.NetworkContext = Depends(get_net),
    ):
        """按档号取回读数。

        - 不传 meter_ids：按原方式回读整表（留存直取 + 等式唯一复原）。
        - 传入可选表号列表（逗号分隔，也支持重复查询参数）：抽查模式，
          只返回档号、所选表的整数读数及 stored/reconstructed 标记；
          只读取当档直接选中的留存值与确实影响所选推算的留存值，
          共用值只取一次；所需留存值缺失时列出缺失表号且整次不出数。
        """
        if meter_ids is None or not meter_ids.strip():
            _meta, kept = service.get_archive(conn, archive_id)
            full = service.reconstruct_full(net.meters, net.internal, net.dropped, kept)
            problems = service.check_balance(net.meters, net.internal, full)
            return {
                "archive_id": archive_id,
                "full_readings": {mid: full[mid] for mid in sorted(full)},
                "balanced": not problems,
                "source": {
                    mid: ("stored" if mid in kept else "reconstructed")
                    for mid in sorted(full)
                },
            }

        # 抽查模式：解析表号（去空白、去重、保序后排序输出）
        raw = []
        for piece in request.query_params.getlist("meter_ids"):
            raw.extend(p.strip() for p in piece.split(","))
        selected = sorted({p for p in raw if p})
        known = {m["meter_id"] for m in net.meters}
        unknown = sorted(set(selected) - known)
        if unknown:
            raise service.DomainError(
                {"error": "unknown meter ids", "unknown": unknown}
            )

        meta, readings, source, required_kept = service.spot_check_archive(
            conn, net, archive_id, selected
        )
        return {
            "archive_id": archive_id,
            "kind": meta["kind"],
            "meter_ids": sorted(readings),
            "readings": {mid: readings[mid] for mid in sorted(readings)},
            "source": {mid: source[mid] for mid in sorted(source)},
            "required_retained_meter_ids": required_kept,
        }

    @app.post("/archives/{archive_id}/corrections", status_code=201)
    def submit_correction(
        archive_id: int,
        payload: CorrectionSubmission,
        conn=Depends(get_conn),
        net: service.NetworkContext = Depends(get_net),
    ):
        if not payload.readings:
            raise service.DomainError({"error": "correction must list at least one reading"})
        meta, kept = service.get_archive(conn, archive_id)
        known = {m["meter_id"] for m in net.meters}
        unknown = sorted(set(payload.readings) - known)
        if unknown:
            raise service.DomainError({"error": "unknown meter ids", "unknown": unknown})
        # 未列出的读数沿用原值：先复原该档整表，再覆盖要改的
        full = service.reconstruct_full(net.meters, net.internal, net.dropped, kept)
        full.update(payload.readings)
        # 改后失衡则整批退回（create_archive 先校验后落库，失败什么都不写）；
        # 配平才另发档号，原档照常可查。
        with write_lock:
            new_id = service.create_archive(
                conn, net, meta["archive_date"], "correction", full, parent_id=archive_id
            )
        return archive_payload(conn, new_id)

    return app


app = create_app()
