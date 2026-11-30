"""Thread-safe, bounded task progress for the web console."""
from collections import deque
from copy import deepcopy
from threading import Lock
from datetime import datetime


class TaskProgress:
    def __init__(self):
        self.lock = Lock()
        self._event_sink = None
        self.reset()

    def reset(self):
        with self.lock:
            self.phase = ""
            self.state = "idle"
            self.total = None
            self.processed = self.success = self.skipped = self.errors = 0
            self.active = {}
            self.history = deque(maxlen=300)
            self.message = ""
            self.stages = []

    def set_event_sink(self, sink):
        self._event_sink = sink

    def emit(self, event, **data):
        sink = self._event_sink
        with self.lock:
            if event == "phase":
                if self.phase:
                    stage = self._stage()
                    stage['state'] = 'partial' if self.errors else 'finished'
                    self.stages.append(stage)
                self.phase = data.get("phase", "")
                self.state = "running"
                self.total = None
                self.processed = self.success = self.skipped = self.errors = 0
                self.active.clear()
                self.message = ""
            elif event == "total":
                self.total = data.get("total")
            elif event == "start":
                self.active[str(data.get("key", data.get("file", "")))] = data.get("file", "")
            elif event == "result":
                self.active.pop(str(data.get("key", data.get("file", ""))), None)
                self.processed += 1
                status = data.get("status")
                if status == "error":
                    self.errors += 1
                elif status == "skipped":
                    self.skipped += 1
                else:
                    self.success += 1
            elif event == "finish":
                self.state = data.get("state", "finished")
                self.active.clear()
            if event in {"message", "finish", "phase"}:
                self.message = str(data.get("detail", ""))
            if event in {"phase", "message", "result", "finish"}:
                self.history.append({"time": datetime.now().strftime("%H:%M:%S"), "phase": self.phase,
                                     "event": event, **data})
        if sink:
            try:
                sink(event, data)
            except Exception:
                pass

    def _stage(self):
        return {"phase": self.phase, "state": self.state, "total": self.total,
                "processed": self.processed, "success": self.success,
                "skipped": self.skipped, "errors": self.errors}

    def snapshot(self):
        with self.lock:
            return deepcopy({**self._stage(), "active": list(self.active.values()),
                             "message": self.message, "stages": self.stages,
                             "items": list(self.history)})
