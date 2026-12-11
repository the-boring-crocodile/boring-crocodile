import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
import unittest
from boring_crocodile.worker_client import Dispatch, WorkerClient, foreground_dispatch
from boring_crocodile.outcomes import FailureReport, RefusalError

class TransportBounds(unittest.IsolatedAsyncioTestCase):
    async def test_permission_failure_means_no_request_sent(self):
        client = WorkerClient({"test": SimpleNamespace(socket_path="/synthetic/socket")})
        with patch("asyncio.open_unix_connection", AsyncMock(side_effect=PermissionError)):
            with pytest.raises(RefusalError, match="nothing was sent"):
                await client.request("test", "limits")

    async def test_connect_timeout_after_prior_effect_retains_worker_refusal(self):
        client = WorkerClient({"test": SimpleNamespace(socket_path="/synthetic/socket")})

        async def connecting(*args):
            await asyncio.Event().wait()

        reset = foreground_dispatch.set(Dispatch(may_have_effects=True))
        try:
            with patch("asyncio.open_unix_connection", connecting), \
                 patch("boring_crocodile.worker_client.REPLY_MARGIN_SECONDS", 0):
                with self.assertRaises(FailureReport) as caught:
                    await client.request("test", "service_describe", budget=.02)
        finally:
            foreground_dispatch.reset(reset)
        detail = caught.exception.data
        self.assertEqual((detail["code"], detail["effects"]), ("timeout", "unknown"))
        worker = detail["worker_outcome"]
        self.assertIn("before worker dispatch", worker["message"])
        self.assertEqual((worker["status"], worker["component"], worker["effects"]),
                         ("refused", "worker", "none"))

    async def test_slow_socket_close_preserves_complete_result_or_refusal(self):
        client = WorkerClient({"test": SimpleNamespace(socket_path="/synthetic/socket")})

        async def closing():
            await asyncio.Event().wait()

        refusal = {"status": "refused", "code": "busy", "message": "occupied"}
        for frame in ({"ok": True, "result": {"ready": True}}, {"ok": False, "refusal": refusal}):
            with self.subTest(frame=frame):
                writer = SimpleNamespace(close=Mock(), wait_closed=AsyncMock(side_effect=closing))
                with patch("asyncio.open_unix_connection", AsyncMock(return_value=(object(), writer))), \
                     patch("boring_crocodile.worker_client.write_frame", AsyncMock()), \
                     patch("boring_crocodile.worker_client.read_frame", AsyncMock(return_value=frame)), \
                     patch("boring_crocodile.worker_client.REPLY_MARGIN_SECONDS", 0):
                    if frame["ok"]:
                        self.assertEqual(await client.request("test", "limits", budget=.2), frame["result"])
                    else:
                        with self.assertRaises(RefusalError) as caught:
                            await client.request("test", "limits", budget=.2)
                        self.assertEqual(caught.exception.data, refusal)
                writer.close.assert_called_once()
                writer.wait_closed.assert_not_awaited()

    async def test_invalid_response_frames_have_bad_reply_and_unknown_effects(self):
        import struct
        import tempfile
        from pathlib import Path
        from boring_worker_kit.framing import MAX_FRAME_BYTES, read_frame
        for frame in (struct.pack("!I", 1) + b"{", struct.pack("!I", MAX_FRAME_BYTES + 1)):
            with self.subTest(frame=frame), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "worker.sock"
                async def handle(reader, writer):
                    try:
                        await read_frame(reader)
                        writer.write(frame)
                        await writer.drain()
                    finally:
                        writer.close()
                        await writer.wait_closed()
                server = await asyncio.start_unix_server(handle, path)
                try:
                    client = WorkerClient({"test": SimpleNamespace(socket_path=path)})
                    with self.assertRaises(FailureReport) as caught:
                        await client.request("test", "limits")
                    self.assertEqual(caught.exception.data["status"], "failed")
                    self.assertEqual(caught.exception.code, "bad_reply")
                    self.assertEqual(caught.exception.data["effects"], "unknown")
                finally:
                    server.close()
                    await server.wait_closed()

    async def test_silent_worker_has_a_bounded_unknown_outcome(self):
        client = WorkerClient({"test": SimpleNamespace(socket_path="/synthetic/socket")})
        writer = SimpleNamespace(close=Mock(), wait_closed=AsyncMock())
        async def silent(*args):
            await asyncio.Event().wait()
        with patch("asyncio.open_unix_connection", AsyncMock(return_value=(object(), writer))), \
             patch("boring_crocodile.worker_client.write_frame", AsyncMock()), \
             patch("boring_crocodile.worker_client.read_frame", silent), \
             patch("boring_crocodile.worker_client.REPLY_MARGIN_SECONDS", 0):
            with pytest.raises(FailureReport, match="may have run"):
                await asyncio.wait_for(client.request("test", "limits", budget=.03), .3)
        writer.close.assert_called_once()
        writer.wait_closed.assert_not_awaited()  # the reply deadline already expired
