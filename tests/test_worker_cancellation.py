import unittest
from unittest.mock import patch

from bandori_llm import native
from bandori_audio.tts_manager import TTSRequestWorker, TTSTranslationWorker
from bandori_services.network_worker import CancelableNetworkWorker
from tests.native_llm import Turn, chat_call, sse


class _ClosableResponse:
    def __init__(self):
        self.closed = False
        self.closes = 0

    def close(self):
        self.closed = True
        self.closes += 1


class WorkerCancellationTests(unittest.TestCase):
    def test_shared_network_worker_closes_active_response(self):
        worker = CancelableNetworkWorker()
        response = _ClosableResponse()
        self.assertTrue(worker._track_response(response))
        worker.requestInterruption()
        worker.cancel()
        self.assertTrue(response.closed)
        self.assertTrue(worker.cancelled())
        self.assertEqual(response.closes, 1)
        self.assertIsNone(worker._active_response)

    def test_cancelled_worker_rejects_a_late_result(self):
        for stream in (False, True):
            worker = CancelableNetworkWorker()
            response = _ClosableResponse()
            request = native.Request("http://127.0.0.1:1/v1", {}, {"stream": stream})

            def open_then_cancel(*_):
                worker.cancel()
                return response

            with patch.object(native, "open_request", side_effect=open_then_cancel):
                self.assertIsNone(worker.open_url(request, 1))
            self.assertTrue(response.closed)
            self.assertIsNone(worker._active_response)

    def test_cancelled_worker_does_not_open_a_new_response(self):
        worker = CancelableNetworkWorker()
        worker.cancel()
        with patch.object(native, "open_request") as send:
            for stream in (False, True):
                request = native.Request("http://127.0.0.1:1/v1", {}, {"stream": stream})
                self.assertIsNone(worker.open_url(request, 1))
        send.assert_not_called()

    def test_speech_workers_close_the_active_response_when_cancelled(self):
        for worker in (TTSRequestWorker(0, 1, "text", "character", {}),
                       TTSTranslationWorker(0, 1, "text", "character", {})):
            response = _ClosableResponse()
            self.assertTrue(worker._track_response(response))
            worker.cancel()
            self.assertTrue(response.closed)

    def test_cancel_stops_remaining_tool_calls_in_same_round(self):
        frame = chat_call("mcp__pet__bandori_health", call_id="first")
        calls = frame["choices"][0]["delta"]["tool_calls"]
        calls.append(dict(calls[0], id="second", index=1))
        turn = Turn(sse(frame), mcp="stall")
        self.assertEqual(turn.terminal, "cancelled")
        self.assertEqual(turn.mcp_calls, 1)
        self.assertLess(turn.cancel_ms, 1000)
        self.assertFalse(turn.messages)


if __name__ == "__main__":
    unittest.main()
