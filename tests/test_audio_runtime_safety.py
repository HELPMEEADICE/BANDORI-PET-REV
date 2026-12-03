import os
import io
import struct
import threading
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

import bandori_audio.asr_manager as asr_manager
import bandori_audio.tts_manager as tts_manager
from bandori_audio.tts_manager import TTSPlayer
from bandori_audio.tts_realtime import QWEN_PCM_MEDIA_TYPE


class AudioRuntimeSafetyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_tts_does_not_queue_audio_when_output_stream_cannot_start(self):
        player = TTSPlayer()
        stream = Mock()
        stream.start.side_effect = OSError("device unavailable")
        with patch("bandori_audio.tts_manager._sounddevice", return_value=Mock(RawOutputStream=Mock(return_value=stream))):
            player.enqueue(b"\x00\x01", QWEN_PCM_MEDIA_TYPE)

        stream.close.assert_called_once_with()
        self.assertTrue(player.is_idle())
        self.assertFalse(player._level_timer.isActive())

    def test_tts_pcm_callback_keeps_viseme_across_packets_and_resets_on_stop(self):
        player = TTSPlayer()
        poses = []
        player.mouth_pose_changed.connect(lambda opened, form: poses.append((opened, form)))
        device = Mock()
        pcm = b"\x00\x10" * 1200
        with (
            patch("bandori_audio.tts_manager._sounddevice", return_value=device),
            patch("bandori_audio.tts_manager._soundfile", side_effect=AssertionError("PCM must bypass decoding")),
        ):
            player.enqueue(pcm, QWEN_PCM_MEDIA_TYPE, ("bo", "English", False))
            player.enqueue(pcm, QWEN_PCM_MEDIA_TYPE)
            player.enqueue(pcm, QWEN_PCM_MEDIA_TYPE)

        options = device.RawOutputStream.call_args.kwargs
        self.assertEqual((24000, 1, "float32"), (options["samplerate"], options["channels"], options["dtype"]))
        callback = options["callback"]
        output = bytearray(1200 * 4)
        for _ in range(3):
            callback(output, 1200, None, None)
            self.assertEqual(struct.pack("=f", 0.125) * 1200, output)
            player._emit_level()
        self.assertEqual([0.0, 0.0], [form for _, form in poses[:2]])
        self.assertLessEqual(max(opened for opened, _ in poses[:2]), 0.04)
        self.assertLess(poses[2][1], -0.5)

        self.assertTrue(player.is_idle())
        player.stop()
        device.RawOutputStream.return_value.abort.assert_called_once_with()
        self.assertEqual((0.0, 0.0), poses[-1])
        self.assertFalse(player._level_timer.isActive())
        callback(output, 1200, None, None)
        self.assertEqual(bytes(len(output)), output)

    def test_tts_wav_fallback_reopens_device_for_new_channel_layout(self):
        player = TTSPlayer()
        device = Mock(side_effect=[Mock(), Mock()])
        wav = io.BytesIO()
        with wave.open(wav, "wb") as writer:
            writer.setparams((2, 2, 24000, 0, "NONE", "not compressed"))
            writer.writeframes(struct.pack("<hh", -32768, 16384))

        with patch("bandori_audio.tts_manager._sounddevice", return_value=SimpleNamespace(RawOutputStream=device)):
            player.enqueue(b"\x00\x00", QWEN_PCM_MEDIA_TYPE)
            player.enqueue(wav.getvalue(), "wav", ("you", "English", False))

        self.assertEqual([1, 2], [call.kwargs["channels"] for call in device.call_args_list])
        output = bytearray(16)
        device.call_args.kwargs["callback"](output, 2, None, None)
        self.assertEqual((-1.0, 0.5, 0.0, 0.0), struct.unpack("=4f", output))
        player.stop()

    def test_only_protocol_rejections_cache_streaming_incompatibility(self):
        self.assertTrue(tts_manager._streaming_failure_is_incompatible(400))
        self.assertTrue(tts_manager._streaming_failure_is_incompatible(415))
        self.assertFalse(tts_manager._streaming_failure_is_incompatible(500))
        self.assertFalse(tts_manager._streaming_failure_is_incompatible(None))

    def test_cancelled_install_command_does_not_start_process(self):
        cancelled = threading.Event()
        cancelled.set()

        with patch("bandori_audio.asr_manager.subprocess.Popen") as popen:
            with self.assertRaises(asr_manager.ASRInstallCancelled):
                asr_manager._run_command(
                    ["python", "-m", "pip"],
                    asr_manager.ASR_LOCAL_SERVER_DIR,
                    cancel_event=cancelled,
                )

        popen.assert_not_called()

    def test_app_started_asr_server_receives_main_process_owner(self):
        process = Mock()
        process.poll.return_value = None
        with tempfile.TemporaryDirectory() as temp_dir:
            server_dir = Path(temp_dir)
            python = server_dir / "python"
            server = server_dir / "server.py"
            python.touch()
            server.touch()
            with (
                patch.object(asr_manager, "ASR_LOCAL_SERVER_DIR", server_dir),
                patch("bandori_audio.asr_manager._local_asr_python", return_value=python),
                patch("bandori_audio.asr_manager._is_local_asr_port_open", side_effect=[False, True]),
                patch("bandori_audio.asr_manager.subprocess.Popen", return_value=process) as popen,
                patch.dict(os.environ, {"BANDORI_PET_MAIN_PID": "12345"}, clear=False),
            ):
                ready, _message = asr_manager._launch_local_asr_server_locked()

        self.assertTrue(ready)
        self.assertEqual("12345", popen.call_args.kwargs["env"]["ASR_OWNER_PID"])

    def test_existing_external_asr_server_is_never_started_or_owned(self):
        with (
            patch("bandori_audio.asr_manager._is_local_asr_port_open", return_value=True),
            patch("bandori_audio.asr_manager.subprocess.Popen") as popen,
        ):
            ready, _message = asr_manager._launch_local_asr_server_locked()

        self.assertTrue(ready)
        popen.assert_not_called()

    def test_generated_server_monitors_owner_process(self):
        self.assertIn("ASR_OWNER_PID", asr_manager._LOCAL_ASR_SERVER)
        self.assertIn("_monitor_owner", asr_manager._LOCAL_ASR_SERVER)

    def test_managed_local_asr_is_started_on_demand(self):
        with (
            patch("bandori_audio.asr_manager._local_asr_python") as local_python,
            patch("bandori_audio.asr_manager.ASR_LOCAL_SERVER_DIR") as server_dir,
            patch("bandori_audio.asr_manager._launch_local_asr_server", return_value=(True, "ready")) as launch,
        ):
            local_python.return_value.exists.return_value = True
            (server_dir / "server.py").exists.return_value = True
            asr_manager._ensure_managed_local_asr_running(
                "http://127.0.0.1:8000/v1/audio/transcriptions"
            )

        launch.assert_called_once()

    def test_external_asr_url_is_not_started_or_owned(self):
        with patch("bandori_audio.asr_manager._launch_local_asr_server") as launch:
            asr_manager._ensure_managed_local_asr_running(
                "https://speech.example.com/v1/audio/transcriptions"
            )

        launch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
