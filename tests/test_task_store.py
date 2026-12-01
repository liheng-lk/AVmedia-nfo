from avmedia.utils.task_store import TaskRunStore


def test_task_history_persists_lifecycle_and_sanitizes_secrets(tmp_path):
    db = tmp_path / "state.db"
    store = TaskRunStore(db)
    store.create("task-1", "媒体工作流", "dashboard")
    store.finish(
        "task-1",
        "succeeded",
        result={
            "task": "媒体工作流",
            "ok": True,
            "data": {
                "processed": 12,
                "api_key": "do-not-store",
                "play_url": "https://example.test/play?token=private",
                "message": "completed",
            },
        },
    )

    reopened = TaskRunStore(db)
    item = reopened.get("task-1")
    assert item is not None
    assert item["status"] == "succeeded"
    assert item["workspace"] == "dashboard"
    assert item["result"]["data"]["processed"] == 12
    assert "api_key" not in item["result"]["data"]
    assert "play_url" not in item["result"]["data"]
    assert reopened.list(limit=1)[0]["task_id"] == "task-1"


def test_running_tasks_are_marked_interrupted_after_restart(tmp_path):
    db = tmp_path / "state.db"
    first = TaskRunStore(db)
    first.create("task-running", "测试任务", "scrape")

    restarted = TaskRunStore(db)
    item = restarted.get("task-running")
    assert item is not None
    assert item["status"] == "interrupted"
    assert item["finished_at"]
