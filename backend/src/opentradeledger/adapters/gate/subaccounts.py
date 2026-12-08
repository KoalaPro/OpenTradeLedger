"""Gate master-key inventory. Scoped balance observations and internal transfers only."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from opentradeledger.adapters.gate.client import GateApiHttpError, WINDOW_DAYS_SEC
from opentradeledger.core.venue_primitives import USD_CASH_ASSETS, norm_ms

DAY = 86400
PAGE_SIZE = 100
_ERRORS = (GateApiHttpError, httpx.HTTPError, TimeoutError, ValueError)
_WALLETS = {
    "spot": "sub_account_balances", "futures": "sub_account_futures_balances",
    "margin": "sub_account_margin_balances", "cross_margin": "sub_account_cross_margin_balances",
}


def is_gate_subaccount_only_error(exc: BaseException) -> bool:
    """Match explicit role restrictions. Generic FORBIDDEN also occurs with master keys."""
    if not isinstance(exc, GateApiHttpError) or exc.status_code not in (400, 401, 403):
        return False
    detail = exc.detail
    msg = detail.get("message", "") if isinstance(detail, dict) else detail
    msg = re.sub(r"[-_]", " ", str(msg).lower())
    return bool(re.search(
        r"only (?:the )?(?:main|master) (?:account|user)|(?:main|master) (?:account|user) (?:only|required)"
        r"|sub ?(?:account|user)s?(?: api key)? (?:cannot|can't|not allow|is not allow|is forbidden|is not permitted)",
        msg,
    ))


def _uid(value: Any) -> str:
    value = str(value or "").strip()
    return value if value.isascii() and value.isdigit() and int(value) > 0 else ""


def _num(value: Any) -> Decimal:
    try:
        result = Decimal(str(value))
    except (ValueError, InvalidOperation):
        raise ValueError("invalid Gate amount") from None
    if not result.is_finite():
        raise ValueError("invalid Gate amount")
    return result


def _object(value: Any) -> dict:
    if not isinstance(value, dict):
        raise ValueError("expected Gate object")
    return value


def _list(value: Any) -> list:
    if not isinstance(value, list):
        raise ValueError("expected Gate list")
    return value


def _currency(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing Gate currency")
    return value.strip().upper()


def _child(uid, name):
    return {"uid": uid, "name": name, "discovered": True, "balances": [], "equity_usd": None,
            "balance_status": "unavailable", "equity_source": None, "balance_asof_ms": None}


def _balance_rows(kind, amounts):
    return [{"account_type": kind, "currency": c, "amount": str(v)} for c, v in sorted(amounts.items()) if v]


def _classic_amounts(kind, row):
    available = row.get("available")
    amounts = defaultdict(Decimal)
    if kind == "spot":
        for group in (_object(available), _object(row.get("locking", {}))):
            for coin, value in group.items():
                amounts[_currency(coin)] += _num(value)
    elif kind == "futures":
        for coin, item in _object(available).items():
            item = _object(item)
            if not item:  # Gate returns {} for an unopened settlement currency.
                continue
            if item.get("user") and _uid(item["user"]) != _uid(row["uid"]):
                raise ValueError("futures UID mismatch")
            if item.get("enable_credit") or str(item.get("margin_mode", "0")) not in ("0", "classic"):
                raise ValueError("futures reports unified margin")
            amounts[_currency(item.get("currency") or coin)] += _num(item.get("total")) + _num(item.get("unrealised_pnl", 0))
    else:
        if kind == "cross_margin":
            item = _object(available)
            if str(item.get("user_id")) == "0":
                return {}
            entries = _object(item.get("balances")).items()
            frozen = "freeze"
        else:
            entries = []
            for pair in _list(available):
                for side in ("base", "quote"):
                    item = _object(_object(pair).get(side))
                    entries.append((item.get("currency"), item))
            frozen = "locked"
        for coin, item in entries:
            item = _object(item)
            amounts[_currency(coin)] += (_num(item.get("available")) + _num(item.get(frozen, 0))
                                         - _num(item.get("borrowed", 0)) - _num(item.get("interest", 0)))
    return amounts


def _restore_balance(child, old):
    if old and old.get("balance_asof_ms") is not None:
        for key in ("balances", "balance_asof_ms", "equity_usd", "equity_source"):
            child[key] = old.get(key)
        child["balance_status"] = "stale"


async def _classic_balances(client, batch, accounts, previous, now_ms, prices):
    # The four Wallet endpoints accept multiple child UIDs. Keep batches below the spot page size.
    ids = list(batch)
    complete = {uid: True for uid in ids}
    observed = set()
    for kind, endpoint in _WALLETS.items():
        query = [("sub_uid", ",".join(ids))]
        if kind == "spot":
            query.extend([("page", 1), ("limit", len(ids))])
        try:
            rows = _list(await client.raw_get(f"/wallet/{endpoint}", query))
            if kind == "futures" and rows and isinstance(rows[0], list):
                rows = [r for group in rows for r in _list(group)]
            mapped = {}
            for row in rows:
                uid = _uid(_object(row).get("uid"))
                if uid not in batch or uid in mapped:
                    raise ValueError("unexpected Gate wallet UID")
                mapped[uid] = row
        except _ERRORS:
            mapped = {}
            complete = dict.fromkeys(ids, False)
        for uid, row in mapped.items():
            try:
                balances = _balance_rows(kind, _classic_amounts(kind, row))
            except ValueError:
                complete[uid] = False
                continue
            if kind == "spot" and "locking" not in row:
                # Older API versions returned available amounts alone.
                complete[uid] = False
            observed.add(uid)
            accounts[uid]["balances"].extend(balances)
        # An omitted child is not evidence of a zero wallet.
        for uid in batch.keys() - mapped.keys():
            complete[uid] = False

    needed = {row["currency"] for uid in ids if complete[uid] and batch[uid]
              for row in accounts[uid]["balances"]} - USD_CASH_ASSETS
    if needed and not prices:
        try:
            tickers = _list(await client.raw_get("/spot/tickers", signed=False))
            for ticker in tickers:
                ticker = _object(ticker)
                pair = str(ticker.get("currency_pair") or "")
                if pair.endswith("_USDT"):
                    try:
                        rate = _num(ticker.get("last"))
                    except ValueError:
                        continue
                    if rate > 0:
                        prices[pair[:-5]] = rate
        except _ERRORS:
            pass

    for uid, classic_confirmed in batch.items():
        child = accounts[uid]
        balances = child["balances"]
        if complete[uid] and classic_confirmed and all(r["currency"] in prices or r["currency"] in USD_CASH_ASSETS for r in balances):
            equity = sum((_num(r["amount"]) * prices.get(r["currency"], Decimal(1)) for r in balances), Decimal())
            child.update(equity_usd=str(equity), equity_source="classic_wallets_spot_usdt", balance_status="current", balance_asof_ms=now_ms)
        elif previous.get(uid, {}).get("equity_usd") is not None:
            _restore_balance(child, previous[uid])
        elif uid in observed:
            child.update(balance_status="partial", balance_asof_ms=now_ms)
        else:
            _restore_balance(child, previous.get(uid))


async def _balances(client, accounts, previous, now_ms):
    classic = {}
    for uid, child in accounts.items():
        try:
            result = _object(await client.raw_get("/unified/accounts", [("sub_uid", uid)]))
        except _ERRORS:
            # Wallet permission is independent of Unified permission. Its native values
            # can be displayed, but overlapping wallets cannot be summed without a known mode.
            classic[uid] = False
            continue
        if _uid(result.get("user_id")) != uid:
            _restore_balance(child, previous.get(uid))
            continue
        if result.get("mode") == "classic":
            classic[uid] = True
            continue
        if result.get("mode") not in (None, "single_currency", "multi_currency", "portfolio"):
            _restore_balance(child, previous.get(uid))
            continue
        try:
            coins = _object(result.get("balances"))
            balances = _balance_rows("unified", {_currency(c): _num(_object(v).get("equity")) for c, v in coins.items()})
        except ValueError:
            _restore_balance(child, previous.get(uid))
            continue
        try:
            equity = _num(result.get("unified_account_total_equity"))
        except ValueError:
            if previous.get(uid, {}).get("equity_usd") is not None:
                _restore_balance(child, previous[uid])
            else:
                child.update(balances=balances, balance_status="partial", balance_asof_ms=now_ms)
            continue
        child.update(balances=balances, equity_usd=str(equity), equity_source="unified_account_total_equity",
                     balance_status="current", balance_asof_ms=now_ms)
    prices = {}
    keys = list(classic)
    for i in range(0, len(keys), 20):
        await _classic_balances(client, {uid: classic[uid] for uid in keys[i:i + 20]}, accounts, previous, now_ms, prices)


def _transfer(raw, parent, left, right, occurrences):
    raw = _object(raw)
    uid = _uid(raw.get("sub_account"))
    time_ms = norm_ms(_num(raw.get("timest")))
    amount = _num(raw.get("amount"))
    direction = raw.get("direction")
    if (not uid or (raw.get("uid") and _uid(raw["uid"]) != parent) or not left <= time_ms // 1000 <= right
            or amount <= 0 or direction not in ("to", "from")):
        raise ValueError("invalid Gate sub-account transfer")
    amount_str = format(amount, "f")
    if "." in amount_str:
        amount_str = amount_str.rstrip("0").rstrip(".")
    row = {"uid": uid, "time_ms": time_ms, "currency": _currency(raw.get("currency")), "amount": amount_str,
           "direction": direction, "account_type": str(raw.get("sub_account_type") or "spot"),
           "source": str(raw.get("source") or ""), "status": str(raw.get("status") or "success")}
    if raw.get("client_order_id"):
        parts = [uid, str(raw["client_order_id"])]
        suffix = ""
    else:
        parts = [uid, time_ms, row["currency"], amount_str, direction, row["account_type"], row["source"]]
        key = tuple(parts)
        occurrences[key] += 1
        suffix = f"-{occurrences[key]}"
    row["record_id"] = hashlib.sha256(json.dumps(parts).encode()).hexdigest() + suffix
    return row


async def _transfers(client, scope, meta, parent, now_s, full, lookback):
    through = (meta.get("transfers_through_ms") or 0) // 1000
    retry = meta.get("transfer_retry_from_sec")
    left = now_s - lookback if full or not through else min(through, now_s) - DAY
    if retry is not None:
        left = min(left, retry) if full else retry
    known = set(meta.get("transfer_uids") or [])
    first_read = left
    while left <= now_s:
        right = min(now_s, left + WINDOW_DAYS_SEC - 1)
        occurrences, rows = Counter(), []
        try:
            # A finite guard prevents an upstream ignoring offset from looping forever.
            # Identical consecutive pages can be genuine (the API has no guaranteed row ID).
            for page in range(1000):
                raw = _list(await client.raw_get("/wallet/sub_account_transfers", [
                    ("from", left), ("to", right), ("limit", PAGE_SIZE), ("offset", page * PAGE_SIZE)]))
                if len(raw) > PAGE_SIZE:
                    raise ValueError("oversized Gate transfer page")
                rows.extend(_transfer(r, parent, left, right, occurrences) for r in raw)
                if len(raw) < PAGE_SIZE:
                    break
            else:
                raise ValueError("incomplete Gate transfer pagination")
        except _ERRORS:
            meta.update(transfer_status="stale" if through or known else "unavailable", transfer_retry_from_sec=left)
            break
        scope.upsert_records("gate_subaccount_transfers", rows, key_fn=lambda r: r["record_id"], ts_fn=lambda r: r["time_ms"] / 1000)
        known.update(r["uid"] for r in rows)
        through = max(through, right)
        meta.update(transfers_through_ms=through * 1000,
                    transfers_from_ms=min(meta.get("transfers_from_ms") or first_read * 1000, first_read * 1000))
        left = right + 1
    else:
        meta["transfer_status"] = "current"
        meta.pop("transfer_retry_from_sec", None)
    meta["transfer_uids"] = sorted(known)


def synced_gate_role(scope, uid: str, now_s: int) -> str:
    evidence = (scope.get_kv("gate_subaccounts") or {}).get("role_evidence") or {}
    if uid and uid == evidence.get("uid") and evidence.get("time_ms") == now_s * 1000:
        return evidence.get("role") or ""
    return ""


def _in_parent_directory(store, own_account, uid):
    for account_id in store.list_partition_account_ids("gate"):
        if account_id == own_account:
            continue
        other = store.for_account(account_id, "gate").venue_scope("gate")
        meta = other.get_kv("gate_subaccounts") or {}
        if meta.get("discovery_status") != "current" or not meta.get("discovery_asof_ms"):
            continue
        owner = _uid(other.get_kv("account_uid") or (meta.get("role_evidence") or {}).get("uid"))
        if owner and owner != uid and any(row["uid"] == uid and row.get("discovered", True) for row in meta["accounts"]):
            return True
    return False


async def sync_subaccounts(client, store, live, now_s, force_full, lookback):
    """Update only the current master partition; discovery failures cannot empty its inventory."""
    scope = store.venue_scope("gate")
    meta = scope.get_kv("gate_subaccounts", {}) or {}
    previous = {r["uid"]: r for r in meta.get("accounts", [])}
    role = scope.get_kv("account_role")
    detail = live.get("account_detail") or {}
    unified = live.get("unified") or {}
    futures = live.get("futures_account") or {}
    live_uid = _uid(detail.get("user_id") or unified.get("user_id") or futures.get("user"))
    parent = live_uid or _uid(scope.get_kv("account_uid"))
    prior_evidence = meta.pop("role_evidence", {}) or {}
    if not parent and not role:
        return []
    # Gate may return 200/[] even to a child key. An exact UID in a successfully
    # read parent directory, or a prior verified child role for this UID, settles ownership.
    verified_child = parent and (
        (prior_evidence.get("role") == "subaccount" and prior_evidence.get("uid") == parent)
        or _in_parent_directory(store, scope.venue_id, parent)
    )
    if verified_child:
        meta.update(discovery_status="not_applicable", transfer_status="not_applicable",
                    accounts=[], discovery_asof_ms=None)
        if live_uid:
            meta["role_evidence"] = {"role": "subaccount", "uid": live_uid, "time_ms": now_s * 1000}
        else:
            meta["role_evidence"] = prior_evidence
        scope.set_kv("gate_subaccounts", meta)
        return []
    meta.setdefault("discovery_asof_ms", None)
    meta.setdefault("transfers_through_ms", None)
    warnings = []
    known_child = role == "subaccount" and not meta.get("discovery_asof_ms")
    try:
        raw = _list(await client.raw_get("/sub_accounts", [("type", "0")]))
        accounts = {}
        for item in raw:
            uid = _uid(_object(item).get("user_id"))
            if not uid or uid == parent or uid in accounts:
                raise ValueError("invalid Gate directory")
            accounts[uid] = _child(uid, str(item.get("remark") or item.get("login_name") or ""))
    except _ERRORS as exc:
        explicit_child = is_gate_subaccount_only_error(exc)
        if explicit_child and live_uid:
            meta["role_evidence"] = {"role": "subaccount", "uid": live_uid, "time_ms": now_s * 1000}
        child_key = explicit_child or known_child
        meta["discovery_status"] = "stale" if meta.get("discovery_asof_ms") else "unavailable"
        accounts = {uid: dict(row) for uid, row in previous.items() if row.get("discovered", True)}
        for child in accounts.values():
            if child["balance_asof_ms"] is not None:
                child["balance_status"] = "stale"
        if role == "master" or previous:
            warnings.append("gate_subaccounts: child directory unavailable")
    else:
        if accounts and live_uid:
            meta["role_evidence"] = {"role": "master", "uid": live_uid, "time_ms": now_s * 1000}
        child_key = known_child and not accounts
        meta.update(discovery_status="current", discovery_asof_ms=now_s * 1000)
        await _balances(client, accounts, previous, now_s * 1000)
        if any(r["balance_status"] != "current" for r in accounts.values()):
            warnings.append("gate_subaccounts: child equity coverage incomplete")

    if child_key:
        meta.update(discovery_status="not_applicable", discovery_asof_ms=None, transfer_status="not_applicable", accounts=[])
        scope.set_kv("gate_subaccounts", meta)
        return []
    if parent:
        # Wallet reads and sub-account management have independent permissions.
        await _transfers(client, scope, meta, parent, now_s, force_full, lookback)
        if meta["transfer_status"] != "current" and (role == "master" or accounts or meta["discovery_status"] == "current"):
            warnings.append("gate_subaccount_transfers: history coverage incomplete")
    else:
        meta["transfer_status"] = "stale" if meta.get("transfers_through_ms") else "unavailable"
    for uid in meta.get("transfer_uids") or []:
        if uid not in accounts:
            accounts[uid] = {**_child(uid, previous.get(uid, {}).get("name", "")), "discovered": False}
    meta["accounts"] = list(accounts.values())
    scope.set_kv("gate_subaccounts", meta)
    return warnings
