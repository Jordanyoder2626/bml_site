import unittest
from types import SimpleNamespace
from unittest.mock import patch

from databases.updates import update_season_sims as sims


class PostseasonTests(unittest.TestCase):
    def test_regular_season_cutoff(self):
        for week, expected in [(14, 13), (15, 14), (16, 14), (17, 14), (18, 14)]:
            params = sims._set_sim_week(SimpleNamespace(regular_season_end=14), week)
            self.assertEqual(params.as_of_week, expected)
            self.assertEqual(params.weeks_left, 14 - expected)

    def test_no_postseason_lineup_fallback(self):
        params = SimpleNamespace(current_week=14, regular_season_end=14)
        with self.assertRaises(ValueError):
            sims._fill_missing_lineup_weeks({15: {'A': {}}}, params)

    @patch.object(sims, '_sim_playoff_game', side_effect=lambda a, b, week, lineups: b)
    def test_week_15_byes(self, simulate):
        result = sims._simulate_bml_playoffs(list('ABCDE'), 15, {}, {})
        self.assertEqual(result, (['E', 'C'], ['C']))
        self.assertEqual([call.args[2] for call in simulate.call_args_list], [15, 16, 16, 17])

    @patch.object(sims, '_sim_playoff_game', return_value='E')
    def test_only_final_is_simulated_in_week_17(self, simulate):
        games = {
            (15, frozenset('DE')): {'D': 90, 'E': 100},
            (15, frozenset('IJ')): {'I': 180, 'J': 200},
            (16, frozenset('AE')): {'A': 90, 'E': 100},
            (16, frozenset('BC')): {'B': 105, 'C': 100},
        }
        result = sims._simulate_bml_playoffs(list('ABCDE'), 17, {}, games)
        self.assertEqual(result, (['E', 'B'], ['E']))
        simulate.assert_called_once_with('E', 'B', 17, {})
