from avmedia.utils.task_store import TaskAlreadyRunning, TaskRunStore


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
    assert restarted.mark_interrupted(force=True) == 1
    item = restarted.get("task-running")
    assert item is not None
    assert item["status"] == "interrupted"
    assert item["finished_at"]


def test_task_events_are_durable_bounded_and_redacted(tmp_path):
    store = TaskRunStore(tmp_path / "state.db")
    store.create("task-events", "事件测试", "scrape")
    store.append_event(
        "task-events",
        "result",
        {
            "file": "/media/strm/example.strm",
            "play_url": "https://example.test/play?token=private",
            "detail": "Authorization: Bearer abc.def.ghi",
        },
    )

    item = store.get("task-events")
    assert item is not None
    assert len(item["events"]) == 1
    payload = item["events"][0]["data"]
    assert payload["file"] == "/media/strm/example.strm"
    assert "play_url" not in payload
    assert "private" not in payload["detail"]
    assert "abc.def.ghi" not in payload["detail"]


def test_task_finish_rejects_unknown_or_already_finished_task(tmp_path):
    store = TaskRunStore(tmp_path / "state.db")
    try:
        store.finish("missing", "succeeded")
        assert False, "unknown task must not silently finish"
    except KeyError:
        pass

    store.create("task-once", "一次性任务", "scrape")
    store.finish("task-once", "succeeded")
    try:
        store.finish("task-once", "failed")
        assert False, "terminal task must not be overwritten"
    except KeyError:
        pass

    try:
        store.finish("task-once", "unknown")
        assert False, "invalid terminal status must be rejected"
    except ValueError:
        pass


def test_task_slot_is_exclusive_across_store_instances(tmp_path):
    db = tmp_path / "state.db"
    first = TaskRunStore(db)
    second = TaskRunStore(db)
    first.create("task-owner", "正在运行的任务", "dashboard")
    try:
        second.create("task-contender", "重复任务", "dashboard")
        assert False, "a second worker must not claim the active task slot"
    except TaskAlreadyRunning:
        pass
    assert first.get("task-owner")["status"] == "running"
    assert second.get("task-contender") is None


def test_task_history_retention_prunes_old_task_records(tmp_path):
    store = TaskRunStore(tmp_path / "state.db")
    store.MAX_TASK_HISTORY = 2
    for index in range(3):
        task_id = f"task-{index}"
        store.create(task_id, f"任务 {index}", "scrape")
        store.append_event(task_id, "phase", {"phase": "test"})
        store.finish(task_id, "succeeded")

    assert store.get("task-0") is None
    assert store.get("task-1") is not None
    assert store.get("task-2") is not None
    assert len(store.list(limit=10)) == 2
