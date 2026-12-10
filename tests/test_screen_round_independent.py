import json

import pytest

from bandori_platform import screen_awareness as vision
from bandori_platform.screen_transport import open_screen_request
from tests.test_screen_round import _loopback, _QuietHTTP, pipeline


@pytest.mark.parametrize("mode", ["main", "aux"])
def test_unauthorized_response_is_terminal_without_cross_route_retry(pipeline, monkeypatch, mode):
    scheduler, cfg, _, services, _, _, _, clock, complete = pipeline
    received = []

    class Unauthorized(_QuietHTTP):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((body["model"], self.headers.get("Authorization")))
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b'{"error":"synthetic private provider detail"}')

    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.setattr(vision, "open_screen_request", open_screen_request)
    with _loopback(Unauthorized) as server:
        endpoint = f"http://127.0.0.1:{server.server_port}/v1"
        cfg.set("screen_awareness_model_mode", mode)
        cfg.set("llm_api_url", endpoint)
        cfg.set("llm_aux_api_url", endpoint)
        assert scheduler.trigger_screen_awareness_now()
        assert complete() == ("aux_failed" if mode == "aux" else "main_failed")

    assert received == [(mode, "Bearer aux-key" if mode == "aux" else "Bearer key")]
    assert scheduler.last_attempt_at == clock[0]
    assert not cfg.get("proactive_care_policy")["last_care_at"]
    assert not services.present_screen.called
    assert not scheduler._speak_tts_text.called
    assert "synthetic private provider detail" not in json.dumps(scheduler.screen_status)
    scheduler._maybe_trigger_screen_awareness(clock[0])
    assert scheduler._screen is None


@pytest.mark.parametrize("change", ["disabled", "recipient"])
def test_aux_response_after_permission_or_recipient_change_never_reaches_main(pipeline, change):
    scheduler, cfg, control, services, _, _, requests, clock, complete = pipeline
    cfg.set("screen_awareness_model_mode", "aux")

    def revoke(_model):
        if change == "disabled":
            cfg.set("screen_awareness_enabled", False)
        else:
            cfg.set("llm_api_url", "https://different.invalid/v1")

    control.after = revoke
    assert scheduler.trigger_screen_awareness_now()
    assert complete() == ("disabled" if change == "disabled" else "changed")
    assert [request[0] for request in requests] == ["aux"]
    assert scheduler.last_attempt_at == clock[0]
    assert not cfg.get("proactive_care_policy")["last_care_at"]
    assert not services.present_screen.called
    assert not scheduler._speak_tts_text.called
