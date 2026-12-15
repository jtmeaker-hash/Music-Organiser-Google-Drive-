"""Serper Google Search transport adapter (v2.2.10 candidate).

Contract verified against the public Serper API documentation / playground observations
(December 2026):

* ``POST https://google.serper.dev/search``
* JSON body: one query object ``{"q": "...", "gl": "us", "hl": "en", "num": 10}`` or an
  array of query objects for a batch. The owner pilot defaults to single-query requests
  (``batch_size=1``) until batching is independently validated.
* Authentication header: ``X-API-KEY: <key>``. The key is never placed in the URL, logs,
  cache keys or reports.
* A successful response carries ``searchParameters`` (echo of the parsed query), ``organic``
  and ``credits`` (credits charged for that individual query). Batch calls return an array
  of result objects; a failed item can be HTTP 200 with an ``error``-style object, so each
  item is validated independently.
* Errors: 400 malformed body, 401/403 invalid key, 429 rate/credit limit, 5xx server error.
  Credits are deducted on successful responses; a timed-out or dropped request may still have
  been billed, so those are tracked separately as uncertain charges.

Serper is a **transport**, not an independent metadata authority. This module only retrieves
and validates transport responses. Source-aware extraction lives in
``musicvault.core.serper_extract``.
"""
from __future__ import annotations

import json
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import __version__
from ..config import redact_secrets
from .base import BaseProvider, ProviderCallOutcome, ProviderStatus

SERPER_SEARCH_URL = "https://google.serper.dev/search"
SERPER_VERSION = "v2.2.10_serper_transport"
DEFAULT_GL = "us"
DEFAULT_HL = "en"
DEFAULT_NUM = 10
DEFAULT_BATCH_SIZE = 1
MAX_BATCH_SIZE = 100
DEFAULT_TIMEOUT_SECONDS = 20.0
MAX_RESPONSE_BYTES = 2_000_000


@dataclass
class SerperCreditBudget:
    """Run-level credit accounting.

    Reported credits, local estimates and uncertain (possibly billed) charges are tracked
    separately. A reservation conservatively debits the cap for in-flight requests before
    they are sent; a reservation is settled when the response arrives.
    """

    max_credits: int = 25
    reserved: int = 0
    reported_credits: int = 0
    estimated_credits: int = 0
    uncertain_credits: int = 0
    queries_planned: int = 0
    queries_sent: int = 0
    stopped_reason: str = ""

    def committed_credits(self) -> int:
        return (
            int(self.reported_credits)
            + int(self.estimated_credits)
            + int(self.uncertain_credits)
            + int(self.reserved)
        )

    def remaining_for_new_work(self) -> int:
        return max(0, int(self.max_credits) - self.committed_credits())

    def can_reserve(self, count: int) -> bool:
        return count >= 0 and (self.committed_credits() + int(count)) <= int(self.max_credits)

    def reserve(self, count: int) -> bool:
        if count <= 0:
            return True
        if not self.can_reserve(count):
            self.stopped_reason = self.stopped_reason or "credit_cap_reached"
            return False
        self.reserved += int(count)
        self.queries_sent += int(count)
        return True

    def settle_reported(self, count: int, reserved_count: int) -> None:
        self.reported_credits += max(0, int(count))
        self.reserved = max(0, int(self.reserved) - max(0, int(reserved_count)))

    def settle_estimated(self, count: int, reserved_count: int) -> None:
        self.estimated_credits += max(0, int(count))
        self.reserved = max(0, int(self.reserved) - max(0, int(reserved_count)))

    def settle_uncertain(self, count: int, reserved_count: int = 0) -> None:
        self.uncertain_credits += max(0, int(count))
        self.reserved = max(0, int(self.reserved) - max(0, int(reserved_count)))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "max_credits": int(self.max_credits),
            "reserved": int(self.reserved),
            "reported_credits": int(self.reported_credits),
            "estimated_credits": int(self.estimated_credits),
            "uncertain_credits": int(self.uncertain_credits),
            "queries_planned": int(self.queries_planned),
            "queries_sent": int(self.queries_sent),
            "remaining_budget_estimate": self.remaining_for_new_work(),
            "stopped_reason": self.stopped_reason,
            "account_balance_exposed_by_api": False,
            "note": (
                "Reported credits come from successful response credits fields. Estimated credits "
                "are successful responses without a credits field. Uncertain charges are timed-out, "
                "dropped or 5xx requests that may have been billed. No remaining account balance is "
                "invented because the verified API does not expose one."
            ),
        }


def resolve_serper_credential(config: Any = None, env: Optional[Mapping[str, str]] = None) -> Tuple[Optional[str], Dict[str, Any]]:
    """Resolve SERPER_API_KEY without ever returning the key in diagnostics/logs.

    Precedence: explicit ``env`` mapping (if given), then environment/config through the
    Config object. The diagnostic reports presence and source only. Never prints or hashes
    the key into a public report.
    """
    source = "missing"
    raw: Optional[str] = None
    if env is not None:
        value = env.get("SERPER_API_KEY")
        if value and str(value).strip():
            raw = str(value).strip()
            source = "env"
    if raw is None and config is not None:
        getter = getattr(config, "get", None)
        if callable(getter):
            value = getter("SERPER_API_KEY")
            if value and str(value).strip():
                raw = str(value).strip()
                source = "env" if str(value).strip() != str(getattr(config, "_data", {}).get("SERPER_API_KEY", "")).strip() else "config_file"
    if raw is None:
        import os

        value = os.environ.get("SERPER_API_KEY")
        if value and str(value).strip():
            raw = str(value).strip()
            source = "env"
    return raw, {"key_present": bool(raw), "source": source}


def _normalise_query_echo(value: Any) -> str:
    return " ".join(str(value or "").replace("\u00a0", " ").split()).casefold()


def _int_credits(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number < 0:
        return None
    return int(round(number))


class SerperClient(BaseProvider):
    """Bounded POST client for Serper with credit accounting, cache hooks and error handling."""

    ALLOWS_OPEN_PERSISTENT_CACHE = False
    DEFAULT_CACHE_TTL_SECONDS = 0

    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        max_credits: int = 25,
        contact: str = "",
        db: Optional[Any] = None,
        default_delay: float = 0.25,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        gl: str = DEFAULT_GL,
        hl: str = DEFAULT_HL,
        num: int = DEFAULT_NUM,
        max_retries: int = 2,
        http_transport: Optional[Callable[..., Any]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        clock_utc: Optional[Callable[[], datetime]] = None,
        clock_mono: Optional[Callable[[], float]] = None,
        credit_budget: Optional[SerperCreditBudget] = None,
    ) -> None:
        super().__init__(
            "SerperGoogleSearch",
            default_delay=default_delay,
            max_requests=max(1, int(max_credits) + 1),
            contact=contact,
            db=db,
            provider_terms_cleared=False,
            clock_utc=clock_utc,
            clock_mono=clock_mono,
            sleep_fn=sleep_fn,
        )
        self.api_key = (api_key or "").strip() or None
        self.register_secret(self.api_key, is_primary_credential=True)
        self.timeout = max(1.0, float(timeout))
        self.gl = (gl or DEFAULT_GL).strip().lower() or DEFAULT_GL
        self.hl = (hl or DEFAULT_HL).strip().lower() or DEFAULT_HL
        self.num = max(1, min(20, int(num or DEFAULT_NUM)))
        self.max_retries = max(0, min(4, int(max_retries)))
        self.http_transport = http_transport
        self.credit_budget = credit_budget or SerperCreditBudget(max_credits=max(1, int(max_credits)))
        self._sleep_fn = sleep_fn or time.sleep
        self._clock_utc = clock_utc or (lambda: datetime.now(timezone.utc))
        self._clock_mono = clock_mono or time.monotonic

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def _headers(self) -> Dict[str, str]:
        # Never log this mapping.
        return {
            "X-API-KEY": self.api_key or "",
            "Content-Type": "application/json",
            "User-Agent": f"MusicVault/{__version__}",
        }

    def _post(self, body: Any) -> Any:
        if self.http_transport is not None:
            return self.http_transport(SERPER_SEARCH_URL, self._headers(), body, self.timeout)
        return self.session.post(
            SERPER_SEARCH_URL,
            headers=self._headers(),
            data=json.dumps(body, ensure_ascii=False),
            timeout=self.timeout,
        )

    def _mark_auth_stop(self, http_status: int) -> None:
        self.hard_blocked = True
        self.hard_block_status = ProviderStatus.AUTH_ERROR
        self.hard_block_kind = "auth_error"
        self.hard_block_reason = f"HTTP {http_status} authentication/permission denied"
        self.stats["auth_errors"] += 1
        self._persist_operational_state(
            cooldown_until_utc="",
            last_status=ProviderStatus.AUTH_ERROR.value,
            last_http_status=http_status,
            error_kind="auth_error",
            reason=self.hard_block_reason,
        )

    def search_batch(
        self,
        queries: Sequence[Mapping[str, Any]],
        *,
        gl: Optional[str] = None,
        hl: Optional[str] = None,
        num: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Execute one bounded batch of queries.

        Each query mapping has an opaque ``key`` and ``q``. The returned dict has one entry per
        key with explicit status. Responses are associated by the echoed ``searchParameters.q``
        value, never by position alone. If the batch contract is not honoured by the server
        (a single object instead of an array, a missing item, a duplicate or mismatched query
        echo), the affected queries get an explicit error and are never accepted.
        """
        specs = [dict(item) for item in queries or [] if str(item.get("q") or "").strip()]
        result: Dict[str, Any] = {
            "provider": "Serper",
            "status": "ok",
            "http_status": None,
            "results": {},
            "reported_credits": 0,
            "estimated_credits": 0,
            "uncertain_credits": 0,
            "queries_sent": 0,
            "from_cache": False,
            "error": "",
            "error_kind": "",
            "stop_run": False,
        }
        if not specs:
            return result
        if len(specs) > MAX_BATCH_SIZE:
            result["status"] = "request_error"
            result["error"] = f"batch exceeds maximum supported size ({MAX_BATCH_SIZE})"
            result["error_kind"] = "batch_too_large"
            return result
        if not self.api_key:
            result["status"] = ProviderStatus.NOT_CONFIGURED.value
            result["error"] = "SERPER_API_KEY not configured"
            result["error_kind"] = "missing_credential"
            return result

        for item in specs:
            result["results"][str(item["key"])] = {
                "query": str(item["q"]),
                "status": "not_attempted",
                "response": None,
                "error": "",
                "error_kind": "",
                "http_status": None,
                "reported_credits": None,
                "estimated_credits": 0,
                "uncertain_credits": 0,
                "query_echo_verified": False,
            }

        if not self.credit_budget.reserve(len(specs)):
            result["status"] = ProviderStatus.BUDGET_EXHAUSTED.value
            result["error"] = "per-run credit cap reached before sending"
            result["error_kind"] = "credit_cap_reached"
            result["stop_run"] = True
            for item in specs:
                result["results"][str(item["key"])]["status"] = "quota_stop"
                result["results"][str(item["key"])]["error"] = "per-run credit cap reached"
            return result

        pre = self._precheck_unavailable()
        if pre is not None:
            self.credit_budget.reserved = max(0, self.credit_budget.reserved - len(specs))
            result["status"] = pre.status.value
            result["error"] = self._redact(pre.error)
            result["error_kind"] = pre.error_kind or pre.status.value
            result["stop_run"] = pre.hard_blocked or pre.status in (
                ProviderStatus.AUTH_ERROR,
                ProviderStatus.QUOTA_EXCEEDED,
                ProviderStatus.COOLDOWN_DEFERRED,
                ProviderStatus.BUDGET_EXHAUSTED,
            )
            for item in specs:
                result["results"][str(item["key"])]["status"] = pre.status.value
                result["results"][str(item["key"])]["error"] = self._redact(pre.error)
            return result

        g = (gl or self.gl or DEFAULT_GL).strip().lower()
        h = (hl or self.hl or DEFAULT_HL).strip().lower()
        n = max(1, min(20, int(num or self.num)))
        request_items = [{"q": str(item["q"]), "gl": g, "hl": h, "num": n} for item in specs]
        body: Any = request_items[0] if len(request_items) == 1 else request_items
        result["queries_sent"] = len(specs)
        result["requests_body_is_batch"] = len(specs) > 1

        last_error = ""
        last_kind = ""
        last_http: Optional[int] = None
        resp = None
        for attempt in range(self.max_retries + 1):
            if attempt > 0:
                pre = self._precheck_unavailable()
                if pre is not None:
                    last_error, last_kind = self._redact(pre.error), pre.error_kind or pre.status.value
                    break
            self._enforce_pacing_before_request()
            self.request_count += 1
            self.stats["calls"] += 1
            try:
                try:
                    resp = self._post(body)
                finally:
                    self._record_pacing_after_request()
            except Exception as exc:  # noqa: BLE001 - never expose a raw exception that may carry headers
                last_kind = "timeout" if "timeout" in type(exc).__name__.lower() else "network_error"
                last_error = self._redact(f"{type(exc).__name__}: {exc}")
                # A timed-out or dropped request may have been billed for every query in the
                # batch; charge uncertainty once when retries are exhausted (final section).
                if attempt < self.max_retries:
                    delay = self._transient_backoff(0.5, attempt)
                    if not self._sleep_bounded(delay):
                        break
                    continue
                break

            code = int(getattr(resp, "status_code", 0) or 0)
            last_http = code
            resp_headers = getattr(resp, "headers", {}) or {}
            text = str(getattr(resp, "text", "") or "")

            if code in (401, 403):
                self._mark_auth_stop(code)
                self.credit_budget.settle_uncertain(0, reserved_count=len(specs))
                result["status"] = ProviderStatus.AUTH_ERROR.value
                result["http_status"] = code
                result["error"] = f"HTTP {code} authentication/permission denied"
                result["error_kind"] = "auth_error"
                result["stop_run"] = True
                for item in specs:
                    entry = result["results"][str(item["key"])]
                    entry["status"] = "auth_error"
                    entry["error"] = result["error"]
                    entry["http_status"] = code
                return result

            if code == 402:
                self.hard_blocked = True
                self.hard_block_status = ProviderStatus.QUOTA_EXCEEDED
                self.hard_block_kind = "quota_exceeded"
                self.hard_block_reason = "HTTP 402 quota/payment required"
                self.stats["quota_exceeded"] += 1
                self._persist_operational_state(
                    cooldown_until_utc="",
                    last_status=ProviderStatus.QUOTA_EXCEEDED.value,
                    last_http_status=code,
                    error_kind="quota_exceeded",
                    reason=self.hard_block_reason,
                )
                self.credit_budget.settle_uncertain(0, reserved_count=len(specs))
                result["status"] = ProviderStatus.QUOTA_EXCEEDED.value
                result["http_status"] = code
                result["error"] = self.hard_block_reason
                result["error_kind"] = "quota_exceeded"
                result["stop_run"] = True
                for item in specs:
                    entry = result["results"][str(item["key"])]
                    entry["status"] = "quota_exceeded"
                    entry["error"] = result["error"]
                    entry["http_status"] = code
                return result

            if code == 429:
                self.stats["rate_limited"] += 1
                self.credit_budget.settle_uncertain(0, reserved_count=len(specs))
                result["status"] = ProviderStatus.RATE_LIMITED.value
                result["http_status"] = code
                retry_after = None
                try:
                    retry_after = resp_headers.get("Retry-After") if hasattr(resp_headers, "get") else None
                except Exception:
                    retry_after = None
                result["error"] = "HTTP 429 rate limit or credit limit reached"
                result["error_kind"] = "http_429_rate_limit"
                result["retry_after"] = retry_after
                result["stop_run"] = True
                for item in specs:
                    entry = result["results"][str(item["key"])]
                    entry["status"] = "rate_limited"
                    entry["error"] = result["error"]
                    entry["http_status"] = code
                return result

            if code == 400:
                self.stats["request_errors"] += 1
                self.credit_budget.settle_uncertain(0, reserved_count=len(specs))
                result["status"] = ProviderStatus.REQUEST_ERROR.value
                result["http_status"] = code
                result["error"] = "HTTP 400 request rejected (malformed query/body)"
                result["error_kind"] = "http_400_request_error"
                for item in specs:
                    entry = result["results"][str(item["key"])]
                    entry["status"] = "request_error"
                    entry["error"] = result["error"]
                    entry["http_status"] = code
                return result

            if code >= 500:
                self.stats["server_errors"] += 1
                last_kind = "server_error"
                last_error = f"HTTP {code} server error"
                if attempt < self.max_retries:
                    delay = self._transient_backoff(0.75, attempt)
                    if not self._sleep_bounded(delay):
                        break
                    continue
                break

            if code != 200:
                last_kind = "http_error"
                last_error = f"HTTP {code} unexpected response"
                self.credit_budget.settle_uncertain(len(specs), reserved_count=0)
                break

            # HTTP 200: parse and validate the body.
            try:
                parsed = json.loads(text) if isinstance(text, (str, bytes, bytearray)) else text
            except ValueError as exc:
                result["status"] = ProviderStatus.MALFORMED_JSON.value
                result["http_status"] = code
                result["error"] = self._redact(f"malformed JSON: {exc}")
                result["error_kind"] = "malformed_json"
                self.stats["malformed_json"] += 1
                self.credit_budget.settle_uncertain(len(specs), reserved_count=len(specs))
                for item in specs:
                    entry = result["results"][str(item["key"])]
                    entry["status"] = "malformed_json"
                    entry["error"] = result["error"]
                    entry["http_status"] = code
                return result

            return self._map_success_response(parsed, specs, code, result)

        # Exhausted retries or a non-200 failure.
        status = ProviderStatus.TIMEOUT if last_kind == "timeout" else (
            ProviderStatus.NETWORK_ERROR if last_kind == "network_error" else (
                ProviderStatus.SERVER_ERROR if last_kind == "server_error" else ProviderStatus.REQUEST_ERROR
            )
        )
        if status == ProviderStatus.TIMEOUT:
            self.stats["timeouts"] += 1
        elif status == ProviderStatus.NETWORK_ERROR:
            self.stats["network_errors"] += 1
        self.credit_budget.settle_uncertain(len(specs), reserved_count=len(specs))
        result["status"] = status.value
        result["http_status"] = last_http
        result["error"] = last_error or status.value
        result["error_kind"] = last_kind or status.value
        result["stop_run"] = False
        for item in specs:
            entry = result["results"][str(item["key"])]
            entry["status"] = status.value
            entry["error"] = result["error"]
            entry["http_status"] = last_http
            entry["uncertain_credits"] = 1
        result["uncertain_credits"] = len(specs)
        return result

    def _map_success_response(
        self,
        parsed: Any,
        specs: Sequence[Mapping[str, Any]],
        http_status: int,
        result: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Associate successful response items with the query whose echo they carry."""
        result["http_status"] = http_status
        is_batch = len(specs) > 1
        if is_batch and isinstance(parsed, dict):
            # The server returned one object for an array request. We cannot safely attribute
            # it to any particular query, so no query is accepted.
            result["status"] = ProviderStatus.MALFORMED_JSON.value
            result["error"] = "batch request returned a single object instead of an array"
            result["error_kind"] = "batch_contract_unverified"
            self.credit_budget.settle_uncertain(len(specs), reserved_count=len(specs))
            for item in specs:
                entry = result["results"][str(item["key"])]
                entry["status"] = "error"
                entry["error"] = result["error"]
                entry["error_kind"] = "batch_contract_unverified"
                entry["http_status"] = http_status
                entry["uncertain_credits"] = 1
            result["uncertain_credits"] = len(specs)
            return result

        if not is_batch and isinstance(parsed, list):
            # A single query should yield one object. If one item is returned, use it only if
            # its query echo matches; otherwise reject.
            if len(parsed) == 1 and isinstance(parsed[0], dict):
                parsed = parsed[0]
            else:
                result["status"] = ProviderStatus.MALFORMED_JSON.value
                result["error"] = "single query returned an unexpected array"
                result["error_kind"] = "malformed_response"
                self.credit_budget.settle_uncertain(len(specs), reserved_count=len(specs))
                for item in specs:
                    entry = result["results"][str(item["key"])]
                    entry["status"] = "malformed_json"
                    entry["error"] = result["error"]
                    entry["http_status"] = http_status
                return result

        if not is_batch:
            parsed_items: List[Any] = [parsed]
        else:
            if not isinstance(parsed, list):
                parsed_items = []
            else:
                parsed_items = list(parsed)

        # Build expected query lookup. Duplicate identical q strings are still distinct keys;
        # associate by order among equal-q specs while verifying the echo for every item.
        pending: Dict[str, List[Mapping[str, Any]]] = {}
        for item in specs:
            pending.setdefault(_normalise_query_echo(item["q"]), []).append(item)

        reported_total = 0
        estimated_total = 0
        uncertain_total = 0
        accepted_any = False
        matched_specs = 0

        # First pass: collect response items that carry a matching query echo. Items without a
        # verifiable echo are rejected, never associated by position.
        for idx, item in enumerate(parsed_items):
            entry_key: Optional[str] = None
            spec: Optional[Mapping[str, Any]] = None
            error = ""
            error_kind = ""
            if not isinstance(item, dict):
                # cannot attribute
                continue
            if item.get("error") or item.get("errors"):
                # Per-item error in a batch can still carry searchParameters.
                error = self._redact(str(item.get("error") or item.get("errors"))[:300])
                error_kind = "per_query_error"
            sp = item.get("searchParameters")
            q_echo = sp.get("q") if isinstance(sp, dict) else None
            if q_echo is None:
                # No query identity echo. Only accept a single-query request whose single item
                # has no contradicting echo? The brief forbids associating by position alone,
                # so reject.
                error = error or "response missing searchParameters.q echo"
                error_kind = error_kind or "query_identity_missing"
            else:
                norm_echo = _normalise_query_echo(q_echo)
                candidates_for_echo = pending.get(norm_echo) or []
                if candidates_for_echo:
                    spec = candidates_for_echo.pop(0)
                    entry_key = str(spec["key"])
                else:
                    error = error or "response query echo does not match any requested query"
                    error_kind = error_kind or "query_identity_mismatch"

            if spec is not None and entry_key is not None:
                entry = result["results"][entry_key]
                entry["http_status"] = http_status
                entry["query_echo_verified"] = True
                if error:
                    entry["status"] = "error"
                    entry["error"] = error
                    entry["error_kind"] = error_kind
                    entry["uncertain_credits"] = 1
                    uncertain_total += 1
                    continue
                credits = _int_credits(item.get("credits"))
                entry["response"] = item
                entry["status"] = "ok"
                entry["error"] = ""
                entry["error_kind"] = ""
                if credits is not None:
                    entry["reported_credits"] = credits
                    entry["estimated_credits"] = 0
                else:
                    entry["reported_credits"] = None
                    entry["estimated_credits"] = 1
                accepted_any = True
                matched_specs += 1

        # Any query that did not receive a matching successful response is explicit.
        reported_sum = 0
        estimated_sum = 0
        for item in specs:
            key = str(item["key"])
            entry = result["results"][key]
            if entry["status"] == "not_attempted":
                entry["status"] = "missing_response"
                entry["error"] = "no matching response item for this query"
                entry["error_kind"] = "missing_response"
                entry["http_status"] = http_status
                entry["uncertain_credits"] = 1
                uncertain_total += 1
            if entry["status"] == "ok":
                if entry["reported_credits"] is not None:
                    reported_sum += int(entry["reported_credits"])
                else:
                    estimated_sum += int(entry["estimated_credits"])

        result["reported_credits"] = reported_sum
        result["estimated_credits"] = estimated_sum
        result["uncertain_credits"] += uncertain_total
        # Settle the reserved credits: each query releases one reservation exactly once.
        estimated_entries = 0
        for item in specs:
            entry = result["results"][str(item["key"])]
            if entry.get("status") == "ok" and entry.get("reported_credits") is None:
                estimated_entries += 1
        reported_entries = max(0, matched_specs - estimated_entries)
        uncertain_entries = max(0, len(specs) - matched_specs)
        self.credit_budget.settle_reported(reported_sum, reported_entries)
        self.credit_budget.settle_estimated(estimated_sum, estimated_entries)
        self.credit_budget.settle_uncertain(uncertain_total, uncertain_entries)

        if not accepted_any:
            result["status"] = "error" if parsed_items else ProviderStatus.EMPTY.value
            if parsed_items:
                result["error_kind"] = result["error_kind"] or "no_valid_response_items"
                result["error"] = result["error"] or "no response item matched a requested query"
            else:
                result["error_kind"] = "empty_response"
                result["error"] = "empty response"
            # Return any per-query errors in result entries; ensure entries not ok.
        elif matched_specs < len(specs):
            # Partial success: overall status says partial but per-query entries carry truth.
            result["status"] = "partial"
        else:
            result["status"] = "ok"
        return result
