"""Development ABI parity for the Rust decoder and native device clock."""
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bandori_core._pet_audio import NativeOutput, prepare_playback


class AudioRuntimeSafetyTest(unittest.TestCase):
    def test_tts_does_not_queue_audio_when_output_library_cannot_load(self):
        player = NativeOutput()
        with tempfile.TemporaryDirectory() as temp, patch("sounddevice._libname", str(Path(temp) / "missing-portaudio")):
            with self.assertRaises(RuntimeError):
                player.enqueue(prepare_playback(b"\x00\x01", 24000), None)
        self.assertTrue(player.is_idle())
        self.assertIsNone(player.layout())

    def test_reminder_lip_binding_owns_its_clock_and_releases_each_session(self):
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

        player = NativeOutput()
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "reminder.shm"
            queue = NativeQueue.create(path, 8, 512)
            try:
                player.bind_lips(path, "oneshot-test", "香澄")
                with patch("sounddevice._libname", str(Path(temp) / "missing-portaudio")):
                    with self.assertRaises(RuntimeError):
                        player.enqueue(prepare_playback(b"\x00\x01", 24000), None)
                player.reset()
                self.assertTrue(player.is_idle())
                self.assertIsNone(player.layout())
                self.assertEqual((0, 0, 0, False), player.tick())
                self.assertEqual([], queue.read_available())
            finally:
                player.reset()
                queue.close()
            self.assertFalse(path.exists())

    def test_tts_native_decoding_matches_companion_wav_and_ogg_contract(self):
        import numpy as np
        import soundfile
        from bandori_core._pet_audio import decode_pcm16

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
                self.assertEqual((pcm, expected_rate, 2), decode_pcm16(audio))
        with self.assertRaises(ValueError):
            prepare_playback(b"invalid audio")
        with self.assertRaisesRegex(ValueError, "Incomplete PCM16"):
            prepare_playback(b"\xff", 24000)

if __name__ == "__main__":
    unittest.main()
