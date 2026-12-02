"""FastAPI 应用：NFT 组合装备整包交割离线 API。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
或：
    docker compose up --build
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import service
from .db import init_db
from .errors import DomainError
from .schemas import AttachIn, DetachIn, SynthesizeIn, TransferIn


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 启动即建表；SQLite 文件即账本，重启后数据与历史链均可查。
    init_db()
    yield


def create_app() -> FastAPI:
    app = FastAPI(
        title="组合 NFT 整包交割账本 API",
        summary="离线 FastAPI + SQLite：合成期初持有人、装配链、整包过户、拆出与按流水历史核对",
        version="1.0.0",
        lifespan=lifespan,
        openapi_tags=[
            {"name": "meta", "description": "健康检查与账本概览"},
            {"name": "write", "description": "合成 / 装配 / 拆出 / 整包过户（均按入账时点持有人核验操作地址）"},
            {"name": "query", "description": "凭装备号 + 流水号核对入账后的装配链与持有人"},
            {"name": "ledger", "description": "流水与装备台账查询"},
        ],
    )

    # ---------------------------------------------------------- 异常统一格式

    @app.exception_handler(DomainError)
    async def domain_error_handler(request, exc: DomainError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "ok": False,
                "error": {"code": exc.code, "message": exc.message, "details": exc.details},
            },
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "ok": False,
                "error": {
                    "code": "INVALID_REQUEST",
                    "message": "请求体/查询参数缺失或格式不正确，整笔请求未执行",
                    "details": exc.errors(),
                },
            },
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(request, exc: StarletteHTTPException) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"ok": False, "error": {"code": f"HTTP_{exc.status_code}", "message": str(exc.detail)}},
        )

    @app.exception_handler(Exception)
    async def unhandled_error_handler(request, exc: Exception) -> JSONResponse:
        # 兜底：任何未预期异常都不泄露堆栈，且 service 事务已回滚。
        return JSONResponse(
            status_code=500,
            content={"ok": False, "error": {"code": "INTERNAL_ERROR", "message": "服务内部错误，本笔请求已回滚"}},
        )

    # ---------------------------------------------------------- meta

    @app.get("/", tags=["meta"], summary="服务说明与入口")
    def root() -> dict[str, Any]:
        return {
            "ok": True,
            "service": "nft-pack-ledger",
            "name": "组合 NFT 整包交割账本 API",
            "docs": "/docs",
            "health": "/health",
            "endpoints": [
                "POST /api/equipment/synthesize",
                "POST /api/assembly/attach",
                "POST /api/assembly/detach",
                "POST /api/transfer",
                "GET  /api/query/chain?equipment_id=&txn_no=",
                "GET  /api/equipment/{eq_id}",
                "GET  /api/transactions",
                "GET  /api/transactions/{txn_no}",
                "GET  /api/equipment",
            ],
        }

    @app.get("/health", tags=["meta"], summary="健康检查与账本计数")
    def health() -> dict[str, Any]:
        return service.health()

    # ---------------------------------------------------------- 写操作

    @app.post(
        "/api/equipment/synthesize",
        tags=["write"],
        status_code=201,
        summary="合成登记装备，记录期初持有人（首笔入账）",
    )
    def synthesize(body: SynthesizeIn) -> dict[str, Any]:
        return service.synthesize(body)

    @app.post(
        "/api/assembly/attach",
        tags=["write"],
        summary="把最外层装备装入同一持有人的其他装备（禁止成环）",
    )
    def attach(body: AttachIn) -> dict[str, Any]:
        return service.attach(body)

    @app.post(
        "/api/assembly/detach",
        tags=["write"],
        summary="拆出一件：它与下属装备归拆出前持有人，成为新最外层整包",
    )
    def detach(body: DetachIn) -> dict[str, Any]:
        return service.detach(body)

    @app.post(
        "/api/transfer",
        tags=["write"],
        summary="最外层整包过户（写入量与包内件数无关，子件随包换主）",
    )
    def transfer(body: TransferIn) -> dict[str, Any]:
        return service.transfer(body)

    # ---------------------------------------------------------- 读操作

    @app.get(
        "/api/query/chain",
        tags=["query"],
        summary="凭装备号和流水号查该笔入账后的装配链与持有人",
    )
    def query_chain(
        equipment_id: str = Query(..., min_length=1, max_length=64, description="装备号"),
        txn_no: str = Query(..., min_length=1, max_length=32, description="流水号，如 TX-00000006"),
    ) -> dict[str, Any]:
        return service.query_chain(equipment_id, txn_no)

    @app.get("/api/equipment/{eq_id}", tags=["ledger"], summary="查装备当前所在根包、持有人与装配链")
    def get_equipment(eq_id: str) -> dict[str, Any]:
        return service.get_equipment_current(eq_id)

    @app.get("/api/equipment", tags=["ledger"], summary="装备台账列表")
    def list_equipment(limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)) -> dict[str, Any]:
        return service.list_equipment(limit=limit, offset=offset)

    @app.get("/api/transactions", tags=["ledger"], summary="入账流水列表（按序号倒序）")
    def list_transactions(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)) -> dict[str, Any]:
        return service.list_transactions(limit=limit, offset=offset)

    @app.get("/api/transactions/{txn_no}", tags=["ledger"], summary="查单笔流水详情")
    def get_transaction(txn_no: str) -> dict[str, Any]:
        return service.get_transaction(txn_no)

    return app


app = create_app()
