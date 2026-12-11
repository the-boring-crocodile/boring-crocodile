"""One ordered worker request, with the existing owners executing each step."""
from __future__ import annotations

import asyncio
import json
import secrets
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from boring_registry import FOREGROUND_REQUEST_SECONDS
from boring_worker_kit.batch_contracts import BATCH_RESULT_BYTES

from .batch_steps import PondBatchRequest, admit
from boring_worker_kit.file_refs import prepare_call
from boring_worker_kit.framing import MAX_FRAME_BYTES
from boring_worker_kit.observation import Observation
from .outcomes import Refused, Failed, failure_data
from boring_worker_kit.execution import prepare_command
from boring_worker_kit.task_client import ContainmentError
from boring_worker_kit.process import ProcessCleanupError
from boring_worker_kit.services import ServiceFailure

if TYPE_CHECKING:
    from .worker import WorkerServer

FILE_METHODS = frozenset({"file_read", "file_write", "file_patch", "file_list", "file_search", "file_read_bytes", "file_write_bytes"})
JOB_METHODS = frozenset({"job_start", "job_list", "job_output", "job_stop",
                         "job_wait"})
# The registry view. service_call is a step too (batch_steps.py), with the token
# the control plane minted for that step; service_describe is not a step.
SERVICE_METHODS = frozenset({"service_list"})
RESERVED_BYTES = 8192
_RESULT_CEILING = min(BATCH_RESULT_BYTES, MAX_FRAME_BYTES)
_RECEIPT_KEYS = ("job_id", "state", "saved_to", "save_to_refused", "save_to_failed", "service_ran")


def _size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("utf-8"))


SAVE_PROBLEMS = ("save_to_refused", "save_to_failed")


def _save_problem(result: dict[str, object]) -> str | None:
    """The code of a service_call's save_to that did not land, or None."""
    return next((code for code in SAVE_PROBLEMS if code in result), None)


def _trim_outcome(value: dict[str, object], allowance: int) -> tuple[dict[str, object], bool]:
    """Bound optional downstream detail without erasing the outcome's cause."""
    if _size(value) <= allowance:
        return value, False
    for cap in (256, 128, 64, 32, 16, 0):
        kept: dict[str, object] = {"details_omitted": True}
        for key in ("status", "code", "message", "component", "effects"):
            item = value.get(key)
            if isinstance(item, str):
                kept[key] = item[:cap]
        if _size(kept) <= allowance:
            return kept, True
    return {"details_omitted": True}, True


def _trim_result(value: dict[str, object], allowance: int) -> tuple[dict[str, object], bool]:
    if _size(value) <= allowance:
        return value, False
    # Only large text is shortened. Keep hashes, job IDs, exit and lifecycle fields.
    def shrink(obj: object, cap: int) -> object:
        if not isinstance(obj, dict):
            return obj
        result: dict[str, object] = {}
        for key, item in obj.items():
            if key in ("content", "stdout", "stderr") and isinstance(item, str):
                result[key] = item[:cap]
            elif isinstance(item, dict):
                result[key] = shrink(item, cap)
            else:
                result[key] = item
        return result
    cap = 2048
    while cap >= 0:
        candidate = shrink(value, cap)
        if _size(candidate) <= allowance:
            assert isinstance(candidate, dict)
            return candidate, True
        if cap == 0:
            break
        cap //= 2
    # Unknown owner result shape: never discard its receipt or fabricate success.
    # A service step's save outcome says whether the service ran and what became of the
    # file: it is never dropped with the answer.
    essentials = {key: value[key] for key in ("job_id", "sha256", "bytes", "state", "exit_code", "timed_out",
                                              "saved_to", "save_to_refused", "save_to_failed", "service_ran",
                                              "answer_bytes") if key in value}
    essentials.update(_receipt(value) or {})
    essentials["result_omitted"] = True
    return essentials, True


def _receipt(value: object) -> dict[str, object] | None:
    """The minimal projection of a step result: what recovers its work."""
    if not isinstance(value, dict):
        return None
    kept = {key: value[key] for key in _RECEIPT_KEYS if key in value}
    for key in SAVE_PROBLEMS:
        problem = kept.get(key)
        if isinstance(problem, dict):
            problem, cut = _trim_outcome(problem, 1024)
            if cut:
                problem["result_truncated"] = True
            kept[key] = problem
    return kept or None


class BatchRunner:
    def __init__(self, worker: "WorkerServer") -> None:
        self.worker = worker

    def prepare(self, raw: object, service_tokens: dict[str, str] | None = None
                ) -> tuple[PondBatchRequest, list[tuple[str, str, dict[str, object]]]]:
        batch = admit(raw)
        steps: list[tuple[str, str, dict[str, object]]] = []
        for item in batch.operations:
            method = item.method
            arguments = item.arguments.model_dump(exclude_unset=True)
            if method in FILE_METHODS:
                arguments = self.worker.files.prepare(method, arguments)
            elif method == "exec":
                if self.worker.executor is None:
                    raise Refused("forbidden", "command execution is disabled")
                prepare_command(self.worker.settings, arguments["command"], arguments.get("cwd"),
                                arguments.get("timeout_seconds"), self.worker.executor.limits)
            elif method in JOB_METHODS:
                self.worker.require_jobs()
                if method == "job_start":
                    assert self.worker.executor is not None
                    prepare_command(self.worker.settings, arguments["command"], arguments.get("cwd"),
                                    arguments.get("timeout_seconds"), self.worker.executor.limits, is_job=True)
            elif method == "service_call":
                token = (service_tokens or {}).get(item.id)
                if token is None:
                    raise Refused("forbidden", "a service_call step runs only in a direct batch, with the token "
                                  "the control plane mints for it; not in a job's operations")
                prepare_call(self.worker.files, arguments.get("arguments"), arguments.get("save_to"))
                arguments = {**arguments, "token": token}
            elif method in SERVICE_METHODS:
                pass  # The registry view needs no admission check.
            steps.append((item.id, method, arguments))
        return batch, steps

    async def run(self, raw: object, *, foreground_cap: float = FOREGROUND_REQUEST_SECONDS,
                  job_id: str | None = None,
                  on_output: Callable[[dict[str, object]], None] | None = None,
                  service_tokens: dict[str, str] | None = None) -> dict[str, object]:
        # foreground_cap is 103 (the synchronous batch tool's own hard ceiling)
        # for a direct batch call. A background job (job_id given) passes its
        # own, much longer, job-level cap here instead -- everything else
        # about running the steps is identical.
        started = asyncio.get_running_loop().time()
        batch, steps = self.prepare(raw, service_tokens)
        # Reserve recovery fields for every step before any owner can have effects.
        # saved_to repeats the admitted root/path; hashes and lifecycle fields are
        # bounded by their owners. Save problems are reduced to bounded outcomes.
        receipt_reserve = RESERVED_BYTES + sum(
            _size({"id": identifier, "method": method, "status": "unknown",
                   "result": {"saved_to": args.get("save_to", {})}}) + 2048
            for identifier, method, args in steps)
        if receipt_reserve > _RESULT_CEILING:
            raise Refused("limit", "batch result budget cannot hold every step's receipts")
        budget = min(foreground_cap, batch.timeout_seconds or foreground_cap)
        if job_id is None and any(method == "exec" for _, method, _ in steps):
            # A job-aware exec step (job_id given) bypasses this foreground
            # ceiling entirely inside EnvironmentExecutor.execute; only a
            # direct, connection-bound batch call needs clamping to it.
            assert self.worker.executor is not None
            budget = min(budget, self.worker.executor.limits.exec_timeout_seconds)
        deadline = started + budget
        batch_id = secrets.token_hex(8)
        observer = Observation(self.worker.settings, "batch:" + batch_id, "worker")
        def emit(event: str, **fields: object) -> None:
            try:
                observer.emit(event, **fields)
            except Exception:
                pass  # Watch is never an execution dependency.
        emit("batch_state", state="started", batch_id=batch_id, count=len(steps))
        entries: list[dict[str, object]] = []
        stop_reason: str | None = None
        try:
            for index, (identifier, method, args) in enumerate(steps, 1):
                if deadline <= asyncio.get_running_loop().time():
                    stop_reason = "deadline"; break
                if _size(entries) > BATCH_RESULT_BYTES - receipt_reserve:
                    stop_reason = "output_limit"; break
                emit("batch_step", state="started", batch_id=batch_id,
                              step_id=identifier, method=method, index=index, count=len(steps))
                at = time.monotonic()
                entry: dict[str, object] = {"id": identifier, "method": method}
                try:
                    remaining = deadline - asyncio.get_running_loop().time()
                    result = await asyncio.wait_for(self.worker.run_batch_step(method, args, deadline,
                                      batch_id=batch_id, step_id=identifier,
                                      job_id=job_id, on_output=on_output), timeout=remaining)
                    failure = method == "exec" and (result.get("exit_code") != 0 or
                        result.get("timed_out") is True)
                    # A service that answered while its save_to did not land (refused,
                    # failed, or unknown): the call ran, so its answer stays in the
                    # result unchanged, but the step is not a success and on_error
                    # decides whether later steps run (review finding F1, 2026-10-25).
                    save = _save_problem(result) if method == "service_call" else None
                    if save is not None:
                        entry["code"] = save
                    entry["status"] = "failed" if failure or save is not None else "succeeded"
                    available = BATCH_RESULT_BYTES - _size(entries) - receipt_reserve - 1024
                    entry["result"], entry["result_truncated"] = _trim_result(result, max(available, 256))
                    if entry["result_truncated"] and stop_reason is None:
                        stop_reason = "output_limit"
                except Refused as refusal:
                    # A normal outcome of this step, carried as data with its code.
                    entry.update(status="refused", refusal=refusal.as_data())
                except TimeoutError:
                    if asyncio.get_running_loop().time() < deadline - 0.05:
                        # The step's own deadline expired before the batch's: on_error decides.
                        entry.update(status="unknown", failure=Failed("timeout",
                            "the step's own deadline passed; it may have run", effects="unknown").as_data())
                    else:
                        entry.update(status="unknown", failure=Failed("timeout",
                            "batch deadline; operation outcome may be unknown", effects="unknown").as_data())
                        stop_reason = "deadline"
                except ServiceFailure as failure:
                    # Preserve the service outcome, subject to the same output budget.
                    entry.update(status="failed", failure=failure.data)
                except (ContainmentError, ProcessCleanupError) as error:
                    entry.update(status="unknown", failure=failure_data(error))
                    stop_reason = "cleanup_unconfirmed"
                except Exception as error:
                    entry.update(status="failed", failure=failure_data(error))
                for key in ("failure", "refusal"):
                    payload = entry.get(key)
                    if isinstance(payload, dict):
                        available = BATCH_RESULT_BYTES - _size(entries) - receipt_reserve - 1024
                        entry[key], cut = _trim_outcome(payload, max(available, 1024))
                        if cut:
                            entry["result_truncated"] = True
                            stop_reason = stop_reason or "output_limit"
                entry["duration_ms"] = int((time.monotonic() - at) * 1000)
                entries.append(entry)
                emit("batch_step", state=entry["status"], batch_id=batch_id,
                              step_id=identifier, method=method, index=index, count=len(steps),
                              duration_ms=entry["duration_ms"], result_truncated=entry.get("result_truncated", False),
                              exit_code=result.get("exit_code") if "result" in entry else None)
                if stop_reason:
                    break
                if entry["status"] in ("failed", "refused", "unknown") and batch.on_error == "stop":
                    stop_reason = "step_refused" if entry["status"] == "refused" else "step_failed"
                    break
            for skipped_index, (identifier, method, _) in enumerate(steps[len(entries):], len(entries) + 1):
                entries.append({"id": identifier, "method": method, "status": "not_started"})
                emit("batch_step", state="not_started", batch_id=batch_id,
                     step_id=identifier, method=method, index=skipped_index, count=len(steps))
            elapsed = round(asyncio.get_running_loop().time() - started, 3)
            result = {"batch_id": batch_id, "results": entries, "stop_reason": stop_reason,
                      "all_attempted": len(entries) == len(steps) and all(e["status"] != "not_started" for e in entries),
                      "elapsed_seconds": elapsed, "effective_timeout_seconds": budget}
            if _size({"ok": True, "result": result}) > _RESULT_CEILING:
                # Steps have already had effects: never discard their receipts.
                # Keep each step's id/status and only the handles needed to
                # recover its work; the owners still hold the full results.
                for entry in entries:
                    if "result" in entry:
                        entry["result"] = _receipt(entry["result"])
                        entry["result_truncated"] = True
                        if entry["result"] is None:
                            del entry["result"]
                    for key in ("failure", "refusal"):
                        payload = entry.get(key)
                        if isinstance(payload, dict):
                            entry[key], cut = _trim_outcome(payload, 1024)
                            if cut:
                                entry["result_truncated"] = True
                if stop_reason is None:
                    stop_reason = result["stop_reason"] = "output_limit"
            emit("batch_state", state="completed" if stop_reason is None else "stopped",
                          batch_id=batch_id, reason=stop_reason, attempted=sum(e["status"] != "not_started" for e in entries), count=len(steps))
            return result
        except asyncio.CancelledError:
            emit("batch_state", state="disconnected", batch_id=batch_id,
                          attempted=len(entries), count=len(steps))
            raise
        finally:
            try:
                observer.close()
            except Exception:
                pass
