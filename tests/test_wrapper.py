import pytest

from tests.helpers import assert_envelope

H = {"X-Org-Id": "org_demo"}
PC = "27BRKN2014PC481"
LL = "33DNBR2017LL219"


def post(wrapper, reg=PC, headers=H, **extra):
    return wrapper.post("/v1/validate", json={"registration_number": reg, **extra}, headers=headers)


def test_found_private_company(wrapper):
    body = assert_envelope(post(wrapper), http_status=200, error_code=None, billed=True)
    assert body["data"] == {"registration_number_masked": "27**********481",
                            "entity_name": "QUORVIN TEXTILES PRIVATE LIMITED",
                            "incorporated_on": "2014-03-17", "entity_status": "LIVE"}


def test_found_llp_uses_other_provider_shape(wrapper):
    body = assert_envelope(post(wrapper, LL), http_status=200, error_code=None, billed=True)
    assert body["data"]["entity_name"] == "QUORVIN TEXTILES LLP"
    assert body["data"]["incorporated_on"] == "2017-03-17"


def test_input_is_trimmed_and_uppercased(wrapper):
    body = assert_envelope(post(wrapper, "  27brkn2014pc481 "), http_status=200, error_code=None, billed=True)
    assert body["data"]["registration_number_masked"] == "27**********481"


def test_purpose_is_not_returned(wrapper):
    response = post(wrapper, purpose="vendor onboarding")
    assert "vendor onboarding" not in response.text


def test_no_match(wrapper):
    body = assert_envelope(post(wrapper, "27BRKN2014PC310"), http_status=200, error_code="NO_MATCH", billed=True)
    assert body["data"] is None


@pytest.mark.parametrize("reg", ["", "27BRKN2014PC48", "27BRKN2014PC4811", "XXBRKN2014PC481", "27BRK12014PC481"])
def test_bad_registration_number_never_reaches_provider(wrapper, provider, reg):
    assert_envelope(post(wrapper, reg), http_status=400, error_code="MALFORMED_REQUEST", billed=False)
    assert provider.get("/_usage").json()["billable_calls"] == 0


def test_missing_org_header(wrapper):
    assert_envelope(post(wrapper, headers={}), http_status=400, error_code="MALFORMED_REQUEST", billed=False)


@pytest.mark.parametrize("kwargs", [
    {"content": b"not json", "headers": {**H, "Content-Type": "application/json"}},
    {"content": b"", "headers": H},
    {"json": [1, 2], "headers": H},
    {"json": {"registration_number": 12345}, "headers": H},
    {"json": {"purpose": "x"}, "headers": H},
])
def test_bad_body(wrapper, kwargs):
    response = wrapper.post("/v1/validate", **kwargs)
    assert_envelope(response, http_status=400, error_code="MALFORMED_REQUEST", billed=False)


def test_provider_rejects_number(wrapper):
    assert_envelope(post(wrapper, "00BRKN2014PC481"), http_status=400, error_code="MALFORMED_REQUEST", billed=False)


def test_provider_cannot_serve_entity(wrapper):
    assert_envelope(post(wrapper, "27BRKN2014PC777"), http_status=502, error_code="REGISTRY_FAILURE", billed=False)


def test_throttled(wrapper, provider):
    provider.post("/_mode/ratelimit")
    assert_envelope(post(wrapper), http_status=429, error_code="REGISTRY_THROTTLED", billed=False)


@pytest.mark.parametrize("mode", ["outage", "malformed"])
def test_provider_failure(wrapper, provider, mode):
    provider.post(f"/_mode/{mode}")
    assert_envelope(post(wrapper), http_status=502, error_code="REGISTRY_FAILURE", billed=False)


def test_logs_hold_no_full_registration_number_or_provider_body(wrapper, caplog):
    caplog.set_level("INFO")
    post(wrapper)
    assert PC not in caplog.text and "QUORVIN" not in caplog.text and "27**********481" in caplog.text


def test_billing_stores_trimmed_or_null_submission_id(wrapper):
    post(wrapper, headers={**H, "X-Submission-Id": "  s-9 "})
    post(wrapper, headers={**H, "X-Submission-Id": "   "})
    ids = [c["submission_id"] for c in wrapper.get("/v1/billing", headers=H).json()["charges"]]
    assert ids == ["s-9", None]


def test_billing_lists_only_billed_checks_per_org(wrapper):
    post(wrapper, headers={**H, "X-Submission-Id": "s-1"})
    post(wrapper, "27BRKN2014PC310")
    post(wrapper, "27BRKN2014PC777")  # provider failure: not charged
    post(wrapper, headers={"X-Org-Id": "org_other"})
    body = wrapper.get("/v1/billing", headers=H).json()
    assert body["total"] == "12.00" and body["currency"] == "INR"
    assert [(c["submission_id"], c["error_code"], c["amount"]) for c in body["charges"]] == [
        ("s-1", None, "6.00"), (None, "NO_MATCH", "6.00")]
    assert wrapper.get("/v1/billing", headers={"X-Org-Id": "org_new"}).json()["total"] == "0.00"


def test_billing_requires_org_header(wrapper):
    assert_envelope(wrapper.get("/v1/billing"), http_status=400, error_code="MALFORMED_REQUEST", billed=False)
