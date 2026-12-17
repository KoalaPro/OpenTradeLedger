from __future__ import annotations

import base64
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from opentradeledger.adapters.registry import AdapterRegistry
from opentradeledger.core.account_partition import (
    parse_adapter_id,
)
from opentradeledger.core.file_importer import (
    commit_venue_import,
    list_import_batches,
    preview_venue_import,
    rollback_import_batch,
)
from opentradeledger.core.store import LedgerStore


class ImportFileItem(BaseModel):
    name: str = Field(..., min_length=1, max_length=260)
    content_b64: str = Field(..., min_length=1)


class ExchangeImportRequest(BaseModel):
    tz_offset_hours: int = Field(default=8, ge=-12, le=14)
    files: list[ImportFileItem] = Field(..., min_length=1, max_length=200)


def register_import_routes(*, app: FastAPI, store: LedgerStore, reg: AdapterRegistry) -> None:
    def _decode_import_uploads(body: ExchangeImportRequest) -> list[tuple[str, bytes]]:
        decoded: list[tuple[str, bytes]] = []
        total_bytes = 0
        for item in body.files:
            try:
                raw = base64.b64decode(item.content_b64, validate=False)
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"Invalid base64 payload for {item.name}") from exc
            total_bytes += len(raw)
            if total_bytes > 80 * 1024 * 1024:
                raise HTTPException(status_code=413, detail="Total upload size exceeds 80MB limit")
            decoded.append((item.name, raw))
        return decoded

    @app.get("/api/v1/exchanges/{venue_id}/imports")
    async def get_exchange_imports(venue_id: str) -> dict[str, Any]:
        vid = venue_id.strip().lower()
        adapter_id = parse_adapter_id(vid)
        if reg.get(adapter_id) is None:
            raise HTTPException(status_code=404, detail="Exchange adapter not found")
        return {"account_id": vid, "adapter_id": adapter_id, "batches": list_import_batches(store, vid)}

    @app.post("/api/v1/exchanges/{venue_id}/imports/preview")
    async def preview_exchange_import(venue_id: str, body: ExchangeImportRequest) -> dict[str, Any]:
        vid = venue_id.strip().lower()
        adapter_id = parse_adapter_id(vid)
        if reg.get(adapter_id) is None:
            raise HTTPException(status_code=404, detail="Exchange adapter not found")
        uploads = _decode_import_uploads(body)
        try:
            return preview_venue_import(store, vid, uploads, tz_offset_hours=body.tz_offset_hours)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/exchanges/{venue_id}/imports/commit")
    async def commit_exchange_import(venue_id: str, body: ExchangeImportRequest) -> dict[str, Any]:
        vid = venue_id.strip().lower()
        adapter_id = parse_adapter_id(vid)
        if reg.get(adapter_id) is None:
            raise HTTPException(status_code=404, detail="Exchange adapter not found")
        uploads = _decode_import_uploads(body)
        try:
            res = commit_venue_import(store, vid, uploads, tz_offset_hours=body.tz_offset_hours)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {**res, "batches": list_import_batches(store, vid)}

    @app.delete("/api/v1/exchanges/{venue_id}/imports/{batch_id}")
    async def delete_exchange_import_batch(venue_id: str, batch_id: str) -> dict[str, Any]:
        vid = venue_id.strip().lower()
        adapter_id = parse_adapter_id(vid)
        if reg.get(adapter_id) is None:
            raise HTTPException(status_code=404, detail="Exchange adapter not found")
        try:
            res = rollback_import_batch(store, vid, batch_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {**res, "batches": list_import_batches(store, vid)}
