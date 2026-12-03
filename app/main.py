"""FastAPI 入口：船端海冰浓度缓存服务。

核心接口
--------
GET  /healthz                         健康检查
GET  /                                服务说明与接口索引
POST /api/v1/archives?date=YYYY-MM-DD 接收整日 CSV（multipart file 或原始 CSV 体）
GET  /api/v1/days                     已发布 UTC 日档列表
GET  /api/v1/days/{date}              某日的全部版本
GET  /api/v1/receipts/{receipt}       回执钉住的版本/窗口（排障用）
GET  /api/v1/ice                      首次全量快照；带 receipt 时返回增量 + 新回执

移交接口（岸站更换供数服务，船凭原回执跨站续取）
------------------------------------------------
POST /api/v1/handover/export          旧站按回执名单打包（回执号/日期/版号/窗口/实领格/格数/摘要）
POST /api/v1/handover/import          新站核对格数与摘要并整包导入（冲突/失败整包退回）
GET  /api/v1/handover/imports         成功导入的移交包审计记录
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from . import __version__, core, db, handover, service


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="船端海冰浓度缓存服务",
    description=(
        "接收按 UTC 日发布的整数格点海冰浓度 CSV；首次取数返回窗口实测格与回执，"
        "带旧回执换日/换窗时只返回 add/update/remove 增量与新回执。"
    ),
    version=__version__,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(core.ApiError)
async def api_error_handler(_request: Request, exc: core.ApiError) -> JSONResponse:
    body: dict[str, Any] = {"error": {"code": exc.code, "message": exc.message}}
    if exc.details is not None:
        body["error"]["details"] = exc.details
    return JSONResponse(status_code=exc.status_code, content=body)


@app.get("/healthz", tags=["meta"])
def healthz() -> dict[str, Any]:
    with db.session() as conn:
        conn.execute("SELECT 1").fetchone()
    return {
        "status": "ok",
        "service": "sea-ice-cache",
        "version": __version__,
        "time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


@app.get("/", tags=["meta"])
def index() -> dict[str, Any]:
    return {
        "service": "sea-ice-cache",
        "version": __version__,
        "rules": {
            "day": "CSV 按 date=YYYY-MM-DD（UTC 日）发布；同日成功上传即生成新版本并切换当前档",
            "failure": "CSV 校验/解析失败或事务失败时不切换日指针，继续提供旧版本",
            "grid": "经纬度均为整数格；经度按 mod 360 归一化，相差 360° 为同一格",
            "window": "纬度闭区间 [lat_min, lat_max]；经度弧 [west, west+span)，含西端不含东端，span=1..360",
            "receipt": "回执钉住当时实领的版本与窗口；带回执请求只返回把旧缓存更新到目标档的增量",
            "single_target": "一次响应的目标数据只来自请求日期当前已发布的一份日档",
            "handover": "换供数站时 POST /api/v1/handover/export 按回执名单打包，新站 POST /api/v1/handover/import 整包核对导入；"
                        "移交不发布日档，船端仍用原 /api/v1/ice 与原回执续取，基准为包内实领格",
        },
        "endpoints": [
            {"method": "POST", "path": "/api/v1/archives", "note": "上传整日 CSV（multipart: date+file，或 raw body + ?date=）"},
            {"method": "GET", "path": "/api/v1/ice", "note": "取数；参数 date,lat_min,lat_max,west,span[,receipt]；移交回执同样适用"},
            {"method": "GET", "path": "/api/v1/days", "note": "已发布日档"},
            {"method": "GET", "path": "/api/v1/days/{date}", "note": "某日版本列表"},
            {"method": "GET", "path": "/api/v1/receipts/{receipt}", "note": "回执元数据（含 origin=local/handover）"},
            {"method": "POST", "path": "/api/v1/handover/export", "note": "旧站按 receipts 名单打包移交（JSON）"},
            {"method": "POST", "path": "/api/v1/handover/import", "note": "新站核对格数/摘要并整包导入；冲突或校验失败整包退回"},
            {"method": "GET", "path": "/api/v1/handover/imports", "note": "成功导入的移交包审计列表"},
            {"method": "GET", "path": "/docs", "note": "OpenAPI 交互文档"},
        ],
    }


# ---------------------------------------------------------------------------
# 入库 / 发布
# ---------------------------------------------------------------------------

@app.post("/api/v1/archives", tags=["archives"], status_code=201)
async def upload_archive(
    request: Request,
    date: str | None = Query(default=None, description="UTC 日期 YYYY-MM-DD（raw CSV 时用查询参数）"),
) -> JSONResponse:
    content_type = request.headers.get("content-type", "").lower()
    filename = "upload.csv"

    if content_type.startswith("multipart/form-data"):
        form = await request.form()
        form_date = form.get("date")
        if form_date and not date:
            date = str(form_date)
        upload = form.get("file") or form.get("csv")
        if upload is None or not hasattr(upload, "read"):
            raise core.ApiError(
                400,
                "NO_FILE",
                "multipart/form-data 中缺少文件字段 file（或 csv）",
            )
        filename = getattr(upload, "filename", None) or filename
        raw = await upload.read()
    elif content_type.startswith("application/json"):
        payload = await request.json()
        if not isinstance(payload, dict):
            raise core.ApiError(400, "BAD_JSON", "JSON 请求体必须是对象")
        if not date:
            date = payload.get("date") or payload.get("day") or payload.get("utc_date")
        csv_text = (
            payload.get("csv")
            or payload.get("csv_text")
            or payload.get("content")
            or payload.get("data")
        )
        if not isinstance(csv_text, str):
            raise core.ApiError(
                400,
                "NO_CSV",
                "JSON 请求体需包含字符串字段 csv（整日 CSV 文本）",
            )
        raw = csv_text.encode("utf-8")
        filename = str(payload.get("filename") or "json-upload.csv")
    else:
        # 原始 CSV 体（Content-Type: text/csv 等），日期走 ?date=
        raw = await request.body()

    date = core.validate_utc_date(date)
    # 解析在事务外完成：任何行错误都不会触碰 day_heads / archives。
    parsed = core.parse_csv(raw, filename=filename)

    with db.session() as conn:
        archive = service.publish_archive(conn, date, filename, parsed)
        payload = {
            "ok": True,
            "message": "CSV 已解析并发布为该 UTC 日的新版本",
            "date": archive["date"],
            "version": archive["version_no"],
            "version_id": archive["id"],
            "current": True,
            "source_filename": archive["source_filename"],
            "content_sha256": archive["content_sha256"],
            "counts": {
                "raw_rows": archive["raw_row_count"],
                "grid_cells": archive["cell_count"],
                "measured": archive["measured_count"],
                "missing": archive["missing_count"],
            },
            "published_at": archive["created_at"],
        }
    return JSONResponse(status_code=201, content=payload)


@app.get("/api/v1/days", tags=["archives"])
def list_days() -> dict[str, Any]:
    with db.session() as conn:
        return {"days": service.list_days(conn)}


@app.get("/api/v1/days/{date}", tags=["archives"])
def get_day(date: str) -> dict[str, Any]:
    date = core.validate_utc_date(date)
    with db.session() as conn:
        versions = service.list_versions(conn, date)
        if not versions:
            raise core.ApiError(404, "DAY_NOT_FOUND", f"UTC 日 {date} 还没有任何已发布版本")
        head = conn.execute(
            "SELECT current_version_id FROM day_heads WHERE date = ?", (date,)
        ).fetchone()
        return {
            "date": date,
            "current_version_id": head["current_version_id"] if head else versions[0]["id"],
            "versions": versions,
        }


@app.get("/api/v1/receipts/{receipt_id}", tags=["receipts"])
def get_receipt(receipt_id: str) -> dict[str, Any]:
    with db.session() as conn:
        row = service.get_receipt(conn, receipt_id)
        if row is None:
            raise core.ApiError(404, "UNKNOWN_RECEIPT", f"回执 {receipt_id} 不存在")
        window = core.window_from_receipt(row)
        return {
            "receipt": row["receipt"],
            "date": row["date"],
            "version": row["version_no"],
            "version_id": row["version_id"],
            "origin": row["origin"],
            "source_station": row["source_station"],
            "package_id": row["package_id"],
            "window": window.to_dict(),
            "result_count": row["result_count"],
            "snapshot_sha256": row["snapshot_sha256"],
            "base_receipt": row["base_receipt"],
            "created_at": row["created_at"],
        }


# ---------------------------------------------------------------------------
# 移交 API：旧站打包 / 新站整包导入 / 导入审计
# ---------------------------------------------------------------------------

async def _read_json_object(request: Request) -> dict[str, Any]:
    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise core.ApiError(400, "BAD_JSON", "请求体必须是合法的 JSON 对象") from exc
    if not isinstance(payload, dict):
        raise core.ApiError(400, "BAD_JSON", "JSON 请求体必须是对象")
    return payload


@app.post("/api/v1/handover/export", tags=["handover"], status_code=200)
async def handover_export(request: Request) -> JSONResponse:
    """旧站按给定回执名单打包移交包（不改变本站任何数据）。

    请求体：``{"receipts": ["rcpt_...", ...], "source_station": "shore-old-01"}``
    （``receipt_ids`` 作为 ``receipts`` 的别名；source_station 缺省取环境变量 STATION_ID）。
    """
    payload = await _read_json_object(request)
    tokens = payload.get("receipts")
    if tokens is None:
        tokens = payload.get("receipt_ids") or payload.get("receipt_list")
    source_station = payload.get("source_station") or payload.get("station")
    if source_station is not None and not isinstance(source_station, str):
        raise core.ApiError(400, "BAD_JSON", "source_station 必须是字符串")

    with db.session() as conn:
        package = handover.export_package(conn, tokens, source_station)  # type: ignore[arg-type]
    return JSONResponse(status_code=200, content=package)


@app.post("/api/v1/handover/import", tags=["handover"], status_code=200)
async def handover_import(request: Request) -> JSONResponse:
    """新站接收移交包：核对格数与快照摘要，冲突/校验失败则整包退回（事务回滚）。"""
    package = await _read_json_object(request)
    with db.session() as conn:
        result = handover.import_package(conn, package)
    return JSONResponse(status_code=200, content=result)


@app.get("/api/v1/handover/imports", tags=["handover"])
def list_handover_imports() -> dict[str, Any]:
    with db.session() as conn:
        return {"imports": handover.list_imports(conn)}


# ---------------------------------------------------------------------------
# 核心取数接口
# ---------------------------------------------------------------------------

@app.get("/api/v1/ice", tags=["ice"])
def get_ice(
    date: str | None = Query(default=None, description="目标 UTC 日 YYYY-MM-DD"),
    lat_min: str | None = Query(default=None, description="纬度闭区间下端（整数，-90..90）"),
    lat_max: str | None = Query(default=None, description="纬度闭区间上端（整数，-90..90）"),
    west: str | None = Query(default=None, description="西端经度（整数，任意；按 360 归一化）"),
    span: str | None = Query(default=None, description="向东跨度整度数 1..360"),
    receipt: str | None = Query(default=None, description="旧回执；提供则返回增量与新回执"),
) -> dict[str, Any]:
    target_date = core.validate_utc_date(date)
    lat_lo = core.as_int(lat_min, "lat_min")
    lat_hi = core.as_int(lat_max, "lat_max")
    west_deg = core.as_int(west, "west")
    span_deg = core.as_int(span, "span")
    target_window = core.build_window(lat_lo, lat_hi, west_deg, span_deg)

    receipt_token = receipt.strip() if receipt else None

    with db.session() as conn:
        target_archive = service.current_archive(conn, target_date)
        if target_archive is None:
            raise core.ApiError(
                404,
                "NO_PUBLISHED_DAY",
                f"目标 UTC 日 {target_date} 尚无已发布日档，请先上传整日 CSV",
            )

        target_cells = service.served_map(conn, target_archive["id"], target_window)

        if receipt_token is None:
            new_receipt = service.create_receipt(
                conn, target_archive, target_window, target_cells
            )
            return service.build_snapshot(
                target_archive, target_window, target_cells, new_receipt
            )

        old_receipt_row = service.get_receipt(conn, receipt_token)
        if old_receipt_row is None:
            raise core.ApiError(
                404,
                "UNKNOWN_RECEIPT",
                "回执不存在或无法识别；请去掉 receipt 重新发起全量取数以重建缓存",
            )

        old_window = core.window_from_receipt(old_receipt_row)
        # 关键：增量基准是回执当时实领的版本/格点（可能该日已换版；移交回执则是
        # 整包导入的实领格快照），不是请求日期当前档，也不按版号跨站关联。
        old_cells = service.receipt_baseline_map(conn, old_receipt_row, old_window)

        new_receipt = service.create_receipt(
            conn,
            target_archive,
            target_window,
            target_cells,
            base_receipt=receipt_token,
        )
        return service.build_delta(
            target_archive,
            target_window,
            target_cells,
            old_receipt_row,
            old_cells,
            receipt_token,
            new_receipt,
        )


# 常用路径别名（规范契约仍以 /api/v1 为准；别名不进入 OpenAPI）
app.add_api_route("/ice", get_ice, methods=["GET"], include_in_schema=False)
app.add_api_route("/api/ice", get_ice, methods=["GET"], include_in_schema=False)
app.add_api_route("/api/v1/ingest", upload_archive, methods=["POST"], include_in_schema=False)
app.add_api_route("/api/handover/export", handover_export, methods=["POST"], include_in_schema=False)
app.add_api_route("/api/handover/import", handover_import, methods=["POST"], include_in_schema=False)
