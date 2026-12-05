import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from audio_engine import AppAudioState, DuckifyEngine
from config_manager import ConfigManager, DuckifyConfig


class DuckReleaseDelayTests(unittest.TestCase):
    def setUp(self):
        self.config = DuckifyConfig(
            priority_order=["voice.exe", "music.exe"],
            ducked_volume=0.25,
            duck_sensitivity=0.1,
            duck_release_delay_ms=1000,
        )
        self.engine = object.__new__(DuckifyEngine)
        self.engine.config_manager = SimpleNamespace(config=self.config)
        self.engine._apps = {
            "voice.exe": AppAudioState(app_name="voice.exe", peak_level=0.2),
            "music.exe": AppAudioState(app_name="music.exe"),
        }
        self.grouped_sessions = {
            "voice.exe": [object()],
            "music.exe": [object()],
        }

    def evaluate(self, now):
        self.engine._evaluate_priority_ducking(self.grouped_sessions, now)

    def test_release_delay_holds_target_until_elapsed(self):
        music = self.engine._apps["music.exe"]
        self.evaluate(10.0)
        self.assertEqual(music.target_multiplier, 0.25)
        self.assertTrue(music.is_being_ducked)

        self.engine._apps["voice.exe"].peak_level = 0.0
        self.evaluate(11.0)
        self.assertEqual(music.target_multiplier, 0.25)
        self.assertEqual(music.duck_release_until, 12.0)
        self.assertEqual(music.status_label, "Release Delay (25%)")

        self.evaluate(11.999)
        self.assertEqual(music.target_multiplier, 0.25)
        self.evaluate(12.0)
        self.assertEqual(music.target_multiplier, 1.0)
        self.assertEqual(music.duck_release_until, 0.0)

    def test_retrigger_cancels_pending_release_and_restarts_delay(self):
        music = self.engine._apps["music.exe"]
        self.evaluate(10.0)
        self.engine._apps["voice.exe"].peak_level = 0.0
        self.evaluate(11.0)

        self.engine._apps["voice.exe"].peak_level = 0.2
        self.evaluate(11.5)
        self.assertTrue(music.is_being_ducked)
        self.assertEqual(music.duck_release_until, 0.0)

        self.engine._apps["voice.exe"].peak_level = 0.0
        self.evaluate(12.0)
        self.assertEqual(music.target_multiplier, 0.25)
        self.assertEqual(music.duck_release_until, 13.0)

    def test_zero_delay_releases_immediately(self):
        music = self.engine._apps["music.exe"]
        self.config.duck_release_delay_ms = 0
        self.evaluate(10.0)
        self.engine._apps["voice.exe"].peak_level = 0.0
        self.evaluate(11.0)
        self.assertEqual(music.target_multiplier, 1.0)

    def test_delay_setting_persists_and_old_configs_default_to_zero(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = os.path.join(temp_dir, "config.json")
            manager = ConfigManager(config_path)
            self.assertEqual(manager.config.duck_release_delay_ms, 0)

            manager.config.duck_release_delay_ms = 1250
            manager.save()
            self.assertEqual(
                ConfigManager(config_path).config.duck_release_delay_ms, 1250
            )

            with open(config_path, "r", encoding="utf-8") as config_file:
                saved_config = json.load(config_file)
            saved_config.pop("duck_release_delay_ms")
            with open(config_path, "w", encoding="utf-8") as config_file:
                json.dump(saved_config, config_file)
            self.assertEqual(
                ConfigManager(config_path).config.duck_release_delay_ms, 0
            )


if __name__ == "__main__":
    unittest.main()
