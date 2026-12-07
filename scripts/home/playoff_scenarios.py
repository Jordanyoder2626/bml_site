from itertools import combinations, product

from scripts.utils.database import Database
from scripts.utils import constants
from scripts.utils import league_rules


class PlayoffScenarios:
    def __init__(self, data, params, teams):
        self.data = data
        self.params = params
        self.teams = teams

        self.season = constants.SEASON
        self.team_names = league_rules.active_team_names()

        self.standings = self._load_standings()
        self.betting_table = self._load_betting_table()
        self.schedule = self._load_schedule()
        self.matchups = self.schedule.get(self.params.current_week, [])
        self.scenarios = self._get_scenarios()

    @staticmethod
    def _sort_standings(standings: list[dict]) -> list[dict]:
        return league_rules.order_playoff_standings(
            records=standings,
            wins_key='wins',
            points_key='score',
            playoff_teams=5
        )

    @staticmethod
    def _sort_bootyman_standings(standings: list[dict]) -> list[dict]:
        return league_rules.order_bootyman_standings(
            records=standings,
            wins_key='wins',
            points_key='score'
        )

    def _load_standings(self) -> list[dict]:
        df = Database(
            table='matchups',
            season=self.season,
            week=min(self.params.as_of_week, self.params.regular_season_end)
        ).retrieve_data(how='season')
        df = df[df.team.isin(self.team_names)]
        if df.empty:
            return []

        df['wins'] = df.matchup_result

        standings = (
            df[['team', 'score', 'wins']]
            .groupby('team')
            .sum()
            .reset_index()
        )
        standings['losses'] = df.week.max() - standings.wins

        return self._sort_standings(standings.to_dict(orient='records'))

    def _load_betting_table(self) -> list[dict]:
        df = (
            Database(
                table='betting_table',
                season=self.season,
                week=self.params.current_week
            )
            .retrieve_data(how='week')
            .sort_values('created')
        )
        if not df.empty:
            df = df.groupby('team', as_index=False).tail(1)
        df = df[df.team.isin(self.team_names)]
        return df[['team', 'matchup_id', 'p_win']].to_dict(orient='records')

    def _teamid_to_display(self, teamid: int) -> str:
        return constants.TEAM_IDS[
            self.teams.teamid_to_primowner[teamid]
        ]['name']['display']

    def _load_schedule(self) -> dict[int, list[tuple[str, str]]]:
        schedule = {}

        for matchup in self.data.matchups()['schedule']:
            week = matchup['matchupPeriodId']
            if not self.params.as_of_week < week <= self.params.regular_season_end:
                continue
            if 'away' not in matchup:
                continue

            home = self._teamid_to_display(teamid=matchup['home']['teamId'])
            away = self._teamid_to_display(teamid=matchup['away']['teamId'])

            if home not in self.team_names or away not in self.team_names:
                continue
            schedule.setdefault(week, []).append((home, away))

        return schedule

    def _scheduled_status(self, standings: list[dict], slots: int,
                          bootyman: bool = False) -> tuple[list[str], list[str]] | None:
        # Wins and losses come from SQL as floats, but their sum is a week count.
        completed = int(max(row['wins'] + row['losses'] for row in standings))
        names = {row['team'] for row in standings}
        remaining = []
        for week in range(completed + 1, self.params.regular_season_end + 1):
            matchups = self.schedule.get(week, [])
            participants = [team for matchup in matchups for team in matchup]
            if set(participants) != names or len(participants) != len(names):
                return None
            remaining.extend(matchups)
        return league_rules.scheduled_postseason_status(
            standings, remaining, slots, bootyman=bootyman,
            points_pending=completed > self.params.as_of_week
        )

    def _get_scenarios(self) -> list[dict]:
        participants = [team for matchup in self.matchups for team in matchup]
        if set(participants) != set(self.team_names) or len(participants) != len(self.team_names):
            return []

        h2h_outcomes = list(product([0, 1], repeat=len(self.matchups)))
        all_scenarios = []

        for h2h in h2h_outcomes:
            week_winners = {
                'matchup': {name: 0 for name in self.team_names},
            }

            for i, (home, away) in enumerate(self.matchups):
                winner = home if h2h[i] == 0 else away
                week_winners['matchup'][winner] += 1

            week_winners['p'] = self._matchup_weight(week_winners)
            all_scenarios.append(week_winners)

        return all_scenarios

    def _matchup_weight(self, scenario: dict[str, dict]) -> float:
        matchup_prob = 1.0

        for home, away in self.matchups:
            home_wins = scenario['matchup'][home] == 1
            home_probs = [
                o for o in self.betting_table
                if o['team'] == home
            ]
            home_prob = home_probs[0]['p_win'] if home_probs else 0.5
            matchup_prob *= home_prob if home_wins else (1 - home_prob)

        return matchup_prob

    def get_teams(self, standings: list[dict], seed: int) -> tuple[list[str], list[str]]:
        standings = self._sort_standings(standings)
        if not standings:
            return [], []

        scheduled = self._scheduled_status(standings, seed)
        if scheduled is not None:
            return scheduled

        games_played = standings[0]['wins'] + standings[0]['losses']
        weeks_left = self.params.regular_season_end - games_played

        if seed == 3:
            statuses = {
                row['team']: league_rules.bye_status(standings, row['team'], weeks_left)
                for row in standings
            }
            return ([team for team, status in statuses.items() if status == 'c'],
                    [team for team, status in statuses.items() if status == 'x'])

        clinched = {}
        eliminated = {}
        clinch_idx = min(seed, len(standings) - 1)
        eliminated_idx = min(seed - 1, len(standings) - 1)

        for team in standings:
            clinched[team['team']] = (
                team['wins'] - standings[clinch_idx]['wins'] > weeks_left
            )
            eliminated[team['team']] = (
                standings[eliminated_idx]['wins'] - team['wins'] > weeks_left
            )

        return (
            [team for team, value in clinched.items() if value],
            [team for team, value in eliminated.items() if value]
        )

    def get_new_clinches(self, seed: int) -> dict:
        if not self.standings or not self.scenarios:
            return {}

        if self.params.current_week == self.params.regular_season_end == 14:
            return self._week_14_scenarios(seed, self.get_teams(self.standings, seed))

        clinched, eliminated = self.get_teams(
            standings=self.standings,
            seed=seed
        )
        results = {
            name: {
                'clinched': 0,
                'eliminated': 0,
                'p_clinch': 0,
                'p_elim': 0,
                'clinch_scenarios': [],
                'elim_scenarios': []
            }
            for name in self.team_names
        }

        for scenario in self.scenarios:
            new_standings = []

            for team in self.standings:
                name = team['team']
                new_wins = team['wins'] + scenario['matchup'][name]
                new_standings.append({
                    'team': name,
                    'wins': new_wins,
                    'losses': (self.params.as_of_week + 1) - new_wins,
                    'score': round(team['score'], 2),
                })

            new_clinched, new_elim = self.get_teams(
                standings=new_standings,
                seed=seed
            )
            new_clinched = [team for team in new_clinched if team not in clinched]
            new_elim = [team for team in new_elim if team not in eliminated]

            for team in self.team_names:
                if team in new_clinched:
                    results[team]['clinched'] += 1
                    results[team]['p_clinch'] += scenario['p']
                    results[team]['clinch_scenarios'].append(scenario)

                if team in new_elim:
                    results[team]['eliminated'] += 1
                    results[team]['p_elim'] += scenario['p']
                    results[team]['elim_scenarios'].append(scenario)

        return {
            team: result
            for team, result in results.items()
            if result['clinched'] > 0 or result['eliminated'] > 0
        }

    def get_bootyman_status(self, standings: list[dict]) -> tuple[list[str], list[str]]:
        standings = self._sort_bootyman_standings(standings)
        if len(standings) < 3:
            return [], []

        scheduled = self._scheduled_status(standings, 2, bootyman=True)
        if scheduled is not None:
            return scheduled

        games_played = standings[0]['wins'] + standings[0]['losses']
        weeks_left = self.params.regular_season_end - games_played

        clinched = {}
        escaped = {}
        second_worst = standings[1]
        third_worst = standings[2]

        for team in standings:
            clinched[team['team']] = (
                third_worst['wins'] - team['wins'] > weeks_left
            )
            escaped[team['team']] = (
                team['wins'] - second_worst['wins'] > weeks_left
            )

        return (
            [team for team, value in clinched.items() if value],
            [team for team, value in escaped.items() if value]
        )

    def get_new_bootyman_scenarios(self) -> dict:
        if not self.standings or not self.scenarios:
            return {}

        if self.params.current_week == self.params.regular_season_end == 14:
            return self._week_14_scenarios(
                2, self.get_bootyman_status(self.standings), bootyman=True
            )

        clinched, escaped = self.get_bootyman_status(
            standings=self.standings
        )
        results = {
            name: {
                'clinched': 0,
                'escaped': 0,
                'p_clinch': 0,
                'p_escape': 0,
                'clinch_scenarios': [],
                'escape_scenarios': []
            }
            for name in self.team_names
        }

        for scenario in self.scenarios:
            new_standings = []

            for team in self.standings:
                name = team['team']
                new_wins = team['wins'] + scenario['matchup'][name]
                new_standings.append({
                    'team': name,
                    'wins': new_wins,
                    'losses': (self.params.as_of_week + 1) - new_wins,
                    'score': round(team['score'], 2),
                })

            new_clinched, new_escaped = self.get_bootyman_status(
                standings=new_standings
            )
            new_clinched = [team for team in new_clinched if team not in clinched]
            new_escaped = [team for team in new_escaped if team not in escaped]

            for team in self.team_names:
                if team in new_clinched:
                    results[team]['clinched'] += 1
                    results[team]['p_clinch'] += scenario['p']
                    results[team]['clinch_scenarios'].append(scenario)

                if team in new_escaped:
                    results[team]['escaped'] += 1
                    results[team]['p_escape'] += scenario['p']
                    results[team]['escape_scenarios'].append(scenario)

        return {
            team: result
            for team, result in results.items()
            if result['clinched'] > 0 or result['escaped'] > 0
        }

    def _week_14_scenarios(self, slots: int, already_decided: tuple[list[str], list[str]],
                           bootyman: bool = False) -> dict:
        events = ('clinch', 'escape' if bootyman else 'elim')
        order = self._sort_bootyman_standings if bootyman else self._sort_standings
        points = {row['team']: round(row['score'] * 100) for row in self.standings}
        # Python's stable sort preserves this order on an exact PF tie.
        priority = {team: index for index, team in enumerate(points)}
        results = {}
        for scenario in self.scenarios:
            wins = {
                row['team']: row['wins'] + scenario['matchup'][row['team']]
                for row in self.standings
            }
            games = [
                (home, away) if scenario['matchup'][home] else (away, home)
                for home, away in self.matchups
            ]
            for team in wins:
                if any(team in group for group in already_decided):
                    continue
                thresholds = {
                    rival: points[rival] - points[team] + (priority[team] > priority[rival])
                    for rival in wins if rival != team and wins[rival] == wins[team]
                }
                # Each threshold is the minimum weekly margin for the target
                # to finish ahead of that rival on season PF.
                rivals = tuple(thresholds)
                feasible = {event: [] for event in events}
                for size in range(len(rivals) + 1):
                    for ahead in combinations(rivals, size):
                        ahead = frozenset(ahead)
                        lower = {team: 0, **{rival: 1 - thresholds[rival]
                                            for rival in rivals if rival not in ahead}}
                        upper = {team: 0, **{rival: -thresholds[rival] for rival in ahead}}
                        if any(upper.get(winner, float('inf')) <= lower.get(loser, float('-inf'))
                               for winner, loser in games):
                            continue
                        standings = [
                            {'team': name, 'wins': wins[name],
                             'score': 0 if name == team else -1 if name in ahead else 1}
                            for name in wins
                        ]
                        qualified = any(row['team'] == team for row in order(standings)[:slots])
                        event = events[0] if qualified else events[1]
                        feasible[event].append(ahead)

                result = results.setdefault(team, {})
                for event, masks in feasible.items():
                    if not masks:
                        continue
                    opposite = events[1] if event == events[0] else events[0]
                    conditions = ()
                    if feasible[opposite]:
                        # Qualification is monotone in the target's PF rank.
                        # Keep only the smallest sufficient sets of rivals.
                        favor_high_pf = (event == 'clinch') != bootyman
                        favorable = (masks if favor_high_pf else
                                     [frozenset(rivals) - mask for mask in reversed(masks)])
                        minimal = []
                        for mask in favorable:
                            if not any(existing <= mask for existing in minimal):
                                minimal.append(mask)
                        conditions = tuple(
                            tuple((rival, thresholds[rival] if favor_high_pf else
                                   1 - thresholds[rival], favor_high_pf)
                                  for rival in rivals if rival in mask)
                            for mask in minimal
                        )
                    else:
                        result[f'p_{event}'] = result.get(f'p_{event}', 0) + scenario['p']
                    result[f'p_{event}_possible'] = (
                        result.get(f'p_{event}_possible', 0) + scenario['p']
                    )
                    result.setdefault(f'{event}_scenarios', []).append({
                        **scenario, 'pf_conditions': conditions
                    })

        for result in results.values():
            for event in events:
                result.setdefault(f'p_{event}', 0)
                result.setdefault(f'{event}_scenarios', [])
            result['clinched'] = len(result['clinch_scenarios'])
            result['escaped' if bootyman else 'eliminated'] = len(result[f'{events[1]}_scenarios'])
        return results

    def team_magic_number(self, team: str, playoff_spots: int) -> int | None:
        team = team.title()[:4]
        matches = [s for s in self.standings if s['team'] == team]
        if not matches or len(self.standings) < playoff_spots:
            return None

        the_team = matches[0]
        current_losses = int(the_team['losses'])
        leading_team_wins = self.standings[playoff_spots - 1]['wins']

        if the_team['wins'] >= leading_team_wins:
            return None

        return (
            self.params.regular_season_end
            + 1
            - leading_team_wins
            - current_losses
        )

    def get_magic_numbers(self) -> dict[str, dict[str, int]]:
        magic_numbers = {
            team: {
                'bye': None,
                'playoff': None
            }
            for team in self.team_names
        }

        for team in self.team_names:
            for seed in [3, 5]:
                cat = 'bye' if seed == 3 else 'playoff'
                magic = self.team_magic_number(
                    team=team,
                    playoff_spots=seed
                )
                magic_numbers[team][cat] = '-' if magic is None or magic <= 0 else int(magic)

        return magic_numbers
