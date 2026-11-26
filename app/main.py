"""单孔、单指标的地质供数接口。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
接口文档：http://127.0.0.1:8000/docs
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from typing import Any

from fastapi import Body, Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

from . import service
from .config import settings
from .db import get_db
from .schemas import (
    ArchiveIn,
    AssayCorrectionIn,
    AssayIn,
    BatchCorrectionIn,
    CancelIn,
    ConfirmIn,
)

app = FastAPI(
    title="地质建模供数服务（单孔 · 单指标）",
    version="1.0.0",
    description=(
        "整米建档；化验按样段号新增/更正/撤销；厘米区间 [起, 止)；"
        "复测优先、并列最高即冲突；整米无缺测无冲突才按段长加权供数；"
        "仅变化的米段换版并待处理；旧版确认不能清掉新版。"
    ),
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def db_dep() -> Iterator[sqlite3.Connection]:
    settings.refresh()
    yield from get_db()


DB = Depends(db_dep)


@app.get("/", tags=["meta"])
def root() -> dict[str, Any]:
    return {
        "service": "geo-supply",
        "scope": "single hole / single indicator",
        "docs": "/docs",
        "endpoints": {
            "建档": "POST /archive",
            "档案": "GET /archive",
            "新增化验": "POST /assays",
            "化验列表": "GET /assays",
            "化验详情": "GET /assays/{seg_no}",
            "化验留痕": "GET /assays/{seg_no}/revisions",
            "更正化验": "PUT/PATCH /assays/{seg_no}（或 POST .../correct）",
            "批量更正": "POST /assays/corrections/batch（等价 /assays/batch-correct、/assays/batch）",
            "撤销化验": "POST /assays/{seg_no}/cancel（另有 DELETE 别名）",
            "待处理米段": "GET /supply/pending（或 GET /supply）",
            "全部米段最新内容": "GET /supply/meters",
            "单米最新内容": "GET /supply/meters/{meter_no}",
            "单米版本历史": "GET /supply/meters/{meter_no}/versions",
            "确认某版已处理": "POST /supply/meters/{meter_no}/confirm（body 或 ?version=）",
            "演示重置": "POST /admin/reset（需 ALLOW_RESET=1）",
        },
    }


@app.get("/health", tags=["meta"])
def health(db: sqlite3.Connection = DB) -> dict[str, str]:
    db.execute("SELECT 1").fetchone()
    return {"status": "ok"}


# --------------------------------------------------------------------------- #
# 档案
# --------------------------------------------------------------------------- #
@app.post("/archive", status_code=201, tags=["archive"])
def create_archive(payload: ArchiveIn, db: sqlite3.Connection = DB) -> dict[str, Any]:
    return service.create_archive(db, payload)


@app.get("/archive", tags=["archive"])
def get_archive(db: sqlite3.Connection = DB) -> dict[str, Any]:
    return service.get_archive(db)


# --------------------------------------------------------------------------- #
# 化验
# --------------------------------------------------------------------------- #
@app.post("/assays", status_code=201, tags=["assays"])
def add_assay(payload: AssayIn, db: sqlite3.Connection = DB) -> dict[str, Any]:
    return service.add_assay(db, payload)


# --------------------------------------------------------------------------- #
# 化验：批量更正
# 注意：/assays/batch 这类单段路径必须在 /assays/{seg_no} 的 PUT/PATCH 路由
# 之前注册，否则 "batch" 会被当成 seg_no。
# --------------------------------------------------------------------------- #
@app.post("/assays/corrections/batch", tags=["assays"])
def correct_assays_batch(
    payload: BatchCorrectionIn, db: sqlite3.Connection = DB
) -> dict[str, Any]:
    """一批更正一次提交：字段/校验规则与单条 PUT /assays/{seg_no} 相同。

    - 按 ``corrections`` 数组顺序逐条校验、更正、写 ``assay_revision`` 留痕；
      同一样段可在批中出现多次，后一条以前一条更正后的状态做局部合并。
    - 整批一个事务：任一条无效或写入失败，化验、留痕、供数全部回滚。
    - 供数只在整批结束后，对各样段“批前或批后覆盖”的米段用最终状态重算一次；
      只有内容相对批前最新版变化的米才换一版并置为待处理。
    """
    return service.correct_assay_batch(db, payload)


# 兼容不同命名习惯的等价入口（OpenAPI 文档里只展示主路径）
@app.api_route(
    "/assays/batch",
    methods=["POST", "PUT", "PATCH"],
    tags=["assays"],
    include_in_schema=False,
)
@app.post("/assays/batch-correct", tags=["assays"], include_in_schema=False)
@app.post("/assays/batch_correct", tags=["assays"], include_in_schema=False)
@app.post("/assays/batch-corrections", tags=["assays"], include_in_schema=False)
@app.post("/assays/batch_corrections", tags=["assays"], include_in_schema=False)
@app.post("/assays/batch-correction", tags=["assays"], include_in_schema=False)
@app.post("/assays/batch_correction", tags=["assays"], include_in_schema=False)
@app.post("/assays/correct-batch", tags=["assays"], include_in_schema=False)
@app.post("/assays/correction-batch", tags=["assays"], include_in_schema=False)
@app.post("/assays/correct/batch", tags=["assays"], include_in_schema=False)
@app.post("/assays/correction/batch", tags=["assays"], include_in_schema=False)
@app.post("/assays/corrections", tags=["assays"], include_in_schema=False)
@app.post("/assays/correct", tags=["assays"], include_in_schema=False)
@app.post("/corrections/batch", tags=["assays"], include_in_schema=False)
@app.post("/batch-corrections", tags=["assays"], include_in_schema=False)
def correct_assays_batch_alias(
    payload: BatchCorrectionIn, db: sqlite3.Connection = DB
) -> dict[str, Any]:
    return service.correct_assay_batch(db, payload)


@app.get("/assays", tags=["assays"])
def list_assays(
    status: str = Query(default="all", description="all / active / canceled"),
    db: sqlite3.Connection = DB,
) -> dict[str, Any]:
    items = service.list_assays(db, status)
    return {"count": len(items), "items": items}


@app.get("/assays/{seg_no}", tags=["assays"])
def get_assay(seg_no: str, db: sqlite3.Connection = DB) -> dict[str, Any]:
    return service.get_assay(db, seg_no)


@app.get("/assays/{seg_no}/revisions", tags=["assays"])
def get_assay_revisions(
    seg_no: str, db: sqlite3.Connection = DB
) -> dict[str, Any]:
    """查看单个样段的逐次操作留痕（含批量更正中同一样段的多次 correct）。"""
    return service.list_revisions(db, seg_no)


@app.put("/assays/{seg_no}", tags=["assays"])
def correct_assay(
    seg_no: str, payload: AssayCorrectionIn, db: sqlite3.Connection = DB
) -> dict[str, Any]:
    return service.correct_assay(db, seg_no, payload)


# PATCH 与 POST .../correct 都是“更正”的等价写法
@app.patch("/assays/{seg_no}", tags=["assays"])
def patch_assay(
    seg_no: str, payload: AssayCorrectionIn, db: sqlite3.Connection = DB
) -> dict[str, Any]:
    return service.correct_assay(db, seg_no, payload)


@app.post("/assays/{seg_no}/correct", tags=["assays"])
def correct_assay_alias(
    seg_no: str, payload: AssayCorrectionIn, db: sqlite3.Connection = DB
) -> dict[str, Any]:
    return service.correct_assay(db, seg_no, payload)


@app.post("/assays/{seg_no}/cancel", tags=["assays"])
def cancel_assay(
    seg_no: str,
    payload: CancelIn | None = None,
    db: sqlite3.Connection = DB,
) -> dict[str, Any]:
    return service.cancel_assay(db, seg_no, payload)


@app.delete("/assays/{seg_no}", tags=["assays"])
def delete_assay_alias(
    seg_no: str,
    payload: CancelIn | None = None,
    db: sqlite3.Connection = DB,
) -> dict[str, Any]:
    """DELETE 作为“撤销”的 RESTful 别名（软撤销，不物理删除）。"""
    return service.cancel_assay(db, seg_no, payload)


# --------------------------------------------------------------------------- #
# 供数
# --------------------------------------------------------------------------- #
@app.get("/supply/pending", tags=["supply"])
def pending(db: sqlite3.Connection = DB) -> dict[str, Any]:
    return service.list_pending(db)


# 简短别名：GET /supply 直接看待处理
@app.get("/supply", tags=["supply"])
def supply_alias(db: sqlite3.Connection = DB) -> dict[str, Any]:
    return service.list_pending(db)


@app.get("/supply/meters", tags=["supply"])
def meters(db: sqlite3.Connection = DB) -> dict[str, Any]:
    return service.list_meters(db)


@app.get("/supply/meters/{meter_no}", tags=["supply"])
def meter(meter_no: int, db: sqlite3.Connection = DB) -> dict[str, Any]:
    return service.get_meter(db, meter_no)


@app.get("/supply/meters/{meter_no}/versions", tags=["supply"])
def meter_versions(meter_no: int, db: sqlite3.Connection = DB) -> dict[str, Any]:
    return service.list_versions(db, meter_no)


@app.post("/supply/meters/{meter_no}/confirm", tags=["supply"])
def confirm(
    meter_no: int,
    version: int | None = Query(default=None, description="也可用 query 传版号"),
    payload: ConfirmIn | None = Body(default=None),
    db: sqlite3.Connection = DB,
) -> dict[str, Any]:
    ver = version if version is not None else (payload.version if payload else None)
    if ver is None:
        raise HTTPException(
            status_code=422,
            detail={"code": "version_required",
                    "message": "请在 JSON body 或 ?version= 中提供要确认的版号"},
        )
    return service.confirm_meter(db, meter_no, ConfirmIn(version=ver))


# 方便把 meter_no 放在 body 里调用的等价入口
@app.post("/supply/confirm", tags=["supply"])
def confirm_flat(payload: dict[str, Any], db: sqlite3.Connection = DB) -> dict[str, Any]:
    try:
        meter_no = int(payload["meter_no"])
        version = int(payload["version"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(
            status_code=422,
            detail={"code": "bad_body",
                    "message": "body 必须包含整数 meter_no 与 version"},
        )
    return service.confirm_meter(db, meter_no, ConfirmIn(version=version))


# --------------------------------------------------------------------------- #
# 演示辅助
# --------------------------------------------------------------------------- #
@app.post("/admin/reset", tags=["admin"])
def reset(db: sqlite3.Connection = DB) -> dict[str, Any]:
    settings.refresh()
    if not settings.allow_reset:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "reset_disabled",
                "message": "重置接口默认关闭；需要环境变量 ALLOW_RESET=1",
            },
        )
    return service.reset_all(db)
