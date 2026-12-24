import unittest

from emoji_games import GAMES, generate_auto_outcomes, ROLL_OPTIONS
from game_admin import GAME_LABELS


class AutomaticGameRulesTests(unittest.TestCase):
    def test_coin_generates_requested_number_of_flips(self):
        for count in ROLL_OPTIONS:
            outcomes = generate_auto_outcomes("coin", count)
            self.assertEqual(len(outcomes), count)
            self.assertTrue(all(value in (0, 1) for value in outcomes))

    def test_race_generates_requested_number_of_steps(self):
        for count in ROLL_OPTIONS:
            outcomes = generate_auto_outcomes("race", count)
            self.assertEqual(len(outcomes), count)
            self.assertTrue(all(1 <= value <= 6 for value in outcomes))

    def test_automatic_games_are_available_in_admin_settings(self):
        for key in ("coin", "race", "slots"):
            self.assertIn(key, GAMES)
            self.assertIn(key, GAME_LABELS)

    def test_slot_machine_uses_telegram_slot_dice(self):
        self.assertEqual(GAMES["slots"][0], "🎰")
        self.assertEqual(GAMES["slots"][2], 64)

    def test_automatic_games_reject_invalid_roll_counts(self):
        for count in (0, -1, 1.5):
            with self.subTest(count=count):
                with self.assertRaises(ValueError):
                    generate_auto_outcomes("coin", count)

    def test_automatic_generator_rejects_unknown_game(self):
        with self.assertRaises(ValueError):
            generate_auto_outcomes("slots", 3)


if __name__ == "__main__":
    unittest.main()
