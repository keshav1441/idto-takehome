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


# Cause 4: X-Submission-Id was ignored, so every retry was a new lookup and a new charge
def test_retry_with_same_submission_id_is_free(service, provider):
    first = screen(service).json()
    for _ in range(4):
        retry = screen(service)
        assert retry.json()["billed"] is False and retry.json().get("replayed") is True
        assert retry.json()["data"] == first["data"]
    assert len(service.get("/charge-log", headers=H).json()) == 1
    assert provider.get("/_usage").json()["billable_calls"] == 1


def test_submission_id_with_other_body_conflicts(service):
    screen(service)
    assert screen(service, LL).status_code == 409


def test_submission_ids_are_per_org(service):
    screen(service)
    other = screen(service, headers={"X-Org-Id": "org_b", "X-Submission-Id": "SUB-1"})
    assert other.json()["billed"] is True and not other.json().get("replayed")


def test_registration_number_is_normalised_once(service):
    response = screen(service, "  27brkn2014pc481 ")
    assert response.status_code == 200, response.text
    assert response.json()["data"]["registration_number"] == PC


def test_bad_requests_are_400_envelopes(service):
    assert screen(service, "bad").json()["error_code"] == "MALFORMED_REQUEST"
    assert screen(service, headers={}).status_code == 400
    assert service.post("/screen", content=b"nope", headers=H).status_code == 400


def test_duplicate_while_first_is_in_flight_waits_and_replays(service, provider, monkeypatch):
    import threading
    import time

    real_post, gate = provider.post, threading.Event()

    def slow_post(*args, **kwargs):
        gate.wait(2)
        return real_post(*args, **kwargs)

    monkeypatch.setattr(provider, "post", slow_post)
    out = []
    threads = [threading.Thread(target=lambda: out.append(screen(service).json())) for _ in range(2)]
    threads[0].start()
    time.sleep(0.2)
    threads[1].start()
    time.sleep(0.2)
    gate.set()
    for t in threads:
        t.join()
    assert sorted(bool(r.get("replayed")) for r in out) == [False, True]
    assert len(service.get("/charge-log", headers=H).json()) == 1
    assert provider.get("/_usage").json()["billable_calls"] == 1


# Cause 1: a provider that stalls or is unreachable crashed or hung us instead of a clean, unbilled error
def test_provider_timeout_is_a_504_and_not_charged(service, provider, monkeypatch):
    import httpx

    def stall(*args, **kwargs):
        raise httpx.ReadTimeout("stalled")

    monkeypatch.setattr(provider, "post", stall)
    response = screen(service)
    assert (response.status_code, response.json()["error_code"], response.json()["billed"]) == (504, "REGISTRY_TIMEOUT", False)
    assert service.get("/charge-log", headers=H).json() == []


def test_provider_unreachable_is_a_502(service, provider, monkeypatch):
    import httpx

    def refuse(*args, **kwargs):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(provider, "post", refuse)
    assert screen(service).status_code == 502


# Cause 5: logs held full registration numbers, director names and raw provider bodies
def test_logs_hold_no_personal_data(service, caplog):
    caplog.set_level("INFO")
    screen(service, director_name="OMKAR VELANKAR")
    assert PC not in caplog.text and "OMKAR" not in caplog.text and "QUORVIN" not in caplog.text
