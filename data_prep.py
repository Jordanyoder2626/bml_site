import json
from datetime import datetime
from itertools import combinations
from pathlib import Path

import pandas as pd

from scripts.api.DataLoader import DataLoader
from scripts.home.playoff_scenarios import PlayoffScenarios
from scripts.utils.database import Database
from scripts.api.Settings import Params
from scripts.api.Teams import Teams
from scripts.home.standings import Standings
from scripts.home.monday_miracles import build_monday_miracles, current_week_matchups as live_week_matchups
from scripts.simulations.live import build_live_lineups, load_game_progress
from scripts.simulations.leverage_odds import odds_path, score_samples_path
from scripts.simulations.playoff_leverage import load_rows
from scripts.utils import constants
from scripts.utils import league_rules
import scripts.scenarios.scenarios as scenarios
from scripts.simulations import simulations
from scripts.efficiency.efficiencies import plot_efficiency


MANAGER_TO_TEAM_NAME = {
    team['name']['display']: team['name'].get('team_name', team['name']['display'])
    for team in constants.TEAM_IDS.values()
}


def _load_live_team_names(data: DataLoader) -> dict[str, str]:
    live_names = {}
    for team in data.teams().get('teams', []):
        owner_id = team.get('primaryOwner')
        configured = constants.TEAM_IDS.get(owner_id)
        if not configured:
            continue

        espn_name = str(team.get('name') or '').strip()
        if not espn_name:
            espn_name = ' '.join(
                str(team.get(field) or '').strip()
                for field in ['location', 'nickname']
                if str(team.get(field) or '').strip()
            )
        if espn_name:
            live_names[configured['name']['display']] = espn_name

    return live_names


def display_team_name(name: str) -> str:
    return MANAGER_TO_TEAM_NAME.get(name, name)


def manager_display_name(team_id: int) -> str:
    owner_id = teams.teamid_to_primowner[team_id]
    return constants.TEAM_IDS[owner_id]['name']['display']


def team_display_name(team_id: int) -> str:
    return display_team_name(manager_display_name(team_id))


def _format_score(score) -> str:
    return f'{float(score):.2f}'


def _logo_path(manager_name: str) -> str:
    logo_dir = Path('logos')
    matches = sorted(logo_dir.glob(f'{manager_name}.*'))
    if not matches:
        exact = logo_dir / manager_name
        matches = [exact] if exact.exists() else []
    return f'logos/{matches[0].name}' if matches else ''


def _team_card_from_team_id(team_id: int) -> dict:
    manager = manager_display_name(team_id)
    return {
        'manager': manager,
        'team': team_display_name(team_id),
        'logo': _logo_path(manager)
    }


def _team_card_from_manager(manager: str) -> dict:
    return {
        'manager': manager,
        'team': display_team_name(manager),
        'logo': _logo_path(manager)
    }


def _team_id_from_manager(manager: str) -> int | None:
    for owner_id, team_id in teams.primowner_to_teamid.items():
        if constants.TEAM_IDS[owner_id]['name']['display'] == manager:
            return team_id
    return None


def _team_id_from_display_name(display_name: str) -> int | None:
    for owner_id, team_id in teams.primowner_to_teamid.items():
        manager = constants.TEAM_IDS[owner_id]['name']['display']
        if display_team_name(manager) == display_name:
            return team_id
    return None


def _matchup_score(matchup: dict, team_id: int):
    if matchup.get('team1') == team_id:
        return matchup.get('score1')
    if matchup.get('team2') == team_id:
        return matchup.get('score2')
    return None


def _display_score(score) -> str:
    if score is None:
        return ''
    try:
        if float(score) == 0:
            return ''
    except (TypeError, ValueError):
        return ''
    return _format_score(score)


def display_team_values(df: pd.DataFrame, columns: list[str]) -> pd.DataFrame:
    df = df.copy()
    for column in columns:
        if column in df.columns:
            df[column] = df[column].map(display_team_name)
    return df


def display_team_columns(df: pd.DataFrame) -> pd.DataFrame:
    return df.rename(columns={
        column: display_team_name(column)
        for column in df.columns
    })


def display_team_list_rows(rows: list[list]) -> list[list]:
    return [
        [display_team_name(row[0]), *row[1:]]
        if row else row
        for row in rows
    ]


def _scenario_conditions(outcomes: list[dict], matchups: list[tuple[str, str]]) -> list[tuple]:
    conditions = {
        tuple(outcome['matchup'][home] for home, _ in matchups)
        for outcome in outcomes
    }
    simplified = set()
    while conditions:
        merged = set()
        for condition in conditions:
            combined = False
            for index, result in enumerate(condition):
                if result is None:
                    continue
                opposite = condition[:index] + (1 - result,) + condition[index + 1:]
                if opposite in conditions:
                    merged.add(condition[:index] + (None,) + condition[index + 1:])
                    combined = True
            if not combined:
                simplified.add(condition)
        conditions = merged

    return sorted(simplified, key=lambda condition: tuple(
        -1 if result is None else result for result in condition
    ))


def _join_scenario_results(results: frozenset[str]) -> str:
    return ' and '.join(sorted(results, key=lambda result: (
        result not in ('a win', 'a loss'), result
    )))


def _scenario_result_choices(alternatives: set[frozenset[str]]) -> list[str]:
    choices = []
    win_prefix = 'a win by '
    for size in sorted({len(group) for group in alternatives}):
        groups = {group for group in alternatives if len(group) == size}
        shared = frozenset.intersection(*groups)
        if len(groups) == 1:
            choices.append(_join_scenario_results(shared))
            continue

        remaining = {group - shared for group in groups}
        results = set().union(*remaining)
        needed = size - len(shared)
        if (
            all(result.startswith(win_prefix) for result in results)
            and remaining == {frozenset(group) for group in combinations(results, needed)}
        ):
            teams = sorted(result.removeprefix(win_prefix) for result in results)
            if needed == 1 and len(teams) == 2:
                choice = f'a win by either {teams[0]} or {teams[1]}'
            elif needed == 1:
                choice = f'a win by any of {", ".join(teams[:-1])}, or {teams[-1]}'
            else:
                choice = f'wins by any {needed} of {", ".join(teams[:-1])}, and {teams[-1]}'
            if shared:
                choice = f'{_join_scenario_results(shared)} and {choice}'
            choices.append(choice)
        else:
            choices.extend(sorted(_join_scenario_results(group) for group in groups))
    return choices


def _week_14_result_groups(alternatives: set[frozenset[str]]) -> list[dict]:
    groups = []
    for own_result, label in (
        ('a win', 'If you win'), ('a loss', 'If you lose'), (None, 'Win or lose')
    ):
        own_conditions = {own_result} if own_result else set()
        paths = {
            path - own_conditions for path in alternatives
            if path & {'a win', 'a loss'} == own_conditions
        }
        if not paths:
            continue
        shared = frozenset.intersection(*paths)
        groups.append({
            'label': label,
            'required': _join_scenario_results(shared),
            'choices': [choice for choice in _scenario_result_choices({path - shared for path in paths})
                        if choice],
        })
    return groups


def _likely_scoring_conditions(team: str, conditions: tuple,
                               scores: pd.DataFrame,
                               matchup_scores: pd.DataFrame) -> tuple | None:
    # Only use a full simulation sample to rule out a scoring path.
    if len(scores) < 1_000 or not conditions:
        return conditions

    tests = []
    for rival, margin, target_scores_higher in conditions:
        difference = scores[team] - scores[rival]
        tests.append((difference if target_scores_higher else -difference) >= margin)
    passes = pd.concat(tests, axis=1, ignore_index=True)
    if not passes.all(axis=1).any():
        return None

    if len(matchup_scores) < 100:
        return conditions
    passes = passes.loc[matchup_scores.index]

    kept = list(range(len(conditions)))
    for index in range(len(conditions)):
        others = [test for test in kept if test != index]
        relevant = passes[others].all(axis=1)
        if relevant.sum() >= 100 and passes[index][relevant].mean() >= .99:
            kept.remove(index)
    return tuple(conditions[index] for index in kept)


def format_postseason_scenarios(scenarios: dict, matchups: list[tuple[str, str]],
                                event: str, outcome_label: str,
                                simulated_odds: dict[str, float] | None = None,
                                score_samples: pd.DataFrame | None = None) -> list[dict]:
    rows = []
    matching_scores = {}
    for team, result in sorted(scenarios.items()):
        outcomes = result[f'{event}_scenarios']
        if not outcomes or not matchups:
            continue

        outcomes_by_pf = {}
        for outcome in outcomes:
            for condition in outcome.get('pf_conditions') or ((),):
                outcomes_by_pf.setdefault(condition, []).append(outcome)

        probability = (
            format_prob(result[f'p_{event}']) if simulated_odds is None
            else f'{simulated_odds[team]:.1%}' if team in simulated_odds else '—'
        )
        if simulated_odds is None and probability == '0.0%':
            continue

        alternatives = set()
        for pf_conditions, matching_outcomes in outcomes_by_pf.items():
            for condition in _scenario_conditions(matching_outcomes, matchups):
                scoring_tests = pf_conditions
                if scoring_tests and score_samples is not None:
                    scoring_teams = {team, *(rival for rival, _, _ in scoring_tests)}
                    relevant_outcomes = tuple(
                        winner if home in scoring_teams or away in scoring_teams else None
                        for (home, away), winner in zip(matchups, condition)
                    )
                    if relevant_outcomes not in matching_scores:
                        scores = score_samples
                        for (home, away), winner in zip(matchups, relevant_outcomes):
                            if winner is not None:
                                leading, trailing = (home, away) if winner else (away, home)
                                scores = scores[scores[leading] > scores[trailing]]
                        matching_scores[relevant_outcomes] = scores
                    scoring_tests = _likely_scoring_conditions(
                        team, scoring_tests, score_samples, matching_scores[relevant_outcomes]
                    )
                    if scoring_tests is None:
                        continue
                results = []
                for (home, away), result in zip(matchups, condition):
                    if result is None:
                        continue
                    winner, loser = (home, away) if result else (away, home)
                    if team in (winner, loser):
                        results.append('a win' if team == winner else 'a loss')
                    else:
                        results.append(f'a win by {display_team_name(winner)}')
                for rival, margin, target_scores_higher in scoring_tests:
                    scorer, comparison = (team, rival) if target_scores_higher else (rival, team)
                    subject = '' if scorer == team else f'{display_team_name(scorer)}: '
                    comparison = 'you' if comparison == team else display_team_name(comparison)
                    if margin > 0:
                        results.append(f'{subject}outscore {comparison} by at least {margin / 100:,.2f} points')
                    elif margin < 0:
                        results.append(f'{subject}finish no more than {-margin / 100:,.2f} behind {comparison}')
                    else:
                        results.append(f'{subject}match or outscore {comparison}')
                alternatives.add(frozenset(results))

        if not alternatives:
            continue
        row = {
            'team': display_team_name(team),
            'outcome': outcome_label,
            'probability': probability,
        }
        if any('pf_conditions' in outcome for outcome in outcomes):
            alternatives = {
                group for group in alternatives
                if not any(other < group for other in alternatives)
            }
            row['paths'] = _week_14_result_groups(alternatives)
        else:
            shared = frozenset.intersection(*alternatives)
            choices = _scenario_result_choices({group - shared for group in alternatives})
            row.update(required=_join_scenario_results(shared), choices=[choice for choice in choices if choice])
        rows.append(row)
    return rows


def playoff_outcome_rows(scenarios: dict, matchups: list[tuple[str, str]],
                         clinch_label: str, elimination_label: str,
                         simulated_odds: dict[str, float], score_samples: pd.DataFrame | None) -> list[dict]:
    clinching = format_postseason_scenarios(
        scenarios, matchups, 'clinch', clinch_label, simulated_odds, score_samples
    )
    teams_with_clinching_paths = {row['team'] for row in clinching}
    elimination = format_postseason_scenarios(
        scenarios, matchups, 'elim', elimination_label,
        {team: 1 - probability for team, probability in simulated_odds.items()},
        score_samples,
    )
    return clinching + [
        row for row in elimination if row['team'] not in teams_with_clinching_paths
    ]


def _format_matchup_record(wins: int, losses: int, ties: int) -> str:
    if ties:
        return f'{wins}-{losses}-{ties}'
    return f'{wins}-{losses}'


def build_all_time_matchups_table(matchups: pd.DataFrame) -> pd.DataFrame:
    if matchups.empty:
        return pd.DataFrame(columns=['Team'])

    matchups = matchups.copy()
    matchups = matchups[
        matchups.team.notna()
        & matchups.opponent.notna()
        & matchups.matchup_result.notna()
    ]

    if matchups.empty:
        return pd.DataFrame(columns=['Team'])

    matchups['matchup_result'] = pd.to_numeric(
        matchups.matchup_result,
        errors='coerce'
    )
    matchups = matchups.dropna(subset=['matchup_result'])

    teams = sorted(
        set(matchups.team.dropna())
        | set(matchups.opponent.dropna())
    )
    rows = []

    for team in teams:
        row = {'Team': team}
        team_games = matchups[matchups.team == team]

        for opponent in teams:
            if opponent == team:
                row[opponent] = '-'
                continue

            games = team_games[team_games.opponent == opponent]
            if games.empty:
                row[opponent] = '-'
                continue

            wins = int((games.matchup_result == 1).sum())
            losses = int((games.matchup_result == 0).sum())
            ties = int((games.matchup_result == 0.5).sum())
            row[opponent] = _format_matchup_record(wins, losses, ties)

        wins = int((team_games.matchup_result == 1).sum())
        losses = int((team_games.matchup_result == 0).sum())
        ties = int((team_games.matchup_result == 0.5).sum())
        row['Total'] = _format_matchup_record(wins, losses, ties)
        rows.append(row)

    return pd.DataFrame(rows, columns=['Team', *teams, 'Total'])


def _pair_record(matchups: pd.DataFrame, team: str, opponent: str) -> tuple[int, int, int]:
    games = matchups[
        (matchups.team == team)
        & (matchups.opponent == opponent)
    ]
    wins = int((games.matchup_result == 1).sum())
    losses = int((games.matchup_result == 0).sum())
    ties = int((games.matchup_result == 0.5).sum())
    return wins, losses, ties


def _pair_record_text(matchups: pd.DataFrame, team: str, opponent: str) -> str:
    wins, losses, ties = _pair_record(matchups, team, opponent)
    return f'{team} {_format_matchup_record(wins, losses, ties)}'


def _pair_matchup_text(matchups: pd.DataFrame, team: str, opponent: str) -> str:
    wins, _, ties = _pair_record(matchups, team, opponent)
    opponent_wins, _, _ = _pair_record(matchups, opponent, team)

    if ties:
        return f'{team} ({wins}) vs {opponent} ({opponent_wins}) - {ties} ties'
    return f'{team} ({wins}) vs {opponent} ({opponent_wins})'


def build_rivalry_record_rows(matchups: pd.DataFrame) -> pd.DataFrame:
    columns = ['category', 'record', 'holder', 'season', 'week']
    if matchups.empty:
        return pd.DataFrame(columns=columns)

    matchups = matchups.copy()
    matchups = matchups[
        matchups.team.notna()
        & matchups.opponent.notna()
        & matchups.matchup_result.notna()
    ]
    matchups = matchups[
        (matchups.team != 'Peyton')
        & (matchups.opponent != 'Peyton')
    ]
    matchups['matchup_result'] = pd.to_numeric(
        matchups.matchup_result,
        errors='coerce'
    )
    matchups = matchups.dropna(subset=['matchup_result'])

    teams = sorted(
        set(matchups.team.dropna())
        | set(matchups.opponent.dropna())
    )
    pair_rows = []

    for i, team in enumerate(teams):
        for opponent in teams[i + 1:]:
            wins, losses, ties = _pair_record(matchups, team, opponent)
            games = wins + losses + ties
            if games == 0:
                continue

            win_pct = (wins + (ties * 0.5)) / games
            opponent_win_pct = 1 - win_pct
            better_team = team if win_pct >= opponent_win_pct else opponent
            worse_team = opponent if better_team == team else team
            better_pct = max(win_pct, opponent_win_pct)

            pair_rows.append({
                'team': team,
                'opponent': opponent,
                'games': games,
                'closest_margin': abs(win_pct - 0.5),
                'better_team': better_team,
                'worse_team': worse_team,
                'better_pct': better_pct,
            })

    if not pair_rows:
        return pd.DataFrame(columns=columns)

    pairs = pd.DataFrame(pair_rows)
    closest_margin = pairs.closest_margin.min()
    closest_pairs = pairs[pairs.closest_margin == closest_margin].sort_values(
        ['games', 'team', 'opponent'],
        ascending=[False, True, True]
    )
    daddy = pairs.sort_values(
        ['better_pct', 'games'],
        ascending=[False, False]
    ).iloc[0]

    daddy_team = daddy['better_team']
    daddy_opponent = daddy['worse_team']
    closest_records = [
        _pair_matchup_text(matchups, row.team, row.opponent)
        for row in closest_pairs.itertuples()
    ]
    closest_holders = [
        f'{row.team} vs {row.opponent}'
        for row in closest_pairs.itertuples()
    ]

    rows = [
        [
            'Closest Rivalries' if len(closest_pairs) > 1 else 'Closest Rivalry',
            '<br>'.join(closest_records),
            '<br>'.join(closest_holders),
            '',
            ''
        ],
        [
            "Who's Your Daddy?",
            _pair_matchup_text(matchups, daddy_team, daddy_opponent),
            f'{daddy_team} over {daddy_opponent}',
            '',
            ''
        ],
    ]
    return pd.DataFrame(rows, columns=columns)


season = constants.SEASON
data = DataLoader(season)
params = Params(data)
teams = Teams(data)
MANAGER_TO_TEAM_NAME.update(_load_live_team_names(data))
EAST_DIVISION_TEAM_NAMES = {
    display_team_name(manager)
    for manager in league_rules.EAST_DIVISION
}
week = params.regular_season_end+1 if params.current_week > params.regular_season_end+1 else params.current_week
previous_week = max(params.current_week - 1, 0)
power_data_week = (
    params.regular_season_end
    if params.current_week > params.regular_season_end
    else previous_week
)
power_display_week = 'Final' if params.current_week > params.regular_season_end else f'Week {week}'
n_teams = len(teams.team_ids)

# load db tables
completed_week = max(min(params.as_of_week, params.regular_season_end), 0)
db_pr = Database(table='power_ranks', season=season, week=power_data_week)
betting_table = (
    Database(table='betting_table', season=season, week=params.current_week)
    .retrieve_data(how='week')
    .sort_values('created')
)
if not betting_table.empty:
    betting_table = betting_table.groupby('team', as_index=False).tail(1)
season_sim_table = (
    Database(table='season_sim', season=season, week=week).
    retrieve_data(how='season')
    .sort_values('created')
    .tail(n_teams)  # most recent db updates
)
season_sim_wins_table = Database(table='season_sim_wins', season=season, week=params.current_week).retrieve_data(how='week')
season_sim_ranks_table = Database(table='season_sim_ranks', season=season, week=params.current_week).retrieve_data(how='week')
h2h_data = Database(table='h2h', season=season, week=completed_week).retrieve_data(how='season')
ss_data = Database(table='schedule_switcher', season=season, week=completed_week).retrieve_data(how='season')
alltime_df = Database(table='alltime_standings').retrieve_data(how='all')
records_df = Database(table='records').retrieve_data(how='all')
actual_matchups_df = Database(table='matchups').retrieve_data(how='all')
if not actual_matchups_df.empty:
    for score_column in ['score', 'opponent_score']:
        actual_matchups_df[score_column] = pd.to_numeric(
            actual_matchups_df[score_column],
            errors='coerce'
        )
    # ESPN includes future matchups as 0-0 rows. They are schedule entries,
    # not ties, so exclude them from all-time matchup and rivalry records.
    actual_matchups_df = actual_matchups_df[
        (actual_matchups_df['score'] > 0)
        | (actual_matchups_df['opponent_score'] > 0)
    ].copy()
alltime_matchups_df = build_all_time_matchups_table(actual_matchups_df)
rivalry_records_df = build_rivalry_record_rows(actual_matchups_df)
records_df = records_df.copy()
season_record_categories = {
    'Most Wins',
    'Most Losses',
    'Highest PPG',
    'Lowest PPG',
    'Highest PPG (since 2020)',
    'Lowest PPG (since 2020)',
    'Most Top Half Wins',
    'Most Top Half Losses'
}
if not records_df.empty and 'category' in records_df.columns and 'week' in records_df.columns:
    records_df.loc[
        records_df.category.isin(season_record_categories),
        'week'
    ] = ''
if not rivalry_records_df.empty:
    records_df = pd.concat([records_df, rivalry_records_df], ignore_index=True)


# HOME PAGE
standings_week = (
    params.regular_season_end
    if params.current_week > params.regular_season_end
    else week
)
standings = Standings(season=season, week=standings_week)
if params.current_week > params.regular_season_end:
    standings.params.as_of_week = params.regular_season_end
standings_df = standings.format_standings()
ps = PlayoffScenarios(data=data, params=params, teams=teams)
bye_clinched, bye_eliminated = ps.get_teams(ps.standings, seed=3)
playoff_clinched, playoff_eliminated = ps.get_teams(ps.standings, seed=5)
clinched_bootyman_teams, escaped_bootyman_teams = ps.get_bootyman_status(ps.standings)
magic_numbers = ps.get_magic_numbers()
for category, clinched, eliminated in (
    ('bye', bye_clinched, bye_eliminated),
    ('playoff', playoff_clinched, playoff_eliminated),
):
    statuses = {team: 'c' for team in clinched}
    statuses.update({team: 'x' for team in eliminated})
    standings_df[f'{category}_status'] = standings_df['team'].map(
        lambda team: statuses.get(team, magic_numbers.get(team, {}).get(category))
    )

bootyman_order = league_rules.order_bootyman_standings(
    records=standings_df.rename(
        columns={
            'overall_wins': 'wins',
            'total_points': 'score'
        }
    ).to_dict(orient='records'),
    wins_key='wins',
    points_key='score'
)
bootyman_boundary_wins = bootyman_order[1]['wins'] if len(bootyman_order) > 1 else 0
show_bootyman_status = bool(escaped_bootyman_teams)


def _format_bootyman_status(row: pd.Series) -> str:
    if row.team in escaped_bootyman_teams:
        return 'e'
    if row.team in clinched_bootyman_teams:
        return 'c'

    games_ahead = row.overall_wins - bootyman_boundary_wins
    return Standings._format_weeks_back(games_ahead)


if show_bootyman_status:
    standings_df['bootyman_status'] = standings_df.apply(
        _format_bootyman_status,
        axis=1
    )

def format_prob(p):
    if 0 < p <= 0.001:
        return "<0.1%"
    elif .999 <= p < 1:
        return ">99.9%"
    else:
        return f"{p*100:.1f}%"

bye_scens = ps.get_new_clinches(seed=3)
playoff_scens = ps.get_new_clinches(seed=5)
bootyman_scens = ps.get_new_bootyman_scenarios()
show_week_14_scenarios = params.current_week == params.regular_season_end == 14
clinches = {'week_14': []}
if show_week_14_scenarios:
    rank_odds = season_sim_ranks_table
    bye_odds = {}
    playoff_odds = {}
    if not rank_odds.empty:
        qualification_odds = rank_odds.assign(
            bye=rank_odds['p'].where(rank_odds['ranks'] <= 3, 0),
            playoffs=rank_odds['p'].where(rank_odds['ranks'] <= 5, 0),
        ).groupby('team')[['bye', 'playoffs']].sum().clip(0, 1)
        bye_odds = qualification_odds['bye'].to_dict()
        playoff_odds = qualification_odds['playoffs'].to_dict()
    bootyman_csv = odds_path(season, params.current_week, metric='bootyman')
    escape_odds = {
        row['team']: 1 - row['current'] / 100 for row in load_rows(bootyman_csv)
    } if bootyman_csv.is_file() else {}
    samples_csv = score_samples_path(season, params.current_week)
    score_samples = pd.read_csv(samples_csv) if samples_csv.is_file() else None
    if score_samples is not None and not {team for game in ps.matchups for team in game}.issubset(score_samples):
        score_samples = None
    clinches['week_14'] = (
        playoff_outcome_rows(bye_scens, ps.matchups, 'Gets a bye', 'Misses out on a bye', bye_odds, score_samples)
        + playoff_outcome_rows(
            playoff_scens, ps.matchups, 'Makes the playoffs', 'Misses the playoffs', playoff_odds, score_samples
        )
        + format_postseason_scenarios(
            bootyman_scens, ps.matchups, 'escape', 'Escapes Bootyman Bowl', escape_odds, score_samples
        )
    )
    teams_with_paths = {row['team'] for row in clinches['week_14']}
    clinches['week_14'].extend(
        {'team': name, 'note': 'No remaining bye, playoff, or Bootyman Bowl escape paths to show.'}
        for name in dict.fromkeys(map(display_team_name, standings_df['team']))
        if name not in teams_with_paths
    )
else:
    clinches.update(
        clinches=(
            format_postseason_scenarios(bye_scens, ps.matchups, 'clinch', 'Clinches a bye')
            + format_postseason_scenarios(playoff_scens, ps.matchups, 'clinch', 'Clinches a playoff spot')
        ),
        eliminations=(
            format_postseason_scenarios(bye_scens, ps.matchups, 'elim', 'Eliminated from bye contention')
            + format_postseason_scenarios(playoff_scens, ps.matchups, 'elim', 'Eliminated from playoff contention')
        ),
        bootyman=(
            format_postseason_scenarios(bootyman_scens, ps.matchups, 'clinch', 'Clinches Bootyman Bowl')
            + format_postseason_scenarios(bootyman_scens, ps.matchups, 'escape', 'Escapes Bootyman Bowl')
        ),
    )

standings_seed_rows = standings_df[['seed', 'team']].to_dict(orient='records')
standings_df = display_team_values(standings_df, ['team'])

all_matchups = teams._fetch_matchups()
# Key each directed result by season/week so refreshed scores replace stored
# results without counting last week's games twice. Ignore in-progress games.
home_h2h_results = {}
for game in actual_matchups_df.itertuples(index=False):
    if pd.isna(game.matchup_result):
        continue
    if game.season > season or (game.season == season and game.week > previous_week):
        continue
    home_h2h_results[(game.season, game.week, game.team, game.opponent)] = float(game.matchup_result)

for matchup in all_matchups:
    if matchup['week'] != previous_week or 'team2' not in matchup:
        continue
    home_manager = manager_display_name(matchup['team1'])
    away_manager = manager_display_name(matchup['team2'])
    score1, score2 = matchup['score1'], matchup['score2']
    result = 1 if score1 > score2 else 0 if score1 < score2 else 0.5
    home_h2h_results[(season, previous_week, home_manager, away_manager)] = result
    home_h2h_results[(season, previous_week, away_manager, home_manager)] = 1 - result

home_h2h_records = {}
for (_, _, manager, opponent), result in home_h2h_results.items():
    record = home_h2h_records.setdefault((manager, opponent), [0, 0, 0])
    if result in (1, 0, 0.5):
        record[{1: 0, 0: 1, 0.5: 2}[result]] += 1


def home_h2h_record(team1_id: int, team2_id: int) -> str:
    pair = (manager_display_name(team1_id), manager_display_name(team2_id))
    return _format_matchup_record(*home_h2h_records.get(pair, (0, 0, 0)))


previous_week_results = []
previous_week_low_score = None
if previous_week >= 1:
    for matchup in all_matchups:
        if matchup['week'] != previous_week or 'team2' not in matchup:
            continue
        scores = [matchup['score1'], matchup['score2']]
        week_low = min(scores)
        previous_week_low_score = (
            week_low
            if previous_week_low_score is None
            else min(previous_week_low_score, week_low)
        )
        previous_week_results.append([
            team_display_name(matchup['team1']),
            _format_score(matchup['score1']),
            _format_score(matchup['score2']),
            team_display_name(matchup['team2']),
            home_h2h_record(matchup['team1'], matchup['team2'])
        ])

current_week_matchups = []
for matchup in all_matchups:
    if matchup['week'] != params.current_week or 'team2' not in matchup:
        continue
    current_week_matchups.append({
        'matchup_id': simulations.get_matchup_id(
            teams=teams,
            week=params.current_week,
            team_id=matchup['team1']
        ),
        'team1': team_display_name(matchup['team1']),
        'team2': team_display_name(matchup['team2']),
        'h2h_record': home_h2h_record(matchup['team1'], matchup['team2'])
    })

show_monday_miracles = datetime.now().strftime('%a') == 'Mon'
monday_miracles = []
if show_monday_miracles and not betting_table.empty:
    monday_probabilities = {
        team_id: float(row.p_win)
        for row in betting_table.itertuples(index=False)
        for team_id in [_team_id_from_manager(row.team)]
        if team_id is not None
    }
    monday_week_data = data.load_week(params.current_week)
    monday_matchups = live_week_matchups(monday_week_data, params.current_week)
    monday_lineups = build_live_lineups(
        monday_week_data, [],
        load_game_progress(season, params.current_week),
        season, params.current_week
    )
    monday_miracles = build_monday_miracles(
        monday_matchups, monday_lineups, monday_probabilities, team_display_name
    )

last_week_bootyman = None
if (
    params.current_week != 1
    and params.current_week <= params.regular_season_end + 1
    and previous_week >= 1
):
    previous_scores = []
    for matchup in all_matchups:
        if matchup['week'] != previous_week:
            continue
        previous_scores.append((matchup['team1'], matchup['score1']))
        if 'team2' in matchup:
            previous_scores.append((matchup['team2'], matchup['score2']))

    if previous_scores:
        bootyman_team_id, bootyman_score = min(
            previous_scores,
            key=lambda item: item[1]
        )
        bootyman_manager = manager_display_name(bootyman_team_id)
        last_week_bootyman = {
            'team': team_display_name(bootyman_team_id),
            'manager': bootyman_manager,
            'score': _format_score(bootyman_score),
            'logo': _logo_path(bootyman_manager)
        }


pr_data = db_pr.retrieve_data(how='season')
pr_cols = ['team', 'total_points', 'weekly_points', 'consistency', 'manager', 'luck', 'power_rank', 'rank_change', 'power_score_norm', 'score_norm_change']
rank_cols = ['team', 'week', 'power_rank', 'power_score_norm']
if pr_data.empty:
    pr_table = pd.DataFrame(columns=pr_cols)
    rank_data = {'rank_data': '[]'}
else:
    pr_data[['power_score_norm', 'score_norm_change']] = round(pr_data[['power_score_norm', 'score_norm_change']] * 100).astype('Int32')
    pr_table = pr_data[pr_data.week == power_data_week]
    pr_table = pr_table.sort_values('power_score_raw', ascending=False)
    pr_table['rank_change'] = -pr_table.rank_change
    pr_table[['total_points', 'weekly_points', 'consistency', 'manager', 'luck']] = pr_table[['season_idx', 'week_idx', 'consistency_idx', 'manager_idx', 'luck_idx']].rank(ascending=False, method='min').astype('Int32')
    pr_table = display_team_values(pr_table, ['team'])
    pr_data = display_team_values(pr_data, ['team'])
    rank_data = pr_data[rank_cols].sort_values(['week', 'power_score_norm'], ascending=[True, False]).to_dict(orient='records')
    rank_data = json.dumps(rank_data, indent=2)
    rank_data = {'rank_data': rank_data}


# SIMULATIONS PAGE
if betting_table.empty:
    timestamp_betting = 'No data'
    betting_table = pd.DataFrame(columns=['matchup_id', 'team', 'avg_score', 'p_win', 'p_tophalf', 'p_highest', 'p_lowest'])
else:
    timestamp_betting = pd.to_datetime(betting_table.created.max()).strftime("%A, %b %d %Y at %I:%M %p")
    betting_table = betting_table.sort_values(['matchup_id', 'avg_score'])
    betting_table['avg_score'] = betting_table.avg_score.round(2).apply(lambda x: f'{x:.2f}')
    betting_table['p_win'] = betting_table.p_win.apply(lambda x: simulations.calculate_odds(init_prob=x))
    betting_table['p_highest'] = betting_table.p_highest.apply(lambda x: simulations.calculate_odds(init_prob=x))
    betting_table['p_lowest'] = betting_table.p_lowest.apply(lambda x: simulations.calculate_odds(init_prob=x))
    betting_table = display_team_values(betting_table, ['team'])

current_week_matchup_rows = []
for matchup in current_week_matchups:
    matchup_odds = betting_table[
        betting_table.matchup_id == matchup['matchup_id']
    ] if 'matchup_id' in betting_table.columns else pd.DataFrame()
    odds_by_team = dict(zip(matchup_odds.team, matchup_odds.p_win))
    current_week_matchup_rows.append([
        matchup['team1'],
        odds_by_team.get(matchup['team1'], '-'),
        odds_by_team.get(matchup['team2'], '-'),
        matchup['team2'],
        matchup['h2h_record']
    ])

is_playoff_week = params.current_week > params.regular_season_end
postseason_home = {
    'show': is_playoff_week,
    'week': params.current_week,
    'bootyman_bowl_logo': 'logos/bootyman_bowl.png',
    'nut_cup_logo': 'logos/quest_for_nut_cup.png',
    'bootyman_matchup': None,
    'this_year_bootyman': None,
    'championship_matchup': None,
    'bracket_games': [],
    'bracket_rounds': []
}

seed_to_manager = {
    int(row['seed']): row['team']
    for row in standings_seed_rows
    if pd.notna(row.get('seed'))
}

bootyman_managers = [
    seed_to_manager[seed]
    for seed in [9, 10]
    if seed in seed_to_manager
]
bootyman_team_ids = [
    teams.primowner_to_teamid[owner_id]
    for owner_id, team_id in teams.primowner_to_teamid.items()
    if constants.TEAM_IDS[owner_id]['name']['display'] in bootyman_managers
]
bootyman_cards = [_team_card_from_manager(manager) for manager in bootyman_managers]
if len(bootyman_cards) == 2:
    postseason_home['bootyman_matchup'] = {
        'teams': bootyman_cards
    }

week_15_bootyman_scores = []
for team_id in bootyman_team_ids:
    for matchup in all_matchups:
        if matchup['week'] != params.regular_season_end + 1:
            continue
        score = _matchup_score(matchup, team_id)
        if score is not None:
            week_15_bootyman_scores.append((team_id, score))
            break

if params.current_week >= params.regular_season_end + 2 and week_15_bootyman_scores:
    bootyman_team_id, _ = min(week_15_bootyman_scores, key=lambda item: item[1])
    postseason_home['this_year_bootyman'] = _team_card_from_team_id(bootyman_team_id)

def _find_matchup_between(week: int, team1_id: int | None, team2_id: int | None) -> dict | None:
    if team1_id is None or team2_id is None:
        return None
    for matchup in all_matchups:
        if matchup['week'] != week or 'team2' not in matchup:
            continue
        matchup_teams = {matchup['team1'], matchup['team2']}
        if {team1_id, team2_id} == matchup_teams:
            return matchup
    return None


def _matchup_winner_id(matchup: dict | None) -> int | None:
    if not matchup:
        return None
    score1 = matchup.get('score1')
    score2 = matchup.get('score2')
    if score1 is None or score2 is None:
        return None
    if score1 == score2:
        return None
    return matchup['team1'] if score1 > score2 else matchup['team2']


def _bracket_game(
    *,
    week: int,
    team1_id: int | None,
    team2_id: int | None,
    team1_label: str = None,
    team2_label: str = None
) -> dict:
    matchup = _find_matchup_between(week, team1_id, team2_id)
    team1_card = _team_card_from_team_id(team1_id) if team1_id else {}
    team2_card = _team_card_from_team_id(team2_id) if team2_id else {}
    team1 = team1_card.get('team', team1_label or 'TBD')
    team2 = team2_card.get('team', team2_label or 'TBD')

    odds_by_team = {}
    if matchup and week == params.current_week and 'matchup_id' in betting_table.columns:
        matchup_id = simulations.get_matchup_id(
            teams=teams,
            week=week,
            team_id=matchup['team1']
        )
        matchup_odds = betting_table[betting_table.matchup_id == matchup_id]
        odds_by_team = dict(zip(matchup_odds.team, matchup_odds.p_win))

    return {
        'week': week,
        'label': f"Week {week}",
        'team1': team1,
        'team2': team2,
        'seed1': team_id_to_seed.get(team1_id, ''),
        'seed2': team_id_to_seed.get(team2_id, ''),
        'logo1': team1_card.get('logo', ''),
        'logo2': team2_card.get('logo', ''),
        'score1': _display_score(_matchup_score(matchup, team1_id)) if week < params.current_week else '',
        'score2': _display_score(_matchup_score(matchup, team2_id)) if week < params.current_week else '',
        'winner': _matchup_winner_id(matchup) if week < params.current_week else None,
        'team1_id': team1_id,
        'team2_id': team2_id,
        'odds1': odds_by_team.get(team1, ''),
        'odds2': odds_by_team.get(team2, '')
    }


seed_team_ids = {
    seed: _team_id_from_manager(manager)
    for seed, manager in seed_to_manager.items()
}
team_id_to_seed = {
    team_id: seed
    for seed, team_id in seed_team_ids.items()
    if team_id is not None
}
play_in_week = params.regular_season_end + 1
semifinal_week = params.regular_season_end + 2
championship_week = params.regular_season_end + 3

play_in_matchup = _find_matchup_between(
    play_in_week,
    seed_team_ids.get(4),
    seed_team_ids.get(5)
)
play_in_winner_id = (
    _matchup_winner_id(play_in_matchup)
    if params.current_week > play_in_week
    else None
)

postseason_home['bracket_games'].append(_bracket_game(
    week=play_in_week,
    team1_id=seed_team_ids.get(4),
    team2_id=seed_team_ids.get(5)
))
postseason_home['bracket_games'].append(_bracket_game(
    week=semifinal_week,
    team1_id=seed_team_ids.get(1),
    team2_id=play_in_winner_id,
    team2_label='Play-In Winner'
))
postseason_home['bracket_games'].append(_bracket_game(
    week=semifinal_week,
    team1_id=seed_team_ids.get(2),
    team2_id=seed_team_ids.get(3)
))

semi_winners = []
if params.current_week > semifinal_week:
    for game in postseason_home['bracket_games']:
        if game['week'] != semifinal_week:
            continue
        team1_id = _team_id_from_display_name(game['team1'])
        team2_id = _team_id_from_display_name(game['team2'])
        semi_winner_id = _matchup_winner_id(
            _find_matchup_between(semifinal_week, team1_id, team2_id)
        )
        if semi_winner_id:
            semi_winners.append(semi_winner_id)

championship_matchup = None
if len(semi_winners) == 2:
    championship_matchup = _bracket_game(
        week=championship_week,
        team1_id=semi_winners[0],
        team2_id=semi_winners[1]
    )
elif params.current_week >= championship_week:
    winner_bracket_matchup_ids = {
        matchup.get('id')
        for matchup in teams.matchups.get('schedule', [])
        if matchup.get('playoffTierType') == 'WINNERS_BRACKET'
    }
    actual_final = next(
        (
            matchup for matchup in all_matchups
            if matchup['week'] == championship_week
            and 'team2' in matchup
            and (
                not winner_bracket_matchup_ids
                or matchup.get('matchup_id') in winner_bracket_matchup_ids
            )
        ),
        None
    )
    if actual_final:
        championship_matchup = _bracket_game(
            week=championship_week,
            team1_id=actual_final['team1'],
            team2_id=actual_final['team2']
        )

postseason_home['bracket_games'].append(
    championship_matchup
    if championship_matchup
    else _bracket_game(
        week=championship_week,
        team1_id=None,
        team2_id=None,
        team1_label='Semifinal Winner',
        team2_label='Semifinal Winner'
    )
)

round_labels = {
    play_in_week: 'Play-In',
    semifinal_week: 'Semifinals',
    championship_week: 'Championship'
}
postseason_home['bracket_rounds'] = [
    {
        'week': bracket_week,
        'label': round_labels.get(bracket_week, f'Week {bracket_week}'),
        'games': [
            game
            for game in postseason_home['bracket_games']
            if game['week'] == bracket_week
        ]
    }
    for bracket_week in range(
        play_in_week,
        championship_week + 1
    )
]
postseason_home['bracket_byes'] = [
    {
        'seed': seed,
        **_team_card_from_team_id(team_id)
    }
    for seed, team_id in seed_team_ids.items()
    if seed in [1, 2, 3] and team_id is not None
]
postseason_home['bracket_rounds'] = [
    bracket_round
    for bracket_round in postseason_home['bracket_rounds']
    if bracket_round['week'] <= params.current_week
    and bracket_round['games']
]

if params.current_week == championship_week:
    current_final = [
        game
        for game in postseason_home['bracket_games']
        if game['week'] == params.current_week
        and game['team1'] != 'Semifinal Winner'
        and game['team2'] != 'Semifinal Winner'
    ]
    if current_final:
        postseason_home['championship_matchup'] = {
            'teams': [
                {
                    'team': current_final[0]['team1'],
                    'logo': current_final[0]['logo1']
                },
                {
                    'team': current_final[0]['team2'],
                    'logo': current_final[0]['logo2']
                }
            ]
        }

keep_cols = ['team', 'projected_wins', 'projected_losses', 'total_points', 'playoffs', 'finals', 'champion']
if season_sim_table.empty:
    timestamp_season_sim = 'No data'
    season_sim_table = pd.DataFrame(columns=keep_cols)
    season_sim_wins_table = pd.DataFrame(columns=['Team'])
    season_sim_ranks_table = pd.DataFrame(columns=['Team'])
else:
    timestamp_season_sim = pd.to_datetime(season_sim_table.created.values[0]).strftime("%A, %b %d %Y")
    season_sim_table[['playoffs', 'finals', 'champion']] = (season_sim_table[['playoffs', 'finals', 'champion']]*100).round(0).astype(int).astype(str) + '%'
    season_sim_table[['matchup_wins', 'tophalf_wins', 'total_wins', 'total_points']] = season_sim_table[['matchup_wins', 'tophalf_wins', 'total_wins', 'total_points']].round(1)
    season_sim_table['projected_wins'] = season_sim_table.matchup_wins.round(1)
    season_sim_table['projected_losses'] = (params.regular_season_end - season_sim_table.matchup_wins).round(1)
    season_sim_table['total_points'] = season_sim_table.total_points.apply(lambda x: f'{x:,.1f}')
    teams_order = [
        record['team']
        for record in league_rules.order_playoff_standings(
            records=[
                {
                    'team': row.team,
                    'wins': row.matchup_wins,
                    'score': float(str(row.total_points).replace(',', ''))
                }
                for _, row in season_sim_table.iterrows()
            ],
            playoff_teams=5
        )
    ]
    season_sim_table = season_sim_table.set_index('team')
    season_sim_table = season_sim_table.reindex(teams_order).reset_index()[keep_cols]

    order = season_sim_table.team.tolist()
    season_sim_table = display_team_values(season_sim_table, ['team'])
    if season_sim_wins_table.empty:
        season_sim_wins_table = pd.DataFrame(columns=['Team'])
    else:
        season_sim_wins_table['p_str'] = round(season_sim_wins_table.p * 100).astype(int)
        season_sim_wins_table = season_sim_wins_table[['team', 'wins', 'p_str']].pivot(index='team', columns='wins', values='p_str').fillna('')
        season_sim_wins_table = season_sim_wins_table.reindex(order).reset_index().rename(columns={'team': 'Team'})
        season_sim_wins_table = display_team_values(season_sim_wins_table, ['Team'])

    if season_sim_ranks_table.empty:
        season_sim_ranks_table = pd.DataFrame(columns=['Team'])
    else:
        season_sim_ranks_table['p_str'] = round(season_sim_ranks_table.p * 100).astype(int)
        season_sim_ranks_table = season_sim_ranks_table[['team', 'ranks', 'p_str']].pivot(index='team', columns='ranks', values='p_str').fillna('')
        season_sim_ranks_table = season_sim_ranks_table.reindex(order).reset_index().rename(columns={'team': 'Team'})
        season_sim_ranks_table = display_team_values(season_sim_ranks_table, ['Team'])


# SCENARIOS PAGE
h2h_data = h2h_data[h2h_data.week <= completed_week] if 'week' in h2h_data.columns else h2h_data
total_wins = scenarios.get_total_wins(h2h_data=h2h_data, teams=teams, week=completed_week + 1)
wins_by_week = scenarios.get_wins_by_week(h2h_data=h2h_data, total_wins=total_wins, teams=teams)
wins_vs_opp = scenarios.get_wins_vs_opp(h2h_data=h2h_data, total_wins=total_wins, wins_by_week=wins_by_week, week=completed_week + 1)
wins_vs_opp = display_team_columns(display_team_values(wins_vs_opp, ['team']))
wins_by_week = display_team_values(wins_by_week, ['team'])

ss_disp_temp = scenarios.get_schedule_switcher_display(ss_data=ss_data, total_wins=total_wins, week=completed_week + 1)
ss_luck_dict = scenarios.calculate_schedule_luck(ss_data)
if ss_luck_dict:
    ss_luck = pd.DataFrame.from_dict(ss_luck_dict, orient='index').reset_index().rename(columns={'index':'team', 0:'Luck'})
else:
    ss_luck = pd.DataFrame({'team': total_wins.team, 'Luck': '+0.0'})
ss_disp = pd.merge(ss_disp_temp, ss_luck, on='team')
ss_disp = display_team_columns(display_team_values(ss_disp, ['team']))


# TEAM EFFICIENCY PAGE
efficiency_display_week = (
    params.regular_season_end
    if params.current_week > params.regular_season_end
    else previous_week
)
efficiency_title = (
    'Final Lineup Efficiency'
    if params.current_week > params.regular_season_end
    else 'Lineup Efficiency'
)
eff_plot = plot_efficiency(
    season=season,
    week=efficiency_display_week,
    x='actual_lineup_score',
    y='optimal_lineup_score',
    xlab='Difference From Optimal Points per Week',
    ylab='Optimal Points per Week',
    title=''
)

# HISTORY/CHAMPIONS PAGE
champs = pd.read_csv(r'champions.csv').sort_values('Season', ascending=False)
prev_champs = champs[['Season', 'Team', 'Runner Up']]

champ_count = (
    pd.concat(
        [
            champs.groupby('Team').size().rename('First'),
            champs.groupby('Runner Up').size().rename('Second')
        ], axis=1
    )
    .fillna(0)
    .sort_values('First', ascending=False)
)

champ_count['First'] = champ_count.First.apply(
    lambda n: ''.join(
        [
            f'<i class="fa fa-trophy icon-gold"></i>{"" if (i + 1) % 3 else "<span><br></span>"}' for i in range(int(n))
        ]
    ) + '<br>'
)
champ_count['Second'] = champ_count.Second.apply(
    lambda n: ''.join(
        [
            f'<i class="fa fa-trophy" style="color: #C0C0C0"></i>{"" if (i + 1) % 3 else "<span><br></span>"}' for i in range(int(n))
        ]
    ) + '<br>'
)
champ_count = champ_count.reset_index().rename(columns={'index': 'Team'})

bootymen = pd.read_csv(r'bootyman_bowl.csv').sort_values('Season', ascending=False)
prev_bootymen = bootymen[['Season', 'Team', 'Runner Up']]

bootyman_teams = pd.Index(
    sorted(set(league_rules.active_team_names()) | set(pd.concat([bootymen['Team'], bootymen['Runner Up']]).dropna()))
)
bootyman_count = (
    pd.concat(
        [
            bootymen.groupby('Team').size().rename('First'),
            bootymen.groupby('Runner Up').size().rename('Second')
        ], axis=1
    )
    .reindex(bootyman_teams)
    .fillna(0)
    .sort_values('First', ascending=False)
)

bootyman_count['First'] = bootyman_count.First.apply(
    lambda n: ''.join(
        [
            f'<i class="fa fa-poop icon-gold"></i>{"" if (i + 1) % 3 else "<span><br></span>"}' for i in range(int(n))
        ]
    ) + '<br>'
)
bootyman_count['Second'] = bootyman_count.Second.apply(
    lambda n: ''.join(
        [
            f'<i class="fa fa-poop icon-silver"></i>{"" if (i + 1) % 3 else "<span><br></span>"}' for i in range(int(n))
        ]
    ) + '<br>'
)
bootyman_count = bootyman_count.reset_index().rename(columns={'index': 'Team'})
