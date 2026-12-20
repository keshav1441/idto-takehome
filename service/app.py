"""Current production integration (v2): POST /screen, one charge per registry check."""

import logging
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime

import httpx
from fastapi import FastAPI, Header
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel

from common.envelope import SUCCESS_CODES, envelope

PROVIDER_URL = os.environ.get("PROVIDER_URL", "http://127.0.0.1:9000")
PRICE_PER_CHECK = 6.00

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("regcheck")

app = FastAPI(title="Registry check service v2")
PROVIDER_TIMEOUT = 3.5  # the provider normally answers in under 1 s; 45 s kept a stuck request open for nearly a minute
http = httpx.Client(timeout=PROVIDER_TIMEOUT)
LEDGER: list[dict] = []
REG_RE = re.compile(r"^[0-9]{2}[A-Z]{4}[0-9]{4}[A-Z]{2}[0-9]{3}$")
_lock = threading.Lock()
_done: dict = {}  # (org, submission id) -> (fingerprint, result); successes only
_inflight: dict = {}  # (org, submission id) -> (fingerprint, Event)


class Unusable(Exception):
    """The provider answered 200 DONE but not in a shape we can read."""


def read_entity(entity) -> dict:
    """The provider sends two shapes: PascalCase with DD/MM/YYYY, and snake_case with YYYY-MM-DD (LLPs)."""
    try:
        name = entity.get("EntityName", entity.get("entity_name"))
        status = entity.get("EntityStatus", entity.get("entity_status"))
        if "IncorpDate" in entity:
            date = entity["IncorpDate"]
            datetime.strptime(date, "%d/%m/%Y")
        else:
            date = datetime.strptime(entity["incorp_date"], "%Y-%m-%d").strftime("%d/%m/%Y")
    except (AttributeError, KeyError, TypeError, ValueError):
        raise Unusable from None
    if not (isinstance(name, str) and name and isinstance(status, str) and status):
        raise Unusable
    return {"entity_name": name, "incorporated_on": date, "entity_status": status}


class CheckRequest(BaseModel):
    registration_number: str
    director_name: str | None = None


def book_charge(org_id: str, submission_id: str | None) -> None:
    LEDGER.append({"org_id": org_id, "submission_id": submission_id, "amount": PRICE_PER_CHECK})
    log.info("charge_booked org=%s submission_id=%s amount=%.2f", org_id, submission_id, PRICE_PER_CHECK)


def outcome(resp: httpx.Response) -> tuple[str | None, str, dict | None]:
    """Provider answer -> (error_code, message, data). Only found and NO_MATCH are billable."""
    if resp.status_code == 429:
        return "REGISTRY_THROTTLED", "Too many requests. Please slow down and retry later.", None
    failure = ("REGISTRY_FAILURE", "The registry lookup could not be completed.", None)
    if resp.status_code != 200:
        return failure
    try:
        body = resp.json()
        state = body.get("state")
        if state == "FAILED":
            code = body.get("code")
            if code == "E117":
                return "MALFORMED_REQUEST", "The registration number was not accepted.", None
            if code == "E388":
                return "REGISTRY_THROTTLED", "Too many requests. Please slow down and retry later.", None
            return failure
        if state != "DONE":
            return failure
        entity = body.get("entity")
        if entity is None:
            return "NO_MATCH", "No company matches this registration number.", None
        return None, "Company found.", read_entity(entity)
    except (ValueError, AttributeError, Unusable):
        return failure


def claim(key: tuple, fingerprint: str):
    """("done", result) | ("conflict", None) | ("owner", event). Waits while another request is in flight."""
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
        event.wait()  # first request finished: replay it, or retry afresh if it errored


def run_check(org: str, submission_id: str | None, req: CheckRequest, reg: str):
    log.info("request received org=%s submission_id=%s registration_number=%s director_name=%s",
             org, submission_id, req.registration_number, req.director_name)
    started = time.monotonic()
    # Fresh X-Call-Id per request: the provider's keys are shared across all our customers.
    try:
        resp = http.post(f"{PROVIDER_URL}/api/v3/entity/fetch", json={"brn": reg},
                         headers={"X-Call-Id": str(uuid.uuid4())}, timeout=PROVIDER_TIMEOUT)
    except httpx.TimeoutException:
        log.warning("source_timeout org=%s submission_id=%s", org, submission_id)
        return "REGISTRY_TIMEOUT", "The registry did not answer in time.", None
    except httpx.HTTPError:
        log.warning("source_unreachable org=%s submission_id=%s", org, submission_id)
        return "REGISTRY_FAILURE", "The registry could not be reached.", None
    log.info("source_reply http=%s elapsed_ms=%d body=%s",
             resp.status_code, (time.monotonic() - started) * 1000, resp.text)
    error_code, message, data = outcome(resp)
    if data:
        data = {"registration_number": reg, **data}
    if error_code in SUCCESS_CODES:
        book_charge(org, submission_id)
    return error_code, message, data


@app.exception_handler(RequestValidationError)
def on_invalid(_request, _exc):
    return envelope("MALFORMED_REQUEST", "Request body is missing, not valid JSON, or has invalid fields.", billed=False)


@app.post("/screen")
def check(req: CheckRequest, x_org_id: str | None = Header(None), x_submission_id: str | None = Header(None)):
    org = (x_org_id or "").strip()
    if not org:
        return envelope("MALFORMED_REQUEST", "The X-Org-Id header is required.", billed=False)
    reg = req.registration_number.strip().upper()  # normalised once; everything below uses this
    if not REG_RE.match(reg):
        return envelope("MALFORMED_REQUEST", "registration_number must be 15 characters: 2 digits, 4 letters, "
                        "4 digits, 2 letters, 3 digits.", billed=False)
    sub = (x_submission_id or "").strip() or None
    if sub is None:
        return envelope(*run_check(org, None, req, reg))
    key, fingerprint = (org, sub), json.dumps([reg, req.director_name])
    state, value = claim(key, fingerprint)
    if state == "conflict":
        return envelope("SUBMISSION_CONFLICT", "This X-Submission-Id was already used with a different request body.",
                        billed=False)
    if state == "done":
        return envelope(*value, billed=False, replayed=True)
    try:
        result = run_check(org, sub, req, reg)
        if result[0] in SUCCESS_CODES:
            with _lock:
                _done[key] = (fingerprint, result)
    finally:
        with _lock:
            del _inflight[key]
        value.set()
    return envelope(*result)


@app.get("/charge-log")
def charges(x_org_id: str = Header(...)):
    return [row for row in LEDGER if row["org_id"] == x_org_id]
