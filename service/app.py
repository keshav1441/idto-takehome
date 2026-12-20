"""Current production integration (v2): POST /screen, one charge per registry check."""

import logging
import os
import time
from datetime import datetime

import httpx
from fastapi import FastAPI, Header
from pydantic import BaseModel

from common.envelope import SUCCESS_CODES, envelope

PROVIDER_URL = os.environ.get("PROVIDER_URL", "http://127.0.0.1:9000")
PRICE_PER_CHECK = 6.00

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("regcheck")

app = FastAPI(title="Registry check service v2")
http = httpx.Client(timeout=45)
LEDGER: list[dict] = []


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


@app.post("/screen")
def check(req: CheckRequest, x_org_id: str = Header(...), x_submission_id: str | None = Header(None)):
    log.info("request received org=%s submission_id=%s registration_number=%s director_name=%s",
             x_org_id, x_submission_id, req.registration_number, req.director_name)
    started = time.monotonic()
    resp = http.post(f"{PROVIDER_URL}/api/v3/entity/fetch", json={"brn": req.registration_number})
    log.info("source_reply http=%s elapsed_ms=%d body=%s",
             resp.status_code, (time.monotonic() - started) * 1000, resp.text)
    error_code, message, data = outcome(resp)
    if data:
        data = {"registration_number": req.registration_number, **data}
    if error_code in SUCCESS_CODES:
        book_charge(x_org_id, x_submission_id)
    return envelope(error_code, message, data)


@app.get("/charge-log")
def charges(x_org_id: str = Header(...)):
    return [row for row in LEDGER if row["org_id"] == x_org_id]
