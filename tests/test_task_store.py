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


def test_step_journal_persists_and_prevents_reexecuting_successful_steps(tmp_path):
    store = TaskRunStore(tmp_path / "state.db")
    store.create("task-steps", "增量流程", "dashboard")

    planned = store.plan_step(
        "task-steps", "organize", "网盘整理",
        inputs={"source_dir": "/cloud/source", "dry_run": False},
    )
    assert planned["status"] == "pending"

    started = store.start_step("task-steps", "organize")
    assert started["status"] == "running"
    assert started["attempt"] == 1

    store.finish_step(
        "task-steps", "organize", "succeeded",
        result={"moved": 12, "errors": 0},
    )

    reopened = TaskRunStore(tmp_path / "state.db")
    item = reopened.get("task-steps")
    assert item is not None
    assert item["steps"][0]["status"] == "succeeded"
    assert item["steps"][0]["result"]["moved"] == 12

    try:
        reopened.start_step("task-steps", "organize")
        assert False, "a successful step must never be started again"
    except ValueError:
        pass


def test_failed_step_can_retry_but_inputs_cannot_silently_change(tmp_path):
    store = TaskRunStore(tmp_path / "state.db")
    store.create("task-retry", "重试流程", "dashboard")
    store.plan_step("task-retry", "strm", "生成 STRM", inputs={"root": "/media/strm"})
    store.start_step("task-retry", "strm")
    store.finish_step("task-retry", "strm", "failed", error="临时网络异常")

    retry = store.start_step("task-retry", "strm")
    assert retry["attempt"] == 2
    store.finish_step("task-retry", "strm", "succeeded", result={"created": 3})

    try:
        store.plan_step("task-retry", "strm", "生成 STRM", inputs={"root": "/other"})
        assert False, "resume must reject changed inputs"
    except ValueError:
        pass


def test_restart_marks_running_steps_interrupted(tmp_path):
    db = tmp_path / "state.db"
    store = TaskRunStore(db)
    store.create("task-crash", "中断流程", "dashboard")
    store.plan_step("task-crash", "scrape", "刮削", inputs={"root": "/media"})
    store.start_step("task-crash", "scrape")

    store.mark_interrupted(force=True)
    reopened = TaskRunStore(db)
    item = reopened.get("task-crash")
    assert item is not None
    assert item["status"] == "interrupted"
    assert item["steps"][0]["status"] == "interrupted"


def test_unconfirmed_step_is_held_for_reconciliation_not_replayed(tmp_path):
    store = TaskRunStore(tmp_path / "state.db")
    store.create("task-pending", "外部任务", "strm")
    store.plan_step("task-pending", "ttd", "TTD 同步", inputs={"mode": "organized"})
    store.start_step("task-pending", "ttd")
    store.finish_step(
        "task-pending", "ttd", "awaiting_confirmation",
        result={"triggered": True, "confirmed": False, "task_id": "remote-1"},
    )

    step = store.get("task-pending")["steps"][0]
    assert step["status"] == "awaiting_confirmation"
    assert step["result"]["task_id"] == "remote-1"
    try:
        store.start_step("task-pending", "ttd")
        assert False, "unconfirmed remote tasks must not be submitted twice"
    except ValueError:
        pass


def test_resume_copies_checkpoints_and_preserves_successful_steps(tmp_path):
    store = TaskRunStore(tmp_path / "state.db")
    store.create("old-run", "增量工作流", "dashboard", task_type="incremental", payload={})
    store.plan_step("old-run", "ttd_sync", "TTD 同步", inputs={"mode": "organized"})
    store.start_step("old-run", "ttd_sync")
    store.finish_step("old-run", "ttd_sync", "succeeded", result={"confirmed": True})
    store.plan_step("old-run", "stage_three", "媒体库刮削", inputs={"root": "/media"})
    store.start_step("old-run", "stage_three")
    store.finish_step("old-run", "stage_three", "failed", error="刮削服务超时")
    store.finish("old-run", "failed", error="刮削服务超时")

    old = store.get("old-run")
    assert old["task_type"] == "incremental"
    assert old["payload"] == {}
    assert store.list(limit=1)[0]["can_resume"] is True

    store.create("new-run", "恢复：增量工作流", "dashboard", task_type="incremental", payload={})
    assert store.copy_resumable_steps("old-run", "new-run") == 2
    copied = {step["step_key"]: step for step in store.get("new-run")["steps"]}
    assert copied["ttd_sync"]["status"] == "succeeded"
    assert copied["ttd_sync"]["result"]["confirmed"] is True
    assert copied["stage_three"]["status"] == "failed"


def test_resume_refuses_unconfirmed_external_submission(tmp_path):
    store = TaskRunStore(tmp_path / "state.db")
    store.create("old-pending", "外部任务", "strm", task_type="ttd_sync")
    store.plan_step("old-pending", "ttd_sync", "TTD 同步", inputs={"mode": "organized"})
    store.start_step("old-pending", "ttd_sync")
    store.finish_step(
        "old-pending", "ttd_sync", "awaiting_confirmation",
        result={"triggered": True, "confirmed": False, "task_id": "remote-1"},
    )
    store.finish("old-pending", "awaiting_confirmation")
    assert store.list(limit=1)[0]["can_resume"] is False
    store.create("new-pending", "恢复外部任务", "strm", task_type="ttd_sync")
    try:
        store.copy_resumable_steps("old-pending", "new-pending")
        assert False, "external pending tasks must not be replayed"
    except ValueError as exc:
        assert "尚未核验" in str(exc)
