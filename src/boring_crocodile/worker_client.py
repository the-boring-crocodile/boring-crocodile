from __future__ import annotations

import asyncio
import secrets
from contextvars import ContextVar
from dataclasses import dataclass

from boring_worker_kit.deadlines import REPLY_MARGIN_SECONDS, SERVICE_OPERATION_SECONDS
from boring_worker_kit.framing import read_frame, write_frame
from boring_worker_kit.host_limits import FOREGROUND_REQUEST_SECONDS
from .outcomes import FailureReport, RefusalError, refuse
from boring_worker_kit.services import CALL_TIMEOUT_SECONDS
from .pirates import REQUEST_TIMEOUT as PIRATE_REQUEST_SECONDS
from .settings import EnvironmentSettings

# Absolute loop time shared by sequential RPCs in one public tool invocation.
foreground_deadline: ContextVar[float | None] = ContextVar("foreground_deadline", default=None)
OBSERVATION_ONLY = frozenset({"job_wait", "batch_operations"})


@dataclass
class Dispatch:
    may_have_effects: bool = False


foreground_dispatch: ContextVar[Dispatch | None] = ContextVar("foreground_dispatch", default=None)


def mark_foreground_dispatch() -> None:
    dispatch = foreground_dispatch.get()
    if dispatch is not None:
        dispatch.may_have_effects = True


def request_deadline(seconds: float = FOREGROUND_REQUEST_SECONDS) -> float:
    end = asyncio.get_running_loop().time() + min(seconds, FOREGROUND_REQUEST_SECONDS)
    parent = foreground_deadline.get()
    return end if parent is None else min(end, parent)


def _without_worker_effects(code: str, operation: str, message: str) -> RefusalError | FailureReport:
    worker = refuse(code, message, component="worker", operation=operation, effects="none")
    foreground = foreground_dispatch.get()
    if foreground is None or not foreground.may_have_effects:
        return worker
    return FailureReport(code, "earlier work in this tool call may have had effects",
                         component="control_plane", operation=operation, effects="unknown",
                         worker_outcome=worker.data)


def _response_result(response: dict[str, object]) -> dict[str, object]:
    """Exactly one of: a result, a refusal (data, with its code), or a failure."""
    keys = set(response) - {"request_id"}
    if response.get("ok") is True and keys == {"ok", "result"}:
        result = response["result"]
        if isinstance(result, dict):
            return result
    elif response.get("ok") is False and keys in ({"ok", "refusal"}, {"ok", "failure"}):
        key = "refusal" if "refusal" in response else "failure"
        data = response[key]
        if isinstance(data, dict):
            try:
                report = RefusalError(data) if key == "refusal" else FailureReport.from_data(data)
            except (TypeError, ValueError):
                pass
            else:
                raise report
    raise FailureReport("bad_reply", "invalid worker response; the operation may have run",
                        component="worker", effects="unknown")


class WorkerClient:
    def __init__(self, environments: dict[str, EnvironmentSettings]) -> None:
        self.environments = environments

    async def request(self, environment: str, operation: str, *, budget: float = FOREGROUND_REQUEST_SECONDS,
                      **arguments) -> dict[str, object]:
        end = request_deadline(budget + REPLY_MARGIN_SECONDS)
        timer = asyncio.timeout_at(end)
        dispatch = Dispatch()
        try:
            async with timer:
                return await self._request(environment, operation, end=end, dispatch=dispatch, **arguments)
        except TimeoutError as error:
            if not timer.expired():
                raise
            if not dispatch.may_have_effects:
                detail = ("observation deadline exceeded" if operation in OBSERVATION_ONLY
                          else "deadline exceeded before worker dispatch; nothing was sent")
                raise _without_worker_effects("timeout", operation, detail) from error
            raise FailureReport("timeout", "worker request deadline exceeded; the operation may have run",
                                component="worker", effects="unknown") from error

    async def _request(self, environment: str, operation: str, *, end: float,
                       dispatch: Dispatch, **arguments) -> dict[str, object]:
        try:
            settings = self.environments[environment]
        except KeyError as error:
            raise ValueError(f"unknown environment {environment!r}") from error
        try:
            reader, writer = await asyncio.open_unix_connection(settings.socket_path)
        except (FileNotFoundError, ConnectionRefusedError, PermissionError) as error:
            raise _without_worker_effects("unavailable", operation, f"the {environment} worker is not reachable "
                                          f"({type(error).__name__}); nothing was sent") from error
        try:
            remaining = end - asyncio.get_running_loop().time() - REPLY_MARGIN_SECONDS
            if remaining <= 0:
                raise _without_worker_effects("not_admitted", operation,
                                              "no time left for worker dispatch; nothing was sent")
            # A partial frame can reach the worker before a write timeout is observed.
            if operation not in OBSERVATION_ONLY:
                dispatch.may_have_effects = True
                mark_foreground_dispatch()
            await write_frame(writer, {"budget_seconds": remaining, "request_id": secrets.token_urlsafe(18),
                                       "operation": operation, **arguments})
            try:
                response = await read_frame(reader)
            except (ValueError, RecursionError) as error:
                raise FailureReport("bad_reply", "invalid worker response frame; the operation may have run",
                                    component="worker", effects="unknown") from error
        except (ConnectionError, asyncio.IncompleteReadError) as error:
            raise FailureReport("worker_interrupted", f"the {environment} worker closed the connection before answering "
                                f"({type(error).__name__}); the operation may have run",
                                component="worker", effects="unknown") from error
        finally:
            # One request per Unix socket. Let the transport finish closing without
            # another cancellation point between a received frame and its caller.
            writer.close()
        return _response_result(response)

    async def _pirate_request(self, environment: str, operation: str,
                              **arguments) -> dict[str, object]:
        return await self.request(environment, operation, budget=PIRATE_REQUEST_SECONDS, **arguments)

    async def service_list(self, environment: str) -> dict[str, object]:
        return await self._service_request(environment, "service_list")

    async def service_register(self, environment: str, name: str, url: str,
                               ping_timeout: float) -> dict[str, object]:
        return await self._service_request(environment, "service_register", name=name, url=url,
                                           ping_timeout_seconds=ping_timeout)

    async def service_forget(self, environment: str, name: str) -> dict[str, object]:
        return await self._service_request(environment, "service_forget", name=name)

    async def service_describe(self, environment: str, service: str, token: str) -> dict[str, object]:
        return await self._service_request(environment, "service_describe", service=service,
                                           token=token)

    async def service_call(self, environment: str, service: str, tool: str,
                           arguments: dict[str, object], token: str,
                           save_to: dict[str, object] | None = None) -> dict[str, object]:
        extra = {} if save_to is None else {"save_to": save_to}
        return await self._service_request(environment, "service_call", service=service,
                                           tool=tool, arguments=arguments, token=token,
                                           budget=SERVICE_OPERATION_SECONDS, **extra)

    async def _service_request(self, environment: str, operation: str, budget: float = CALL_TIMEOUT_SECONDS,
                               **arguments: object) -> dict[str, object]:
        return await self.request(environment, operation, budget=budget, **arguments)

    async def pirate_list(self, environment: str) -> dict[str, object]:
        return await self._pirate_request(environment, "list_pirates")

    async def pirate_describe(self, environment: str, pirate: str,
                              flavour: str) -> dict[str, object]:
        return await self._pirate_request(environment, "pirate_describe",
                                          pirate=pirate, flavour=flavour)

    async def batch_operations(self, environment: str, file: dict[str, object]) -> list[dict[str, object]]:
        result = await self.request(environment, "batch_operations", file=file)
        operations = result.get("operations")
        if not isinstance(operations, list):
            raise FailureReport("bad_reply", "invalid worker batch file response", component="worker", effects="none")
        return operations

    async def batch(self, environment: str, batch: dict[str, object],
                    service_tokens: dict[str, str] | None = None) -> dict[str, object]:
        extra = {"service_tokens": service_tokens} if service_tokens else {}
        return await self.request(environment, "batch", batch=batch, **extra)

    async def file_call(self, environment: str, operation: str, **arguments) -> dict[str, object]:
        return await self.request(environment, operation, **arguments)

    async def limits(self, environment: str) -> dict[str, object]:
        return await self.request(environment, "limits")

    async def execute(self, environment: str, command: str, cwd: str | None = None,
                      timeout_seconds: float | None = None) -> dict[str, object]:
        return await self.request(environment, "exec", command=command, cwd=cwd,
                                  timeout_seconds=timeout_seconds)

    async def job_start(self, environment: str, command: str | None, cwd: str | None,
                        timeout_seconds: float | None, *,
                        operations: list[dict[str, object]] | None = None,
                        on_error: str = "stop",
                        pirate: dict[str, object] | None = None) -> dict[str, object]:
        return await self.request(environment, "job_start", command=command, cwd=cwd,
                                  timeout_seconds=timeout_seconds,
                                  operations=operations, on_error=on_error, pirate=pirate)

    async def list_jobs(self, environment: str, limit: int = 20) -> dict[str, object]:
        return await self.request(environment, "list_jobs", limit=limit)

    async def job_action(self, environment: str, action: str, job_id: str) -> dict[str, object]:
        return await self.request(environment, action, job_id=job_id)

    async def job_wait(self, environment: str, job_ids: list[str],
                       wait_seconds: float, mode: str = "all") -> dict[str, object]:
        return await self.request(environment, "job_wait", budget=wait_seconds + REPLY_MARGIN_SECONDS,
                                  job_ids=job_ids, wait_seconds=wait_seconds, mode=mode)
