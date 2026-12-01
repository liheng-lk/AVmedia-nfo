from __future__ import annotations

import httpx
import pytest

import avmedia.ttd.client as ttd_module
from avmedia.config import TgtoDriveConfig
from avmedia.ttd.client import TgtoDriveClient


def test_ttd_poll_recovers_from_temporary_server_error(monkeypatch):
    calls = {"count": 0}
    events = []

    def handler(request):
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(503, json={"error": "temporarily unavailable"})
        return httpx.Response(200, json={
            "tasks": {
                "task-1": {
                    "status": "completed",
                    "running": False,
                    "progress": 100,
                    "processed": 3,
                    "total": 3,
                }
            }
        })

    monkeypatch.setattr(ttd_module, "sleep", lambda _seconds: None)
    http = httpx.Client(transport=httpx.MockTransport(handler))
    config = TgtoDriveConfig(base_url="http://ttd.test", openapi_token="test-token")
    with TgtoDriveClient(config, http_client=http) as client:
        result = client.wait_for_manual_task(
            "task-1", timeout_sec=5,
            progress=lambda event, **data: events.append((event, data)),
        )

    assert result["status"] == "completed"
    assert calls["count"] == 2
    assert any(event == "phase" for event, _ in events)


def test_ttd_poll_fails_fast_on_unauthorized_response():
    http = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(401))
    )
    config = TgtoDriveConfig(base_url="http://ttd.test", openapi_token="bad-token")
    with TgtoDriveClient(config, http_client=http) as client:
        with pytest.raises(RuntimeError, match="HTTP 401"):
            client.wait_for_manual_task("task-401", timeout_sec=5)
