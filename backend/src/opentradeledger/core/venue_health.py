"""Per-account connection health, latest attempt evidence and bilingual exchange diagnostics."""

from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any

import httpx

from opentradeledger.adapters.easicoin.identity import EasiCoinIdentityError
from opentradeledger.adapters.gate.client import is_unopened_gate_copy_probe
from opentradeledger.core.account_partition import AccountIdentityError, parse_adapter_id
from opentradeledger.core.store import LedgerStore

VENUE_HEALTH_META_KEY = "venue_health"
TRANSIENT_FAILURE_THRESHOLD = 3
_TRANSIENT_DIAGNOSTICS = {"NETWORK_UNREACHABLE", "RATE_LIMITED", "UPSTREAM_5XX"}

_SENSITIVE_TOKEN_RE = re.compile(r"([A-Za-z0-9_\-]{28,})")
_TRANSIENT_CODE_RE = re.compile(r"(?:^|[^0-9])(-1003|50011|50004|50001|10006|10016|429000)(?:$|[^0-9])")


class IdentityProbeTransientError(RuntimeError):
    """Raised when the main connection succeeds, but an auxiliary UID/role endpoint suffers a transient outage."""


def is_transient_upstream_error(exc: BaseException) -> bool:
    """Return True when `exc` represents a network timeout, transport failure, HTTP 429, or HTTP 5xx/busy error."""
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, (IdentityProbeTransientError, httpx.TransportError, TimeoutError, ConnectionError)):
            return True
        if isinstance(cur, httpx.HTTPStatusError) and cur.response is not None:
            if cur.response.status_code in {429, 500, 502, 503, 504}:
                return True
        status_attr = getattr(cur, "status_code", None)
        if isinstance(status_attr, int) and status_attr in {429, 500, 502, 503, 504}:
            return True
        code_attr = str(getattr(cur, "code", "") or "").strip()
        if code_attr in {"-1003", "50011", "50004", "50001", "10006", "10016", "429000"}:
            return True
        cur = cur.__cause__ or cur.__context__

    raw = f"{type(exc).__name__}: {exc}"
    low = raw.lower()
    if _TRANSIENT_CODE_RE.search(raw):
        return True
    if any(
        tok in low
        for tok in (
            "http 429",
            "429 too many",
            "status 429",
            "(429",
            "rate limit",
            "too many requests",
            "too frequent",
            "http 500",
            "http 502",
            "http 503",
            "http 504",
            "(500",
            "(502",
            "(503",
            "(504",
            "500 internal",
            "502 bad gateway",
            "503 service",
            "504 gateway",
            "bad gateway",
            "service unavailable",
            "gateway timeout",
            "internal server error",
            "upstream unavailable",
            "system busy",
            "server busy",
            "timeout",
            "timed out",
            "connecttimeout",
            "readtimeout",
            "connecterror",
            "connection refused",
            "network is unreachable",
            "name or service not known",
            "temporary failure in name resolution",
            "all connection attempts failed",
            "eof occurred",
        )
    ):
        return True
    return False


def _sanitize_raw_error(raw: Any, max_len: int = 280) -> str:
    if isinstance(raw, httpx.HTTPStatusError):
        # httpx includes the signed request URL in its exception message.
        status = raw.response.status_code
        return f"HTTP {status} {httpx.codes.get_reason_phrase(status)}"
    txt = str(raw or "").strip()
    txt = re.sub(r"""https?://[^\s'"<>]+""", "[URL]", txt, flags=re.IGNORECASE)
    txt = re.sub(r"""(/[\w./%~-]+)\?[^\s'"<>]+""", r"\1", txt)
    if isinstance(raw, BaseException):
        cls_name = type(raw).__name__
        if not txt:
            txt = cls_name
        elif cls_name.lower() not in txt.lower():
            txt = f"{cls_name}: {txt}"
    txt = re.sub(r"\s+", " ", txt)
    # Strip HTML error pages (e.g., nginx / openresty / CloudFront) down to title or status
    if "<html" in txt.lower() or "<title>" in txt.lower():
        m = re.search(r"<title>(.*?)</title>", txt, flags=re.IGNORECASE)
        if m:
            prefix = txt.split("<")[0].strip().rstrip(":")
            title = m.group(1).strip()
            txt = f"{prefix}: {title}" if prefix else title
        else:
            txt = re.sub(r"<[^>]+>", " ", txt)
            txt = re.sub(r"\s+", " ", txt).strip()

    def _mask_long(match: re.Match[str]) -> str:
        tok = match.group(1)
        if tok.startswith("http") or "/" in tok:
            return tok
        return f"{tok[:4]}…{tok[-4:]}"

    txt = _SENSITIVE_TOKEN_RE.sub(_mask_long, txt)
    if len(txt) > max_len:
        return txt[: max_len - 1] + "…"
    return txt or "Unknown API error"


def humanize_exchange_error(venue_id: str, raw_err: Any) -> dict[str, str]:
    """Classify cryptic exchange HTTP/API errors into clear bilingual explanations + sanitized raw detail."""
    if isinstance(raw_err, (EasiCoinIdentityError, AccountIdentityError)):
        return {"code": raw_err.code, "reason": raw_err.reason, "reason_zh": raw_err.reason_zh, "raw": ""}
    raw_clean = _sanitize_raw_error(raw_err)
    status = getattr(raw_err, "status_code", None)
    code = str(getattr(raw_err, "code", "") or getattr(raw_err, "ret_code", "") or "")
    if not code:
        match = _TRANSIENT_CODE_RE.search(raw_clean)
        code = match.group(1) if match else ""
    low = raw_clean.lower()
    if isinstance(status, int):
        low = f"http {status} {low}"

    # 1. Passphrase issues (OKX / Bitget)
    if any(
        k in low
        for k in (
            "passphrase",
            "50105",
            "40014",
            "400172",
            "access-passphrase",
        )
    ):
        return {
            "code": "PASSPHRASE_ERROR",
            "reason": "Incorrect or missing API Passphrase — verify the passphrase set when creating this API key.",
            "reason_zh": "API 口令（Passphrase）错误或缺失，请核对在交易所创建该 API Key 时设置的口令。",
            "raw": raw_clean,
        }

    # 2. Clock / timestamp drift
    if any(
        k in low
        for k in (
            "-1021",
            "recvwindow",
            "timestamp for this request",
            "request timestamp",
            "50102",
            "40002",
            "request expired",
            "timestamp expired",
        )
    ):
        return {
            "code": "CLOCK_DRIFT",
            "reason": "System clock drift exceeds exchange recvWindow — enable NTP automatic time sync on this host/NAS.",
            "reason_zh": "本机或 NAS 系统时间偏差超出交易所允许范围，请开启系统 NTP 自动网络对时后重试。",
            "raw": raw_clean,
        }

    # 3. Binance -2015 combined key / IP / permission error
    if "-2015" in low or ("invalid api-key" in low and "ip" in low):
        return {
            "code": "AUTH_OR_IP_REJECTED",
            "reason": "Invalid API key, missing Read-Only permission, or your host/NAS public IP is not whitelisted.",
            "reason_zh": "API Key 无效、未勾选只读权限，或当前本机/NAS 的出口 IP 未加入交易所 API 白名单。",
            "raw": raw_clean,
        }

    # 4. IP whitelist explicit rejection
    if any(
        k in low
        for k in (
            "ip not in whitelist",
            "invalid ip",
            "unmatched ip",
            "50110",
            "10010",
            "ip address",
            "whitelist",
        )
    ):
        return {
            "code": "IP_NOT_WHITELISTED",
            "reason": "Current public IP is rejected by the exchange API whitelist — add this host/NAS IP or relax IP restriction.",
            "reason_zh": "当前出口 IP 不在交易所 API 白名单内，请将该设备/NAS 公网 IP 加入白名单。",
            "raw": raw_clean,
        }

    # 5. Invalid API Key / Secret / HMAC Signature
    if (parse_adapter_id(venue_id) == "bingx" and re.search(r"\b100413\b", low)) or any(
        k in low
        for k in (
            "invalid key",
            "invalid api",
            "api-key format invalid",
            "-2014",
            "-1022",
            "signature",
            "sign",
            "50111",
            "50113",
            "40009",
            "40012",
            "10003",
            "10004",
            "700004",
            "http 401",
            "401 unauthorized",
            "apikey invalid",
            "access key",
        )
    ):
        return {
            "code": "INVALID_CREDENTIALS",
            "reason": "API Key or Secret rejected (authentication/signature failed) — verify the key is complete, unrevoked, and Read-Only.",
            "reason_zh": "API Key 或 Secret 校验失败（签名或密钥无效/已过期），请检查密钥是否完整复制且未失效。",
            "raw": raw_clean,
        }

    # 6. Rate limiting
    if code in {"-1003", "50011", "10006", "429000"} or any(
        k in low for k in ("http 429", "429 too many", "-1003", "50011", "rate limit", "too frequent", "too many requests")
    ):
        return {
            "code": "RATE_LIMITED",
            "reason": "Exchange API rate limit reached (HTTP 429). Wait before retrying.",
            "reason_zh": "触发交易所接口限频（HTTP 429），请稍候再试。",
            "raw": raw_clean,
        }

    # Upstream HTTP errors and documented exchange busy/maintenance codes.
    upstream_unavailable = re.search(r"\bhttp 5\d{2}\b", low) or code in {"50001", "50004", "10016"} or any(
        k in low
        for k in (
            "http 500",
            "http 502",
            "http 503",
            "http 504",
            "(500)",
            "(502)",
            "(503)",
            "(504)",
            "bad gateway",
            "service unavailable",
            "gateway timeout",
            "internal server error",
        )
    )

    if any(k in low for k in ("http 403", "http 451", "forbidden", "restricted location")) or (
        not upstream_unavailable and any(k in low for k in ("cloudfront", "cloudflare"))
    ):
        return {
            "code": "REGIONAL_OR_WAF_BLOCK",
            "reason": "Request blocked by exchange WAF or regional restriction (HTTP 403/451) — check proxy region or API permissions.",
            "reason_zh": "请求被交易所防火墙或地区限制拦截（HTTP 403/451），请检查网络代理节点地区或 API 权限。",
            "raw": raw_clean,
        }

    # Missing permission
    if any(k in low for k in ("permission", "unauthorized", "no authority", "forbidden")):
        return {
            "code": "PERMISSION_DENIED",
            "reason": "API key lacks required Read-Only account/futures query permission on this exchange.",
            "reason_zh": "该 API Key 缺少账户或合约只读查询权限，请在交易所后台勾选只读读取权限。",
            "raw": raw_clean,
        }

    if upstream_unavailable:
        return {
            "code": "UPSTREAM_5XX",
            "reason": f"{venue_id.upper()} upstream server is temporarily unavailable (HTTP 5xx). Please retry shortly.",
            "reason_zh": f"{venue_id.upper()} 交易所服务暂时不可用（HTTP 5xx），请稍后重试。",
            "raw": raw_clean,
        }

    # Network / DNS / proxy / timeout
    if isinstance(raw_err, (
        httpx.NetworkError, httpx.TimeoutException, httpx.RemoteProtocolError, httpx.ProxyError,
        ConnectionError, TimeoutError,
    )) or any(
        k in low
        for k in (
            "timeout",
            "timed out",
            "connecttimeout",
            "readtimeout",
            "connecterror",
            "failed (0)",
            "connection refused",
            "network is unreachable",
            "name or service not known",
            "nodename nor servname",
            "temporary failure in name resolution",
            "proxy",
            "ssl",
            "eof occurred",
            "all connection attempts failed",
        )
    ):
        return {
            "code": "NETWORK_UNREACHABLE",
            "reason": f"Cannot reach {venue_id.upper()} API (network/proxy timeout) — check internet access or HTTPS_PROXY.",
            "reason_zh": f"无法连接 {venue_id.upper()} 接口（网络或代理超时），请检查本机/NAS 网络连通性或 HTTPS_PROXY 配置。",
            "raw": raw_clean,
        }

    return {
        "code": "API_ERROR",
        "reason": f"{venue_id.upper()} API returned an error: {raw_clean}",
        "reason_zh": f"{venue_id.upper()} 接口返回异常：{raw_clean}",
        "raw": raw_clean,
    }


def visible_sync_warnings(warnings: list[Any]) -> list[str]:
    texts = dict.fromkeys(str(w or "").strip() for w in warnings)
    return [w for w in texts if w and not is_unopened_gate_copy_probe(w)]


class VenueHealthTracker:
    """Persists real connection health per exchange in SQLite meta (`venue_health`)."""

    def __init__(self, store: LedgerStore) -> None:
        self.store = store

    def get_all(self) -> dict[str, dict[str, Any]]:
        raw = self.store.get_meta(VENUE_HEALTH_META_KEY, {})
        return dict(raw) if isinstance(raw, dict) else {}

    def display_revision(self) -> str:
        """Detect a changed connection badge, error or warning without sending account details."""
        fields = ("status", "error_code", "error_reason", "error_reason_zh", "raw_error", "warnings")
        visible = {
            venue: [state.get(field) for field in fields]
            for venue, state in self.get_all().items() if isinstance(state, dict)
        }
        return hashlib.sha256(json.dumps(visible, sort_keys=True).encode()).hexdigest()

    def _save_all(self, data: dict[str, dict[str, Any]]) -> None:
        self.store.set_meta(VENUE_HEALTH_META_KEY, data)

    def mark_unverified(self, venue_id: str) -> dict[str, Any]:
        vid = venue_id.strip().lower()
        all_h = self.get_all()
        now_ms = int(time.time() * 1000)
        entry = {
            "status": "unverified",
            "last_attempt_ms": now_ms,
            "last_ok_ms": int((all_h.get(vid) or {}).get("last_ok_ms") or 0),
            "error_code": "",
            "error_reason": "",
            "error_reason_zh": "",
            "raw_error": "",
            "warnings": [],
        }
        all_h[vid] = entry
        self._save_all(all_h)
        return entry

    def record_success(self, venue_id: str, *, warnings: list[str] | None = None) -> dict[str, Any]:
        vid = venue_id.strip().lower()
        all_h = self.get_all()
        now_ms = int(time.time() * 1000)
        clean_warnings = list(
            dict.fromkeys(str(w).strip() for w in (warnings or []) if str(w or "").strip())
        )
        entry = {
            "status": "connected",
            "last_attempt_ms": now_ms,
            "last_ok_ms": now_ms,
            "last_attempt_error_code": "",
            "consecutive_failures": 0,
            "error_code": "",
            "error_reason": "",
            "error_reason_zh": "",
            "raw_error": "",
            "warnings": clean_warnings,
        }
        all_h[vid] = entry
        self._save_all(all_h)
        return entry

    def record_error(self, venue_id: str, raw_err: Any) -> dict[str, Any]:
        """A direct connection test or identity conflict takes effect immediately."""
        diag = humanize_exchange_error(venue_id, raw_err)
        entry, _ = self._record_failure(venue_id, diag)
        return entry

    def record_sync_error(
        self, venue_id: str, raw_err: Exception, *, poll_state: dict[str, Any], forced: bool,
    ) -> tuple[dict[str, str], bool]:
        """Return the actual attempt diagnosis and whether this run reached the Bark threshold."""
        diag = humanize_exchange_error(venue_id, raw_err)
        _, alert = self._record_failure(venue_id, diag, poll_state=poll_state, forced=forced)
        return diag, alert

    def _record_failure(
        self, venue_id: str, diag: dict[str, str], *, poll_state: dict[str, Any] | None = None, forced: bool = False,
    ) -> tuple[dict[str, Any], bool]:
        vid = venue_id.strip().lower()
        all_h = self.get_all()
        prev = all_h.get(vid) if isinstance(all_h.get(vid), dict) else {}
        if not prev and poll_state:
            # Older databases may have only the schedule's last successful sync.
            prev = self.resolve_state(vid, configured=True, poll_state=poll_state)
        from_sync = poll_state is not None
        previous_count = int(prev.get("consecutive_failures") or 0)
        failures = previous_count + int(from_sync)
        threshold = TRANSIENT_FAILURE_THRESHOLD if diag["code"] in _TRANSIENT_DIAGNOSTICS else 1
        keep_verified_health = (
            from_sync and not forced and failures < threshold
            and prev.get("status") == "connected" and bool(prev.get("last_ok_ms"))
        )
        # Recover the previous Bark threshold for outages which started on an older release.
        previous_threshold = TRANSIENT_FAILURE_THRESHOLD if prev.get("error_code") in _TRANSIENT_DIAGNOSTICS else 1
        alerted = prev.get("sync_alert_raised", prev.get("status") == "error" and previous_count >= previous_threshold)
        notify = from_sync and not alerted and failures >= threshold
        entry = {
            **prev,
            "last_attempt_ms": int(time.time() * 1000),
            "last_ok_ms": int(prev.get("last_ok_ms") or 0),
            "last_attempt_error_code": diag["code"],
            "consecutive_failures": failures,
            "sync_alert_raised": bool(alerted or notify),
            "warnings": list(prev.get("warnings") or []),
        }
        if not keep_verified_health:
            entry.update(
                status="error", error_code=diag["code"], error_reason=diag["reason"],
                error_reason_zh=diag["reason_zh"], raw_error=diag["raw"],
            )
        all_h[vid] = entry
        self._save_all(all_h)
        return entry, notify

    def remove(self, venue_id: str) -> None:
        vid = venue_id.strip().lower()
        all_h = self.get_all()
        if vid in all_h:
            all_h.pop(vid, None)
            self._save_all(all_h)

    def resolve_state(
        self,
        venue_id: str,
        *,
        configured: bool,
        enabled: bool = True,
        poll_state: dict[str, Any] | None = None,
        health: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not configured:
            return {
                "status": "not_configured",
                "last_attempt_ms": 0,
                "last_ok_ms": 0,
                "error_code": "",
                "error_reason": "",
                "error_reason_zh": "",
                "raw_error": "",
                "warnings": [],
            }
        if not enabled:
            return {
                "status": "disabled",
                "last_attempt_ms": 0,
                "last_ok_ms": 0,
                "error_code": "",
                "error_reason": "",
                "error_reason_zh": "",
                "raw_error": "",
                "warnings": [],
            }

        vid = venue_id.strip().lower()
        recorded = (self.get_all() if health is None else health).get(vid)
        if isinstance(recorded, dict) and recorded.get("status") in {"connected", "error", "unverified"}:
            out = dict(recorded)
            raw_w = out.get("warnings")
            out["warnings"] = visible_sync_warnings(raw_w) if isinstance(raw_w, list) else []
            return out

        # Backward compatibility: if adaptive sync schedule already recorded a clean sync timestamp
        last_sync_sec = int((poll_state or {}).get("last_sync_sec") or 0)
        if last_sync_sec > 0:
            return {
                "status": "connected",
                "last_attempt_ms": last_sync_sec * 1000,
                "last_ok_ms": last_sync_sec * 1000,
                "error_code": "",
                "error_reason": "",
                "error_reason_zh": "",
                "raw_error": "",
                "warnings": [],
            }

        return {
            "status": "unverified",
            "last_attempt_ms": 0,
            "last_ok_ms": 0,
            "error_code": "",
            "error_reason": "",
            "error_reason_zh": "",
            "raw_error": "",
            "warnings": [],
        }
