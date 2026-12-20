"""Part 4: timeouts, retry policy, total budget and circuit breaker. Uses a fake clock and httpx.MockTransport."""

import sys

import httpx
import pytest

from tests.helpers import assert_envelope

H = {"X-Org-Id": "org_demo"}
DONE = {"state": "DONE", "entity": {"EntityName": "QUORVIN TEXTILES PRIVATE LIMITED", "IncorpDate": "17/03/2014",
                                    "EntityStatus": "LIVE"}}


@pytest.fixture
def rel(wrapper, monkeypatch):
    mod = sys.modules["wrapper.app"]
    clock = {"t": 0.0}
    monkeypatch.setattr(mod, "now", lambda: clock["t"])
    monkeypatch.setattr(mod, "sleep", lambda s: clock.update(t=clock["t"] + s))
    calls = []

    def install(handler):
        def wrapped(request):
            calls.append({"call_id": request.headers.get("x-call-id"), "timeout": request.extensions["timeout"]["read"]})
            return handler(request, clock)
        monkeypatch.setattr(mod, "http", httpx.Client(transport=httpx.MockTransport(wrapped)))

    return wrapper, install, calls, clock


def validate(client, **headers):
    return client.post("/v1/validate", json={"registration_number": "27BRKN2014PC481"}, headers={**H, **headers})


def test_5xx_is_retried_under_one_call_id_and_charged_once(rel):
    client, install, calls, _ = rel
    answers = iter([httpx.Response(502), httpx.Response(503), httpx.Response(200, json=DONE)])
    install(lambda request, clock: next(answers))
    assert_envelope(validate(client), http_status=200, error_code=None, billed=True)
    assert len(calls) == 3 and len({c["call_id"] for c in calls}) == 1
    assert client.get("/v1/billing", headers=H).json()["total"] == "6.00"


def test_truncated_json_is_retried_with_same_call_id(rel):
    client, install, calls, _ = rel
    answers = iter([httpx.Response(200, content=b'{"state": "DONE", "ent'), httpx.Response(200, json=DONE)])
    install(lambda request, clock: next(answers))
    assert_envelope(validate(client), http_status=200, error_code=None, billed=True)
    assert len(calls) == 2 and calls[0]["call_id"] == calls[1]["call_id"]


def test_gives_up_after_three_attempts(rel):
    client, install, calls, _ = rel
    install(lambda request, clock: httpx.Response(503))
    assert_envelope(validate(client), http_status=502, error_code="REGISTRY_FAILURE", billed=False)
    assert len(calls) == 3


def test_timeout_is_not_retried(rel):
    client, install, calls, _ = rel

    def stall(request, clock):
        raise httpx.ReadTimeout("slow", request=request)

    install(stall)
    assert_envelope(validate(client), http_status=504, error_code="REGISTRY_TIMEOUT", billed=False)
    assert len(calls) == 1 and calls[0]["timeout"] == 3.5
    assert client.get("/v1/billing", headers=H).json()["charges"] == []


@pytest.mark.parametrize("response,status,code", [
    (httpx.Response(429, json={"state": "FAILED", "code": "E388"}, headers={"Retry-After": "3"}), 429, "REGISTRY_THROTTLED"),
    (httpx.Response(200, json={"state": "FAILED", "code": "E214", "note": "x"}), 502, "REGISTRY_FAILURE"),
    (httpx.Response(200, json={"state": "FAILED", "code": "E117", "note": "x"}), 400, "MALFORMED_REQUEST"),
])
def test_definite_answers_are_never_retried(rel, response, status, code):
    client, install, calls, _ = rel
    install(lambda request, clock: response)
    assert_envelope(validate(client), http_status=status, error_code=code, billed=False)
    assert len(calls) == 1


def test_total_budget_caps_the_request(rel):
    client, install, calls, clock = rel

    def slow_5xx(request, clock):
        clock["t"] += 5  # each attempt burns 5s before failing
        return httpx.Response(503)

    install(slow_5xx)
    response = validate(client)
    assert response.json()["error_code"] in ("REGISTRY_TIMEOUT", "REGISTRY_FAILURE")
    assert clock["t"] <= 11 + 5  # never starts an attempt past the budget
    assert all(c["timeout"] <= 3.5 for c in calls)
    assert calls[-1]["timeout"] < 3.5 or len(calls) < 3  # last attempt is trimmed to what is left


def test_breaker_opens_then_fails_fast_then_recovers(rel):
    client, install, calls, clock = rel
    state = {"up": False}
    install(lambda request, clock: httpx.Response(200, json=DONE) if state["up"] else httpx.Response(503))
    for _ in range(3):
        assert validate(client).json()["error_code"] == "REGISTRY_FAILURE"
    before = len(calls)
    down = assert_envelope(validate(client), http_status=503, error_code="REGISTRY_DOWN", billed=False)
    assert "retry" in down["message"].lower() and len(calls) == before  # no provider call
    clock["t"] += 31
    state["up"] = True
    assert_envelope(validate(client), http_status=200, error_code=None, billed=True)  # probe succeeds, breaker closes
    assert_envelope(validate(client, **{"X-Submission-Id": "again"}), http_status=200, error_code=None, billed=True)


def test_failed_probe_reopens_breaker(rel):
    client, install, calls, clock = rel
    install(lambda request, clock: httpx.Response(503))
    for _ in range(3):
        validate(client)
    clock["t"] += 31
    assert validate(client).json()["error_code"] == "REGISTRY_FAILURE"  # the one probe, fails
    n = len(calls)
    assert validate(client).json()["error_code"] == "REGISTRY_DOWN" and len(calls) == n


def test_throttle_and_definite_failures_do_not_open_breaker(rel):
    client, install, calls, _ = rel
    install(lambda request, clock: httpx.Response(200, json={"state": "FAILED", "code": "E214"}))
    for _ in range(6):
        assert validate(client).json()["error_code"] == "REGISTRY_FAILURE"
    assert len(calls) == 6


def test_probe_that_crashes_does_not_wedge_the_breaker(rel):
    client, install, calls, clock = rel
    mode = {"m": "down"}

    def handler(request, clock):
        if mode["m"] == "crash":
            raise RuntimeError("unexpected bug in the transport")
        return httpx.Response(503) if mode["m"] == "down" else httpx.Response(200, json=DONE)

    install(handler)
    for _ in range(3):
        validate(client)
    clock["t"] += 31
    mode["m"] = "crash"
    assert validate(client).status_code == 500  # the probe dies without an answer
    clock["t"] += 31
    mode["m"] = "up"
    assert_envelope(validate(client), http_status=200, error_code=None, billed=True)  # not stuck on REGISTRY_DOWN
