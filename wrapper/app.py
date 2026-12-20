"""Standard registry-validation API in front of the third-party provider."""

import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime
from decimal import Decimal

import httpx
from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict

from common.envelope import SUCCESS_CODES, envelope

PROVIDER_URL = os.environ.get("PROVIDER_URL", "http://127.0.0.1:9000")
REG_RE = re.compile(r"^[0-9]{2}[A-Z]{4}[0-9]{4}[A-Z]{2}[0-9]{3}$")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("wrapper")

app = FastAPI(title="Registry validation API")
http = httpx.Client(timeout=3.5)
ATTEMPT_TIMEOUT = 3.5  # one provider call
TOTAL_BUDGET = 11.0  # whole request, retries included
MAX_ATTEMPTS = 3
BACKOFF = 0.3  # seconds, doubled each retry
BREAKER_THRESHOLD = 3  # consecutive unavailable requests before we stop calling the provider
BREAKER_COOLDOWN = 30.0
now, sleep = time.monotonic, time.sleep  # indirection so tests can drive the clock
_breaker = {"fails": 0, "opened_at": None, "probing": False}
PRICE = Decimal("6.00")
_lock = threading.Lock()
_ledger: list[dict] = []  # shortcut: in memory and unbounded; move to a database before real traffic
_done: dict = {}  # (org, submission id) -> (body fingerprint, result); successes only. shortcut: in memory, unbounded and per process; use a shared store with a TTL before running several workers
_inflight: dict = {}  # (org, submission id) -> (fingerprint, Event)


class ValidateRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    registration_number: str
    purpose: str | None = None


class Fail(Exception):
    def __init__(self, error_code: str, message: str):
        self.error_code, self.message = error_code, message


def bad_request(message: str):
    return envelope("MALFORMED_REQUEST", message, billed=False)


@app.exception_handler(RequestValidationError)
def on_invalid(_request: Request, _exc: RequestValidationError):
    # Never echo the input back: it may hold a registration number.
    return bad_request("Request body is missing, not valid JSON, or has invalid fields.")


def mask(reg: str) -> str:
    return reg[:2] + "*" * 10 + reg[-3:]


def parse_date(entity: dict) -> str:
    """The provider returns two entity shapes (DD/MM/YYYY and YYYY-MM-DD); we always return YYYY-MM-DD."""
    try:
        if "IncorpDate" in entity:
            return datetime.strptime(entity["IncorpDate"], "%d/%m/%Y").date().isoformat()
        return datetime.strptime(entity["incorp_date"], "%Y-%m-%d").date().isoformat()
    except (KeyError, TypeError, ValueError):
        raise Fail("REGISTRY_FAILURE", "The registry returned an unusable answer.") from None


def parse_provider(body) -> dict | None:
    """Provider JSON -> our data dict, None for no match. Raises Fail."""
    unusable = Fail("REGISTRY_FAILURE", "The registry returned an unusable answer.")
    if not isinstance(body, dict):
        raise unusable
    state = body.get("state")
    if state == "FAILED":
        code = body.get("code")
        if code == "E117":
            raise Fail("MALFORMED_REQUEST", "The registration number was not accepted.")
        if code == "E388":
            raise Fail("REGISTRY_THROTTLED", "Too many requests. Please slow down and retry later.")
        raise Fail("REGISTRY_FAILURE", "The registry lookup could not be completed.")
    if state != "DONE":
        raise unusable
    entity = body.get("entity")
    if entity is None:
        return None
    if not isinstance(entity, dict):
        raise unusable
    name = entity.get("EntityName", entity.get("entity_name"))
    status = entity.get("EntityStatus", entity.get("entity_status"))
    if not (isinstance(name, str) and name and isinstance(status, str) and status):
        raise unusable
    return {"entity_name": name, "incorporated_on": parse_date(entity), "entity_status": status}


def attempts_exhausted(code: str, message: str) -> Fail:
    """Record that the provider looks unavailable (feeds the breaker) and build the error to return."""
    breaker_record(ok=False)
    return Fail(code, message)


def _lookup(reg: str) -> dict | None:
    """Call the provider with retries. Retry only what cannot bill anyone twice:
    connection failures, provider 5xx and truncated JSON, always under the same X-Call-Id so the provider
    returns its first answer instead of billing again. Never retry a timeout (the provider may have
    served and billed the lookup), a throttle (it bills those), or a definite answer."""
    if not breaker_allows():
        raise Fail("REGISTRY_DOWN", "The registry is unavailable right now. Please retry in a minute.")
    # One X-Call-Id per request, not per customer id: the provider's keys are shared by all our customers
    # and it replays failures too, so a derived key could leak or freeze an answer.
    headers = {"X-Call-Id": str(uuid.uuid4())}
    deadline = now() + TOTAL_BUDGET
    last = Fail("REGISTRY_FAILURE", "The registry could not be reached.")
    for attempt in range(MAX_ATTEMPTS):
        remaining = deadline - now()
        if remaining <= 0:
            break
        try:
            resp = http.post(f"{PROVIDER_URL}/api/v3/entity/fetch", json={"brn": reg}, headers=headers,
                             timeout=min(ATTEMPT_TIMEOUT, remaining))
        except httpx.TimeoutException:
            raise attempts_exhausted("REGISTRY_TIMEOUT", "The registry did not answer in time.") from None
        except httpx.ConnectError:
            last = Fail("REGISTRY_FAILURE", "The registry could not be reached.")
        except httpx.HTTPError:
            raise attempts_exhausted("REGISTRY_FAILURE", "The registry could not be reached.") from None
        else:
            if resp.status_code >= 500:
                last = Fail("REGISTRY_FAILURE", "The registry lookup could not be completed.")
            else:
                try:
                    body = resp.json() if resp.status_code == 200 else None
                except ValueError:
                    last = Fail("REGISTRY_FAILURE", "The registry returned an unusable answer.")
                else:
                    breaker_record(ok=True)  # it answered, even if the answer is "no"
                    if resp.status_code == 429:
                        raise Fail("REGISTRY_THROTTLED", "Too many requests. Please slow down and retry later.")
                    if resp.status_code != 200:
                        raise Fail("REGISTRY_FAILURE", "The registry lookup could not be completed.")
                    return parse_provider(body)
        if attempt < MAX_ATTEMPTS - 1:
            sleep(min(BACKOFF * 2 ** attempt, max(deadline - now(), 0)))
    if now() >= deadline:
        raise attempts_exhausted("REGISTRY_TIMEOUT", "The registry did not answer in time.")
    raise attempts_exhausted(last.error_code, last.message)


def lookup(reg: str) -> dict | None:
    try:
        return _lookup(reg)
    except Fail:
        raise
    except Exception:
        breaker_record(ok=False)  # a crash must not leave a half-open probe pending forever
        raise


def breaker_allows() -> bool:
    with _lock:
        if _breaker["opened_at"] is None:
            return True
        if now() - _breaker["opened_at"] < BREAKER_COOLDOWN or _breaker["probing"]:
            return False
        _breaker["probing"] = True  # cooldown over: let exactly one request probe the provider
        return True


def breaker_record(ok: bool) -> None:
    with _lock:
        _breaker["probing"] = False
        if ok:
            _breaker.update(fails=0, opened_at=None)
        else:
            _breaker["fails"] += 1
            if _breaker["fails"] >= BREAKER_THRESHOLD:
                _breaker["opened_at"] = now()


def run_lookup(org: str, submission_id: str | None, reg: str):
    """One real attempt: call the provider, charge if billable. Returns (error_code, message, data)."""
    started = time.monotonic()
    try:
        entity = lookup(reg)
        if entity is None:
            result = ("NO_MATCH", "No company matches this registration number.", None)
        else:
            result = (None, "Company found.", {"registration_number_masked": mask(reg), **entity})
    except Fail as fail:
        result = (fail.error_code, fail.message, None)
    log.info("validate org=%s submission_id=%s reg=%s error_code=%s elapsed_ms=%d",
             org, submission_id, mask(reg), result[0], (time.monotonic() - started) * 1000)
    if result[0] in SUCCESS_CODES:
        with _lock:
            _ledger.append({"org_id": org, "submission_id": submission_id, "error_code": result[0], "amount": PRICE})
    return result


def claim(key: tuple, fingerprint: str):
    """Returns ("done", result) | ("conflict", None) | ("owner", event). Waits while another request is in flight."""
    while True:
        with _lock:
            if key in _done:
                fp, result = _done[key]
                return ("done", result) if fp == fingerprint else ("conflict", None)
            if key not in _inflight:
                _inflight[key] = (fingerprint, threading.Event())
                return "owner", _inflight[key][1]
            fp, event = _inflight[key]
            if fp != fingerprint:
                return "conflict", None
        event.wait()  # first request finished: loop to replay it, or to retry afresh if it errored


@app.post("/v1/validate")
def validate(body: ValidateRequest, x_org_id: str | None = Header(None),
             x_submission_id: str | None = Header(None)):
    org = (x_org_id or "").strip()
    if not org:
        return bad_request("The X-Org-Id header is required.")
    reg = body.registration_number.strip().upper()
    if not REG_RE.match(reg):
        return bad_request("registration_number must be 15 characters: 2 digits, 4 letters, 4 digits, 2 letters, 3 digits.")
    sub = (x_submission_id or "").strip() or None
    if sub is None:
        return envelope(*run_lookup(org, None, reg))

    key = (org, sub)
    fingerprint = json.dumps({**body.model_dump(), "registration_number": reg}, sort_keys=True, default=str)
    state, value = claim(key, fingerprint)
    if state == "conflict":
        return envelope("SUBMISSION_CONFLICT", "This X-Submission-Id was already used with a different request body.",
                        billed=False)
    if state == "done":
        error_code, message, data = value
        log.info("replay org=%s submission_id=%s reg=%s", org, sub, mask(reg))
        return envelope(error_code, message, data, billed=False, replayed=True)
    try:
        result = run_lookup(org, sub, reg)
        if result[0] in SUCCESS_CODES:
            with _lock:
                _done[key] = (fingerprint, result)
    finally:
        with _lock:
            del _inflight[key]
        value.set()
    return envelope(*result)




@app.get("/v1/billing")
def billing(x_org_id: str | None = Header(None)):
    org = (x_org_id or "").strip()
    if not org:
        return bad_request("The X-Org-Id header is required.")
    with _lock:
        rows = [r for r in _ledger if r["org_id"] == org]
    return {"org_id": org, "currency": "INR", "total": f"{sum((r['amount'] for r in rows), Decimal('0')):.2f}",
            "charges": [{"submission_id": r["submission_id"], "error_code": r["error_code"],
                         "amount": f"{r['amount']:.2f}"} for r in rows]}
