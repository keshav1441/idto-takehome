"""One regression test per root cause in docs/RCA.md. Run against the original with
SERVICE_APP=service.app_original pytest tests/test_service_regression.py"""

H = {"X-Org-Id": "org_demo", "X-Submission-Id": "SUB-1"}
PC, LL = "27BRKN2014PC481", "33DNBR2017LL219"


def screen(service, reg=PC, headers=H, **extra):
    return service.post("/screen", json={"registration_number": reg, **extra}, headers=headers)


# Cause 2: the provider's LLP payload shape
def test_llp_answer_is_read(service):
    response = screen(service, LL)
    assert response.status_code == 200, response.text
    assert response.json()["data"] == {"registration_number": LL, "entity_name": "QUORVIN TEXTILES LLP",
                                       "incorporated_on": "17/03/2017", "entity_status": "LIVE"}


def test_unreadable_answer_is_a_502_not_a_crash(service, provider, monkeypatch):
    monkeypatch.setattr(provider, "post", lambda *a, **k: type("R", (), {
        "status_code": 200, "text": "{}", "json": lambda self: {"state": "DONE", "entity": {"x": 1}}})())
    response = screen(service)
    assert response.status_code == 502, response.text
    assert response.json()["error_code"] == "REGISTRY_FAILURE"


# Cause 3: we charged on crashes and on provider failures
def test_provider_failure_is_not_charged(service):
    response = screen(service, "24VRDL2019PC777")  # provider answers FAILED E214
    assert response.status_code == 502
    assert response.json()["billed"] is False
    assert service.get("/charge-log", headers=H).json() == []


def test_unreadable_answer_is_not_charged(service, provider, monkeypatch):
    monkeypatch.setattr(provider, "post", lambda *a, **k: type("R", (), {
        "status_code": 200, "text": "{}", "json": lambda self: {"state": "DONE", "entity": {"x": 1}}})())
    screen(service)
    assert service.get("/charge-log", headers=H).json() == []


def test_charge_log_matches_billed_flag(service):
    assert screen(service).json()["billed"] is True
    assert screen(service, "27BRKN2014PC310", headers={**H, "X-Submission-Id": "SUB-2"}).json()["error_code"] == "NO_MATCH"
    assert [row["amount"] for row in service.get("/charge-log", headers=H).json()] == [6.0, 6.0]


def test_provider_errors_map_to_envelope_codes(service, provider):
    assert screen(service, "00BRKN2014PC481").status_code == 400
    provider.post("/_mode/ratelimit")
    assert screen(service).json()["error_code"] == "REGISTRY_THROTTLED"
    provider.post("/_mode/outage")
    response = screen(service)
    assert (response.status_code, response.json()["billed"]) == (502, False)
    assert service.get("/charge-log", headers=H).json() == []
