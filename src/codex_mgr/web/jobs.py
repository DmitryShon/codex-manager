from __future__ import annotations

import concurrent.futures
import queue
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

MAX_JOBS_HISTORY = 100
MAX_LOGS_PER_JOB = 200


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class JobConflictError(RuntimeError):
    """Raised when an exclusive job is already active for the same target."""

    def __init__(self, existing: dict[str, Any]) -> None:
        self.existing = existing
        super().__init__(
            f"Для '{existing.get('target')}' уже выполняется задача '{existing.get('kind')}' (id={existing.get('id')})."
        )


@dataclass
class JobRecord:
    id: str
    kind: str
    target: str
    status: str = "queued"  # queued | running | ok | needs_human | needs_agent | error
    exclusive: bool = False
    progress: int | None = None
    message: str = ""
    logs: list[dict[str, str]] = field(default_factory=list)
    result: dict[str, Any] | None = None
    created_at: str = field(default_factory=_utc_now_iso)
    started_at: str | None = None
    finished_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class JobContext:
    def __init__(self, manager: "JobManager", job_id: str) -> None:
        self._manager = manager
        self.job_id = job_id

    def log(self, text: str) -> None:
        self._manager._append_log(self.job_id, text)

    def set_progress(self, pct: int, message: str | None = None) -> None:
        clamped = max(0, min(100, int(pct)))
        self._manager._update_job(self.job_id, progress=clamped, message=message)


class JobManager:
    def __init__(self, max_workers: int = 4) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, JobRecord] = {}
        self._order: list[str] = []
        self._subscribers: list[queue.Queue[dict[str, Any]]] = []
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="codex-job",
        )
        # Serialize OAuth flows that bind localhost:1455
        self.oauth_lock = threading.Lock()

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)

    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=128)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[dict[str, Any]]) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def broadcast(self, event_type: str, payload: dict[str, Any]) -> None:
        evt = {"type": event_type, "ts": _utc_now_iso(), "data": payload}
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(evt)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(evt)
                except Exception:
                    pass

    def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            ids = list(reversed(self._order[-limit:]))
            return [self._jobs[jid].to_dict() for jid in ids if jid in self._jobs]

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self._jobs.get(job_id)
            return rec.to_dict() if rec else None

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for j in self._jobs.values() if j.status in ("queued", "running"))

    def _append_log(self, job_id: str, text: str) -> None:
        entry = {"ts": _utc_now_iso(), "text": str(text)}
        snapshot: dict[str, Any] | None = None
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is None:
                return
            rec.logs.append(entry)
            if len(rec.logs) > MAX_LOGS_PER_JOB:
                rec.logs = rec.logs[-MAX_LOGS_PER_JOB:]
            snapshot = rec.to_dict()
        if snapshot:
            self.broadcast("job_update", snapshot)

    def _update_job(
        self,
        job_id: str,
        *,
        status: str | None = None,
        progress: int | None = None,
        message: str | None = None,
        result: dict[str, Any] | None = None,
        started_at: str | None = None,
        finished_at: str | None = None,
    ) -> None:
        snapshot: dict[str, Any] | None = None
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is None:
                return
            if status is not None:
                rec.status = status
            if progress is not None:
                rec.progress = progress
            if message is not None:
                rec.message = message
            if result is not None:
                rec.result = result
            if started_at is not None:
                rec.started_at = started_at
            if finished_at is not None:
                rec.finished_at = finished_at
            snapshot = rec.to_dict()
        if snapshot:
            self.broadcast("job_update", snapshot)

    def submit(
        self,
        kind: str,
        target: str,
        fn: Callable[[JobContext], dict[str, Any]],
        *,
        initial_message: str = "В очереди...",
        exclusive_target: bool = False,
    ) -> dict[str, Any]:
        job_id = uuid.uuid4().hex[:10]
        rec = JobRecord(
            id=job_id,
            kind=kind,
            target=target,
            status="queued",
            exclusive=exclusive_target,
            message=initial_message,
        )
        with self._lock:
            if exclusive_target:
                for existing in self._jobs.values():
                    if (
                        existing.target == target
                        and existing.exclusive
                        and existing.status in ("queued", "running")
                    ):
                        raise JobConflictError(existing.to_dict())
            self._jobs[job_id] = rec
            self._order.append(job_id)
            while len(self._order) > MAX_JOBS_HISTORY:
                old_id = self._order.pop(0)
                if old_id in self._jobs and self._jobs[old_id].status not in ("queued", "running"):
                    self._jobs.pop(old_id, None)
            snapshot = rec.to_dict()

        self.broadcast("job_update", snapshot)

        def _runner() -> None:
            ctx = JobContext(self, job_id)
            self._update_job(job_id, status="running", progress=5, started_at=_utc_now_iso())
            ctx.log(f"Запуск задачи {kind} ({target})")
            try:
                res = fn(ctx)
                if not isinstance(res, dict):
                    res = {"ok": True, "data": res}
                status = str(res.get("status") or ("ok" if res.get("ok", True) else "error"))
                if status not in ("ok", "needs_human", "needs_agent", "error"):
                    status = "ok" if res.get("ok") else "error"
                msg = str(res.get("message") or ("Готово" if status == "ok" else status))
                ctx.log(msg)
                self._update_job(
                    job_id,
                    status=status,
                    progress=100,
                    message=msg,
                    result=res,
                    finished_at=_utc_now_iso(),
                )
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
                ctx.log(f"Ошибка: {err_msg}")
                self._update_job(
                    job_id,
                    status="error",
                    progress=100,
                    message=err_msg,
                    result={"ok": False, "status": "error", "message": err_msg},
                    finished_at=_utc_now_iso(),
                )

        self._executor.submit(_runner)
        return snapshot
