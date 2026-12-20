import importlib
import os
import sys

import pytest
from fastapi.testclient import TestClient

sys.dont_write_bytecode = True

from provider import mock_provider
# SERVICE_APP=service.app_original pytest  runs the regression tests against the untouched service
service_app = importlib.import_module(os.environ.get("SERVICE_APP", "service.app"))


@pytest.fixture
def provider():
    mock_provider.reset_state()
    with TestClient(mock_provider.app, base_url="http://provider") as client:
        yield client


@pytest.fixture
def service(provider, monkeypatch):
    monkeypatch.setattr(service_app, "http", provider)
    monkeypatch.setattr(service_app, "PROVIDER_URL", "http://provider")
    service_app.LEDGER.clear()
    for name in ("_done", "_inflight"):  # state added by the fix
        getattr(service_app, name, {}).clear()
    return TestClient(service_app.app, raise_server_exceptions=False)


@pytest.fixture
def wrapper(provider, monkeypatch):
    wrapper_app = importlib.reload(importlib.import_module("wrapper.app"))
    monkeypatch.setattr(wrapper_app, "http", provider)
    monkeypatch.setattr(wrapper_app, "PROVIDER_URL", "http://provider")
    return TestClient(wrapper_app.app, raise_server_exceptions=False)
