import unittest
from unittest.mock import patch

from bandori_services.network_worker import CancelableNetworkWorker
from settings_window.workers import FetchModelsWorker, TestConnectionWorker as ConnectionWorker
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
        for worker in (FetchModelsWorker("http://127.0.0.1:1/v1", ""),
                       ConnectionWorker("http://127.0.0.1:1/v1", "", "mock")):
            response = _ClosableResponse()

            def open_then_cancel(*_):
                worker.cancel()
                return response

            with patch("settings_window.workers._pet_llm.ProfileProbe", side_effect=open_then_cancel):
                worker.run()
            self.assertTrue(response.closed)
            self.assertEqual(response.closes, 1)
            self.assertIsNone(worker._active_response)

    def test_cancelled_worker_does_not_open_a_new_response(self):
        with patch("settings_window.workers._pet_llm.ProfileProbe") as send:
            for worker in (FetchModelsWorker("http://127.0.0.1:1/v1", ""),
                           ConnectionWorker("http://127.0.0.1:1/v1", "", "mock")):
                worker.cancel()
                worker.run()
        send.assert_not_called()

    def test_cancelled_preview_does_not_open_a_speech_request(self):
        from bandori_audio.preview import SpeechPreview
        worker = SpeechPreview("text", "character", {}, None)
        worker.cancel()
        with patch("bandori_audio.preview._offline") as offline:
            worker.run()
        offline.assert_not_called()
        self.assertTrue(worker.cancelled())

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
