import unittest

from emoji_games import GAMES, ROLL_OPTIONS
from game_admin import GAME_LABELS


class AutomaticGameRulesTests(unittest.TestCase):
    def test_automatic_games_are_available_in_admin_settings(self):
        for key in ("slots",):
            self.assertIn(key, GAMES)
            self.assertIn(key, GAME_LABELS)

    def test_slot_machine_uses_telegram_slot_dice(self):
        self.assertEqual(GAMES["slots"][0], "🎰")
        self.assertEqual(GAMES["slots"][2], 64)


if __name__ == "__main__":
    unittest.main()
