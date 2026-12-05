"""设备装机对照表 v2 接口：桥段主数据、交接表导入、装机登记与依据查询。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from app.domain import DomainError, same_bridge, same_segment
from app.install_table import TABLE_VERSION, get_install_table

router = APIRouter(prefix="/api/install-table", tags=["设备装机对照表"])


class SegmentPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    bridge_no: str = Field(alias="桥梁编号", min_length=1)
    segment: str = Field(alias="段号", min_length=1)
    start: str = Field(alias="起点桩号", min_length=1)
    end: str = Field(alias="终点桩号", min_length=1)
    unit: str = Field(alias="桩号单位", min_length=1)
    archive_source: str = Field(alias="归档来源", min_length=1)
    note: str | None = Field(default=None, alias="备注说明")


class TablePayload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    content: str = Field(min_length=1, description="交接表原文（CSV 或 JSON）")
    source_file: str = Field(default="", alias="来源文件")
    batch_ref: str = Field(default="", alias="批次编号")
    version: str = Field(default="", description="v1/v2；留空按字段自动识别")


class TableAliasPayload(BaseModel):
    """兼容直接传 text / table 的调用方。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    text: str | None = None
    table: str | None = None
    source_file: str = Field(default="", alias="来源文件")
    batch_ref: str = Field(default="", alias="批次编号")


class InstallPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    handoff_no: str = Field(alias="交接编号", min_length=1)
    device: str = Field(alias="设备编号", min_length=1)
    bridge_no: str | None = Field(default=None, alias="桥梁编号")
    segment: str | None = Field(default=None, alias="段号")


def _fail(error: DomainError) -> HTTPException:
    return HTTPException(status_code=error.status_code, detail=error.message)


@router.get("")
def describe() -> dict[str, Any]:
    table = get_install_table()
    pending = table.list_migrations(status="待办理")
    blocked = table.list_migrations(status="待补证")
    return {
        "table_version": TABLE_VERSION,
        "module": "install_table",
        "segment_fields": {
            "桥梁编号": "必填，桥梁编号/桥名，支持同义写法归一",
            "段号": "必填，段号",
            "起点桩号": "必填，可写 K1+200、1200、1.2km 等",
            "终点桩号": "必填",
            "桩号单位": "必填，mm/cm/m/km",
            "归档来源": "必填，可核实归属的归档来源",
        },
        "counts": {
            "segments": len(table.all_segments()),
            "pending": len(pending),
            "blocked": len(blocked),
        },
        "pending_workstations": [
            {
                "交接编号": row["handoff_no"],
                "段号": row["segment"],
                "桥段依据": row["segment_reference"],
            }
            for row in pending
        ],
        "blocked_workstations": [
            {"交接编号": row["handoff_no"], "原因": row["reason"]} for row in blocked
        ],
    }


@router.get("/segments")
def list_segments(
    bridge: str | None = Query(default=None, description="按桥梁编号/桥名筛选"),
    segment: str | None = Query(default=None, description="按段号筛选"),
) -> dict[str, Any]:
    table = get_install_table()
    rows = table.list_segments()
    if bridge:
        rows = [row for row in rows if same_bridge(row["桥梁编号"], bridge)]
    if segment:
        rows = [row for row in rows if same_segment(row["段号"], segment)]
    return {"table_version": TABLE_VERSION, "items": rows, "total": len(rows)}


@router.post("/segments", status_code=201)
def create_segment(payload: SegmentPayload) -> dict[str, Any]:
    table = get_install_table()
    try:
        segment = table.register_segment(payload.model_dump(by_alias=True, exclude_none=True))
    except DomainError as error:
        raise _fail(error) from error
    return {"ok": True, "table_version": TABLE_VERSION, "segment": segment}


@router.post("/import", status_code=201)
def import_table(payload: TablePayload) -> dict[str, Any]:
    table = get_install_table()
    try:
        return table.ingest_table(
            payload.content,
            source_file=payload.source_file,
            batch_ref=payload.batch_ref,
        )
    except ValueError as error:
        raise HTTPException(422, f"交接表无法解析：{error}") from error


@router.post("/legacy", status_code=201)
def import_legacy(payload: TableAliasPayload) -> dict[str, Any]:
    content = payload.table or payload.text
    if not content:
        raise HTTPException(422, "缺少交接表内容（text 或 table）")
    table = get_install_table()
    try:
        return table.ingest_table(
            content, source_file=payload.source_file, batch_ref=payload.batch_ref
        )
    except ValueError as error:
        raise HTTPException(422, f"交接表无法解析：{error}") from error


@router.post("/v2", status_code=201)
def import_v2(payload: TableAliasPayload) -> dict[str, Any]:
    content = payload.table or payload.text
    if not content:
        raise HTTPException(422, "缺少交接表内容（text 或 table）")
    table = get_install_table()
    try:
        return table.ingest_table(
            content, source_file=payload.source_file, batch_ref=payload.batch_ref
        )
    except ValueError as error:
        raise HTTPException(422, f"交接表无法解析：{error}") from error


@router.get("/workstations")
def list_workstations(
    status: str | None = Query(default=None),
    batch_ref: str | None = Query(default=None, alias="批次编号"),
    handoff_no: str | None = Query(default=None, alias="交接编号"),
) -> dict[str, Any]:
    table = get_install_table()
    rows = table.list_migrations(status=status, batch_ref=batch_ref, handoff_no=handoff_no)
    return {"table_version": TABLE_VERSION, "items": rows, "total": len(rows)}


@router.post("/installs", status_code=201)
def create_install(payload: InstallPayload) -> dict[str, Any]:
    table = get_install_table()
    try:
        install = table.register_installation(
            handoff_no=payload.handoff_no,
            device=payload.device,
            bridge_no=payload.bridge_no,
            segment=payload.segment,
        )
    except DomainError as error:
        raise _fail(error) from error
    return {"ok": True, "table_version": TABLE_VERSION, "install": install}


@router.get("/installs")
def list_installs(
    handoff_no: str | None = Query(default=None, alias="交接编号"),
    device: str | None = Query(default=None, alias="设备编号"),
) -> dict[str, Any]:
    table = get_install_table()
    rows = table.list_installs(handoff_no=handoff_no, device=device)
    return {"table_version": TABLE_VERSION, "items": rows, "total": len(rows)}


@router.get("/installs/{install_no}")
def get_install(install_no: str) -> dict[str, Any]:
    table = get_install_table()
    install = table.find_install(install_no)
    if install is None:
        raise HTTPException(404, "装机编号不存在")
    return {"table_version": TABLE_VERSION, "install": install}


@router.get("/installs/{install_no}/reference")
def install_reference(install_no: str) -> dict[str, Any]:
    table = get_install_table()
    try:
        install = table.install_reference(install_no)
    except DomainError as error:
        raise _fail(error) from error
    return {"table_version": TABLE_VERSION, "install": install}


@router.get("/reference")
def handoff_reference(
    handoff_no: str = Query(alias="交接编号"),
    device: str | None = Query(default=None, alias="设备编号"),
) -> dict[str, Any]:
    """升级前的已确认单按交接编号（可加设备编号）找回原桥段依据。"""

    table = get_install_table()
    rows = table.reference_for_handoff(handoff_no, device)
    if not rows:
        raise HTTPException(404, "交接编号下没有可用的桥段依据")
    return {"table_version": TABLE_VERSION, "items": rows, "total": len(rows)}


@router.get("/reference/{handoff_no}")
def handoff_reference_path(handoff_no: str) -> dict[str, Any]:
    table = get_install_table()
    rows = table.reference_for_handoff(handoff_no)
    if not rows:
        raise HTTPException(404, "交接编号下没有可用的桥段依据")
    return {"table_version": TABLE_VERSION, "items": rows, "total": len(rows)}
