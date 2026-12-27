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

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

import bandori_audio.asr_manager as asr_manager
import bandori_audio.tts_manager as tts_manager
from bandori_audio.tts_manager import TTSPlayer
from bandori_audio.tts_realtime import QWEN_PCM_MEDIA_TYPE


class AudioRuntimeSafetyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_asr_qt_interruption_stops_native_recorder_and_delivers_wav(self):
        entered = threading.Event()
        stopped = threading.Event()

        def record(rate, duration, level_changed):
            level_changed(0.25)
            entered.set()
            if not stopped.wait(5):
                raise RuntimeError("Qt interruption did not reach native recorder")
            return b"wav"

        recorder = Mock(record=Mock(side_effect=record),
                        request_stop=Mock(side_effect=stopped.set))
        worker = asr_manager.ASRRecorderWorker({"asr_sample_rate": 48000, "asr_max_record_seconds": 2.5})
        ready, levels, errors = [], [], []
        worker.audio_ready.connect(lambda *result: ready.append(result), Qt.ConnectionType.DirectConnection)
        worker.level_changed.connect(levels.append, Qt.ConnectionType.DirectConnection)
        worker.error.connect(errors.append, Qt.ConnectionType.DirectConnection)
        with patch("bandori_core._pet_audio.NativeRecorder", return_value=recorder):
            worker.start()
            started = entered.wait(5)
            worker.requestInterruption()
            self.assertTrue(worker.wait(7000))
        self.assertTrue(started)
        self.assertEqual((48000, 2.5), recorder.record.call_args.args[:2])
        recorder.request_stop.assert_called_once_with()
        self.assertEqual(([0.25], [(b"wav", "audio/wav")], []), (levels, ready, errors))

        request = asr_manager.ASRRequestWorker(*ready[0], {"asr_api_url": "https://asr.example/v1",
                                                          "asr_language": "zh"})
        result = []
        request.text_ready.connect(result.append)
        session = Mock()
        session.post.return_value.json.return_value = {"text": " 识别结果 "}
        with patch.object(asr_manager, "_requests", return_value=SimpleNamespace(Session=lambda: session)):
            request.run()
        session.post.assert_called_once_with(
            "https://asr.example/v1/audio/transcriptions", headers={},
            data={"model": "whisper-large-v3", "language": "zh"},
            files={"file": ("speech.wav", b"wav", "audio/wav")}, timeout=60.0,
        )
        self.assertEqual(["识别结果"], result)

    def test_asr_empty_recording_emits_error_and_no_wav(self):
        worker = asr_manager.ASRRecorderWorker()
        ready, errors = [], []
        worker.audio_ready.connect(lambda *result: ready.append(result))
        worker.error.connect(errors.append)
        with patch("bandori_core._pet_audio.NativeRecorder", return_value=Mock(record=Mock(return_value=None))):
            worker.run()
        self.assertEqual([], ready)
        self.assertEqual(["没有录到可识别的音频。"], errors)

    def test_tts_does_not_queue_audio_when_output_library_cannot_load(self):
        player = TTSPlayer()
        errors = []
        player.error.connect(errors.append)
        with tempfile.TemporaryDirectory() as temp, patch("sounddevice._libname", str(Path(temp) / "missing-portaudio")):
            player.enqueue(b"\x00\x01", QWEN_PCM_MEDIA_TYPE)

        self.assertEqual(1, len(errors))
        self.assertTrue(errors[0].startswith("TTS playback failed:"))
        self.assertTrue(player.is_idle())
        self.assertFalse(player._level_timer.isActive())

    def test_reminder_lip_binding_owns_its_clock_and_releases_each_session(self):
        from bandori_core._pet_audio import NativeOutput
        from bandori_core._pet_ipc import NativeQueue

        player = NativeOutput()
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "reminder.shm"
            for character in ("", "bad\tname", "bad\nname", "bad\rname"):
                with self.assertRaises(ValueError):
                    player.bind_lips(path, "oneshot-test", character)
            for _ in range(10):
                queue = NativeQueue.create(path, 8, 512)
                player.bind_lips(path, "oneshot-test", "香澄")
                with self.assertRaisesRegex(RuntimeError, "clocked in Rust"):
                    player.tick()
                player.finish_input()
                player.reset()
                self.assertEqual([], queue.read_available())
                queue.close()
                self.assertFalse(path.exists())
            self.assertEqual((0, 0, 0, False), player.tick())

    def test_reminder_device_failure_does_not_leave_a_timer_or_lip_worker(self):
        from bandori_core._pet_ipc import NativeQueue

        player = TTSPlayer()
        errors = []
        player.error.connect(errors.append)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "reminder.shm"
            queue = NativeQueue.create(path, 8, 512)
            with (patch("sounddevice._libname", str(Path(temp) / "missing-portaudio")),
                  patch("bandori_core.mapped_memory.queue_file_path", return_value=path)):
                player.enqueue(b"\x00\x01", QWEN_PCM_MEDIA_TYPE, character="香澄")
            self.assertEqual(1, len(errors))
            self.assertTrue(errors[0].startswith("TTS playback failed:"))
            self.assertTrue(player.is_idle())
            self.assertFalse(player._level_timer.isActive())
            self.assertEqual([], queue.read_available())
            queue.close()
            self.assertFalse(path.exists())

    def test_tts_qt_signals_follow_native_lip_sync_and_completion(self):
        player = TTSPlayer()
        poses = []
        finished = []
        player.mouth_pose_changed.connect(lambda opened, form: poses.append((opened, form)))
        player.playback_finished.connect(lambda: finished.append(True))
        player._playback = Mock(layout=Mock(return_value=(24000, 1)), enqueue=Mock(return_value=True),
                                tick=Mock(side_effect=[(0.4, 0.2, -0.5, False), (0, 0, 0, True)]))
        lip_sync = ("bo", "English", False)
        player.enqueue(b"\x00\x10" * 1200, QWEN_PCM_MEDIA_TYPE, lip_sync)
        self.assertEqual((24000, 1), player._playback.enqueue.call_args.args[0].layout)
        self.assertEqual(lip_sync, player._playback.enqueue.call_args.args[1])
        self.assertTrue(player._level_timer.isActive())
        player._emit_level()
        player._emit_level()
        self.assertEqual([(0.2, -0.5), (0.0, 0.0)], poses)
        self.assertEqual([True], finished)
        player.stop()
        player._playback.reset.assert_called_once_with()
        self.assertEqual((0.0, 0.0), poses[-1])
        self.assertFalse(player._level_timer.isActive())

    def test_tts_wav_fallback_resets_before_switching_device_layout(self):
        player = TTSPlayer()
        observed = []
        player._playback = Mock(
            layout=Mock(side_effect=[None, (24000, 1)]),
            reset=Mock(side_effect=lambda: observed.append("reset")),
            enqueue=Mock(side_effect=lambda packet, _: observed.append(packet.layout) or True),
        )
        wav = io.BytesIO()
        with wave.open(wav, "wb") as writer:
            writer.setparams((2, 2, 48000, 0, "NONE", "not compressed"))
            writer.writeframes(struct.pack("<hh", -32768, 16384))

        player.enqueue(b"\x00\x00", QWEN_PCM_MEDIA_TYPE)
        player.enqueue(wav.getvalue(), "wav", ("you", "English", False))

        self.assertEqual([(24000, 1), "reset", (48000, 2)], observed)
        player.stop()

    def test_tts_native_decoding_matches_companion_wav_and_ogg_contract(self):
        import numpy as np
        import soundfile
        from bandori_companion.companion_server import CompanionServer
        from bandori_core._pet_audio import prepare_playback

        rate = 48000
        tone = np.sin(np.arange(4800) / 16).astype("float32") * 0.125
        stereo = np.column_stack((tone, -tone))
        for format, subtype in [("WAV", "PCM_16"), ("OGG", "VORBIS"), ("OGG", "OPUS")]:
            if subtype not in soundfile.available_subtypes(format):
                continue
            with self.subTest(format=format, subtype=subtype):
                buffer = io.BytesIO()
                soundfile.write(buffer, stereo, rate, format=format, subtype=subtype)
                audio = buffer.getvalue()
                expected, expected_rate = soundfile.read(io.BytesIO(audio), dtype="float32", always_2d=True)
                pcm = (np.clip(expected, -1, 1) * 32767).astype("<i2").tobytes()
                self.assertEqual((expected_rate, 2), prepare_playback(audio).layout)
                self.assertEqual((pcm, expected_rate, 2), CompanionServer._decode_pcm16(audio))
        with self.assertRaises(ValueError):
            prepare_playback(b"invalid audio")
        with self.assertRaisesRegex(ValueError, "Incomplete PCM16"):
            prepare_playback(b"\xff", 24000)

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
