from __future__ import annotations

import logging
import threading
import uuid
from datetime import date
from typing import Callable


logger = logging.getLogger(__name__)

TASK_KINDS = ("sync", "analyze", "evolve")


class EvolutionTaskBusy(RuntimeError):
    pass


class EvolutionTaskDependency(RuntimeError):
    pass


class EvolutionTaskComplete(RuntimeError):
    def __init__(self, task: dict):
        super().__init__("该周期的任务已经完成")
        self.task = task


class EvolutionStageSkipped(RuntimeError):
    def __init__(self, message: str, result: dict | None = None):
        super().__init__(message)
        self.result = result or {}


class EvolutionTaskService:
    def __init__(
            self, store_factory: Callable, handlers: dict[str, Callable],
            job_lock: threading.Lock):
        self.store_factory = store_factory
        self.handlers = handlers
        self.job_lock = job_lock

    def trigger(
            self, kind: str, *, source: str = "manual",
            cycle_key: str | None = None, request: dict | None = None,
            background: bool = False) -> dict:
        if kind not in TASK_KINDS:
            raise ValueError("进化任务类型无效")
        if source not in {"manual", "scheduled", "retry"}:
            raise ValueError("进化任务来源无效")
        request = dict(request or {})
        if not cycle_key:
            preview = kind == "evolve" and request.get("mode") == "dry_run"
            if source == "scheduled" or not preview:
                cycle_key = date.today().isoformat()
            else:
                cycle_key = f"manual-{uuid.uuid4().hex}"
        if len(cycle_key) > 100:
            raise ValueError("任务周期标识过长")
        store = self.store_factory()
        try:
            dependency_error = self._dependency_error(store, kind, cycle_key, request)
            if dependency_error:
                task = store.skip_evolution_task(
                    kind=kind, cycle_key=cycle_key, trigger=source,
                    request=request, error=dependency_error)
                raise EvolutionTaskDependency(dependency_error)
            if not self.job_lock.acquire(blocking=False):
                task = store.skip_evolution_task(
                    kind=kind, cycle_key=cycle_key, trigger=source,
                    request=request, error="已有重型任务正在进行")
                raise EvolutionTaskBusy("已有重型任务正在进行")
            try:
                token = uuid.uuid4().hex
                claimed, task, reason = store.claim_evolution_task(
                    kind=kind, trigger=source, cycle_key=cycle_key,
                    request=request, lease_token=token)
            except Exception:
                self.job_lock.release()
                raise
            if not claimed:
                self.job_lock.release()
                if reason == "completed":
                    raise EvolutionTaskComplete(task)
                raise EvolutionTaskBusy("已有同周期进化任务正在进行")
            if background:
                thread = threading.Thread(
                    target=self._execute_claimed,
                    args=(task["id"], token, True),
                    name=f"evolution-{kind}-{task['id']}", daemon=True,
                )
                try:
                    thread.start()
                except Exception:
                    self._finish_without_lock(
                        task["id"], token, "failed", error="任务线程启动失败")
                    self.job_lock.release()
                    raise
            else:
                self._execute_claimed(task["id"], token, True)
            return self.get_task(task["id"]) or task
        finally:
            store.conn.close()

    def _dependency_error(
            self, store, kind: str, cycle_key: str, request: dict) -> str:
        if kind == "analyze":
            sync = store.get_evolution_task_by_cycle("sync", cycle_key)
            if not sync or sync["status"] != "completed":
                return "请先完成本周期的指标同步，再执行分析评分"
        if kind == "evolve" and request.get("mode", "execute") != "dry_run":
            analysis = store.get_evolution_task_by_cycle("analyze", cycle_key)
            if not analysis or analysis["status"] != "completed":
                return "请先完成本周期的指标同步和分析评分，再执行进化运行"
        return ""

    def _execute_claimed(
            self, task_id: int, token: str, lock_acquired: bool) -> None:
        store = self.store_factory()
        try:
            task = store.get_evolution_task(task_id)
            if not task or task["status"] != "running" \
                    or task["lease_token"] != token:
                return
            kind = task["kind"]
            store.update_evolution_task_progress(
                task_id, stage="starting", current=0, total=1)

            def progress(stage: str, current: int = 0, total: int = 0) -> None:
                store.update_evolution_task_progress(
                    task_id, stage=stage, current=current, total=total)

            result = self.handlers[kind](store, task, progress)
            task_status = str(result.pop("_task_status", "completed"))
            error = result.pop("_error", None)
            if task_status not in {
                    "completed", "failed", "skipped", "cancelled", "interrupted"}:
                task_status = "completed"
            store.finish_evolution_task(
                task_id, lease_token=token, status=task_status,
                result=result, error=error,
                stage="done" if task_status == "completed" else task_status,
            )
        except EvolutionStageSkipped as exc:
            store.finish_evolution_task(
                task_id, lease_token=token, status="skipped",
                result=exc.result, error=str(exc), stage="skipped")
        except Exception as exc:
            logger.exception("进化任务失败：task_id=%s", task_id)
            store.finish_evolution_task(
                task_id, lease_token=token, status="failed",
                error=str(exc), stage="failed")
        finally:
            store.conn.close()
            if lock_acquired:
                self.job_lock.release()

    def _finish_without_lock(
            self, task_id: int, token: str, status: str,
            error: str) -> None:
        store = self.store_factory()
        try:
            store.finish_evolution_task(
                task_id, lease_token=token, status=status,
                error=error, stage=status)
        finally:
            store.conn.close()

    def get_task(self, task_id: int) -> dict | None:
        store = self.store_factory()
        try:
            return store.get_evolution_task(task_id)
        finally:
            store.conn.close()
