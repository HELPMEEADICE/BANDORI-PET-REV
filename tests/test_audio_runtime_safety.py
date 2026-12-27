import os
import io
import struct
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

import bandori_audio.tts_manager as tts_manager
from bandori_audio.tts_manager import TTSPlayer
from bandori_audio.tts_realtime import QWEN_PCM_MEDIA_TYPE


class AudioRuntimeSafetyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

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


if __name__ == "__main__":
    unittest.main()
