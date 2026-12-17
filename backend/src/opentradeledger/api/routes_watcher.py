from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse, Response

from opentradeledger.api.schemas import (
    TestNotifyRequest,
    WatcherAddRequest,
    WatcherConfigRequest,
    WatcherPatchRequest,
    WatcherTargetsRequest,
)
from opentradeledger.core.copy_watcher import (
    CopyWatcherError,
    CopyWatcherService,
    SharePageRequired,
    humanize_watcher_error,
)
from opentradeledger.core.lead_performance import PERIODS
from opentradeledger.core.ledger_service import LedgerService


def register_watcher_routes(
    *, app: FastAPI, ledger_service: LedgerService, copy_watcher: CopyWatcherService,
    enable_background_sync: bool, save_settings: Callable[..., Awaitable[Response]],
) -> None:
    @app.get("/api/v1/extensions/copy-watcher")
    async def get_copy_watcher(refresh: bool = Query(default=False)) -> dict[str, Any]:
        if bool(ledger_service.demo_mode):
            return copy_watcher.get_status(demo_mode=True)
        if refresh:
            return await copy_watcher.poll_once(force_trades=True)
        st = copy_watcher.get_status(demo_mode=False)
        # Auto-probe once on first read if legacy imported targets have no snapshot yet
        if enable_background_sync and st["items"] and all(it["status"] == "PENDING" for it in st["items"]):
            return await copy_watcher.poll_once(force_trades=True)
        return st

    @app.get("/api/v1/extensions/copy-watcher/performance/{portfolio_id}")
    async def watcher_performance(portfolio_id: str, days: int = 30, summary: bool = False) -> dict[str, Any]:
        if days not in PERIODS:
            raise HTTPException(422, "Unsupported time range")
        if ledger_service.demo_mode or not copy_watcher.has_target(portfolio_id):
            raise HTTPException(404, "Unknown watch target")
        result = await copy_watcher.performance.get(portfolio_id, days, summary)
        if "roi" not in result:
            raise HTTPException(503, "Public performance data unavailable")
        return result

    @app.post("/api/v1/extensions/copy-watcher/targets")
    async def add_copy_watcher_targets(body: WatcherAddRequest) -> Response:
        try:
            rows = await copy_watcher.add_targets(
                body.raw_input,
                slot_alert=body.slot_alert,
                trade_alert=body.trade_alert,
            )
            if bool(ledger_service.demo_mode):
                ledger_service.set_demo_mode(False)
            return JSONResponse(content={
                "ok": True, "added_portfolio_ids": [row["portfolio_id"] for row in rows if row.get("portfolio_id")],
                **copy_watcher.get_status(demo_mode=False),
            })
        except SharePageRequired as exc:
            return JSONResponse(status_code=422, content={
                "detail": "Open the Binance share page in your browser, then paste the trader profile URL here.",
                "detail_zh": str(exc), "share_url": exc.share_url,
            })
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"detail": str(exc), "detail_zh": str(exc)})
        except CopyWatcherError as exc:
            en_err, zh_err = humanize_watcher_error(exc)
            return JSONResponse(status_code=502, content={"detail": en_err, "detail_zh": zh_err})

    @app.put("/api/v1/extensions/copy-watcher")
    async def update_copy_watcher(body: WatcherTargetsRequest) -> dict[str, Any]:
        cleaned = copy_watcher.set_target_ids_bulk(body.targets)
        return {"ok": True, "configured_targets": cleaned, **copy_watcher.get_status(demo_mode=False)}

    @app.put("/api/v1/extensions/copy-watcher/config")
    async def update_copy_watcher_config(body: WatcherConfigRequest) -> Response:
        if not (3 <= body.interval_sec <= 300):
            return JSONResponse(
                status_code=400,
                content={
                    "detail": "Slot scan interval must be between 3 and 300 seconds (min 3s prevents Binance IP rate-limit bans)",
                    "detail_zh": "名额扫描间隔须在 3 ~ 300 秒之间（最低 3 秒以防止触发币安高频访问封禁 IP）",
                },
            )
        if not (10 <= body.trade_interval_sec <= 600):
            return JSONResponse(
                status_code=400,
                content={
                    "detail": "Position inference interval must be between 10 and 600 seconds",
                    "detail_zh": "持仓推算间隔须在 10 ~ 600 秒之间",
                },
            )
        if not (30 <= body.cooldown_sec <= 3600):
            return JSONResponse(
                status_code=400,
                content={
                    "detail": "Slot alarm repeat cooldown must be between 30 and 3600 seconds",
                    "detail_zh": "空位重复响铃冷却时间须在 30 ~ 3600 秒之间",
                },
            )
        ledger_service.update_preferences(
            {
                "watcher_interval_sec": int(body.interval_sec),
                "watcher_trade_interval_sec": int(body.trade_interval_sec),
                "watcher_cooldown_sec": int(body.cooldown_sec),
            }
        )
        copy_watcher.notify_config_changed()
        return JSONResponse(content={"ok": True, **copy_watcher.get_status(demo_mode=bool(ledger_service.demo_mode))})

    @app.patch("/api/v1/extensions/copy-watcher/targets/{portfolio_id}")
    async def patch_copy_watcher_target(portfolio_id: str, body: WatcherPatchRequest) -> dict[str, Any]:
        try:
            copy_watcher.update_target(
                portfolio_id,
                enabled=body.enabled,
                slot_alert=body.slot_alert,
                trade_alert=body.trade_alert,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"ok": True, **copy_watcher.get_status(demo_mode=False)}

    @app.delete("/api/v1/extensions/copy-watcher/targets/{portfolio_id}")
    async def delete_copy_watcher_target(portfolio_id: str) -> dict[str, Any]:
        if not copy_watcher.remove_target(portfolio_id):
            raise HTTPException(status_code=404, detail="Watched portfolio not found")
        return {"ok": True, **copy_watcher.get_status(demo_mode=False)}

    @app.post("/api/v1/extensions/copy-watcher/test-notify")
    async def test_copy_watcher_notify(body: TestNotifyRequest | None = None) -> Response:
        patch = {"notifications": body.notifications} if body and body.notifications is not None else {}
        return await save_settings(patch, test_ring=True, portfolio_id=body.portfolio_id if body else "")
