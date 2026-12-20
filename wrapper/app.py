"""Standard registry-validation API in front of the third-party provider."""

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
PRICE = Decimal("6.00")
_lock = threading.Lock()
_ledger: list[dict] = []  # shortcut: in memory and unbounded; move to a database before real traffic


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


def lookup(reg: str) -> dict | None:
    # A fresh X-Call-Id per request: the provider's keys are shared by all our customers
    # and it replays failures too, so a derived key could leak or freeze an answer.
    headers = {"X-Call-Id": str(uuid.uuid4())}
    try:
        resp = http.post(f"{PROVIDER_URL}/api/v3/entity/fetch", json={"brn": reg}, headers=headers)
    except httpx.TimeoutException:
        raise Fail("REGISTRY_TIMEOUT", "The registry did not answer in time.") from None
    except httpx.HTTPError:
        raise Fail("REGISTRY_FAILURE", "The registry could not be reached.") from None
    if resp.status_code == 429:
        raise Fail("REGISTRY_THROTTLED", "Too many requests. Please slow down and retry later.")
    if resp.status_code != 200:
        raise Fail("REGISTRY_FAILURE", "The registry lookup could not be completed.")
    try:
        body = resp.json()
    except ValueError:
        raise Fail("REGISTRY_FAILURE", "The registry returned an unusable answer.") from None
    return parse_provider(body)


@app.post("/v1/validate")
def validate(body: ValidateRequest, x_org_id: str | None = Header(None),
             x_submission_id: str | None = Header(None)):
    org = (x_org_id or "").strip()
    if not org:
        return bad_request("The X-Org-Id header is required.")
    reg = body.registration_number.strip().upper()
    if not REG_RE.match(reg):
        return bad_request("registration_number must be 15 characters: 2 digits, 4 letters, 4 digits, 2 letters, 3 digits.")

    started = time.monotonic()
    try:
        entity = lookup(reg)
        if entity is None:
            error_code, message, data = "NO_MATCH", "No company matches this registration number.", None
        else:
            error_code, message = None, "Company found."
            data = {"registration_number_masked": mask(reg), **entity}
    except Fail as fail:
        error_code, message, data = fail.error_code, fail.message, None
    log.info("validate org=%s reg=%s error_code=%s elapsed_ms=%d",
             org, mask(reg), error_code, (time.monotonic() - started) * 1000)
    billed = error_code in SUCCESS_CODES
    if billed:
        with _lock:
            _ledger.append({"org_id": org, "submission_id": (x_submission_id or "").strip() or None,
                            "error_code": error_code, "amount": PRICE})
    return envelope(error_code, message, data, billed=billed)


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
