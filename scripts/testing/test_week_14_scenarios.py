import unittest

from scripts.home.playoff_scenarios import PlayoffScenarios


class Week14ScenarioTests(unittest.TestCase):
    def setUp(self):
        self.scenarios = PlayoffScenarios.__new__(PlayoffScenarios)
        self.scenarios.standings = [
            {'team': 'Landry', 'wins': 8, 'score': 1100},
            {'team': 'Chase', 'wins': 4, 'score': 1000},
            {'team': 'Tripp', 'wins': 3, 'score': 990},
            {'team': 'Cade', 'wins': 2, 'score': 950},
        ]
        self.scenarios.matchups = [('Tripp', 'Chase'), ('Cade', 'Landry')]
        self.scenarios.scenarios = [
            {'matchup': {'Tripp': 1, 'Chase': 0, 'Cade': 1, 'Landry': 0}, 'p': 0.6},
            {'matchup': {'Tripp': 0, 'Chase': 1, 'Cade': 1, 'Landry': 0}, 'p': 0.4},
        ]

    def test_bootyman_range_counts_each_matchup_outcome_once(self):
        result = self.scenarios._week_14_scenarios(2, ([], []), bootyman=True)['Tripp']
        self.assertEqual(result['escape_scenarios'][0]['pf_conditions'],
                         ((('Chase', 1001, True),),))
        self.assertEqual(result['clinch_scenarios'][0]['pf_conditions'],
                         ((('Chase', -1000, False),),))
        self.assertAlmostEqual(result['p_clinch'], 0.4)
        self.assertAlmostEqual(result['p_clinch_possible'], 1.0)
        self.assertAlmostEqual(result['p_escape'], 0.0)
        self.assertAlmostEqual(result['p_escape_possible'], 0.6)

    def test_head_to_head_win_can_also_guarantee_the_pf_tiebreak(self):
        self.scenarios.standings[2]['score'] = 1000
        result = self.scenarios._week_14_scenarios(2, ([], []), bootyman=True)['Tripp']
        self.assertEqual(result['escape_scenarios'][0]['pf_conditions'], ())
        self.assertAlmostEqual(result['p_escape'], 0.6)
        self.assertAlmostEqual(result['p_escape_possible'], 0.6)
