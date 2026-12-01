from __future__ import annotations

import httpx

from avmedia.config import MdcxConfig
from avmedia.mdcz.client import MdcxClient


def test_mdcx_connection_and_scrape_completion():
    calls = []
    def handler(request):
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("/api/automation/library/recent"):
            return httpx.Response(200, json={"tasks": [{"taskId": "task-7", "status": "completed", "errors": [], "summary": "done"}]})
        if request.url.path.endswith("/api/automation/scrape/start"):
            assert request.read().decode("utf-8") == '{"path":"/media/adult/有番号"}'
            return httpx.Response(202, json={"task": {"id": "task-7", "status": "queued"}, "duplicate": False})
        return httpx.Response(404)
    http = httpx.Client(transport=httpx.MockTransport(handler), headers={"Authorization": "Bearer test"})
    cfg = MdcxConfig(enabled=True, base_url="http://mdcz.test", api_key="test", media_root="/media/adult", timeout_sec=60, poll_interval_sec=2)
    with MdcxClient(cfg, http_client=http) as client:
        assert client.check_connection()["ok"]
        result = client.scrape_directory("/media/adult/有番号")
    assert result["confirmed"] is True and result["status"] == "completed"
    assert ("POST", "/api/automation/scrape/start") in calls


def test_mdcx_duplicate_does_not_claim_completion():
    def handler(request):
        if request.method == "POST":
            return httpx.Response(200, json={"task": None, "webhook": None, "duplicate": True})
        return httpx.Response(200, json={"tasks": []})
    http = httpx.Client(transport=httpx.MockTransport(handler))
    cfg = MdcxConfig(enabled=True, base_url="http://mdcz.test", api_key="test")
    with MdcxClient(cfg, http_client=http) as client:
        result = client.start_directory("/media/adult/有番号")
    assert result["duplicate"] is True and result["confirmed"] is False


def test_mdcx_poll_retries_transient_server_errors(monkeypatch):
    import avmedia.mdcz.client as mdcz_module

    calls = {"recent": 0}
    def handler(request):
        if request.method == "POST":
            return httpx.Response(202, json={"task": {"id": "retry-task"}, "duplicate": False})
        calls["recent"] += 1
        if calls["recent"] == 1:
            return httpx.Response(503, json={"error": "temporarily unavailable"})
        return httpx.Response(200, json={"tasks": [
            {"taskId": "retry-task", "status": "completed", "errors": [], "summary": "done"}
        ]})

    monkeypatch.setattr(mdcz_module.time, "sleep", lambda _seconds: None)
    http = httpx.Client(transport=httpx.MockTransport(handler))
    cfg = MdcxConfig(
        enabled=True, base_url="http://mdcz.test", api_key="test",
        timeout_sec=60, poll_interval_sec=2,
    )
    with MdcxClient(cfg, http_client=http) as client:
        result = client.scrape_directory("/media/adult/有番号")
    assert result["confirmed"] is True
    assert calls["recent"] == 2
