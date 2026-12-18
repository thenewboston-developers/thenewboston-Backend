"""Who a tournament recognizes when it ends.

The running war score ranks countries. The awards name the citizens behind them: one award for each kind of work a country
lives on, given to whoever did the most of it over the whole tournament, in any country. Each is counted from what
the tournament already keeps about a player, so nothing is judged and nothing can be claimed.

Only citizens are counted: a player who belongs to no country when the tournament ends holds no award. Equal figures
share a place, as countries level in every figure do in the standings, so an award can have several winners.

Nothing of it is told while the tournament is played: what another country gathers, builds or arms is its own
business until the tournament is over.
"""

from .rules import BUILDINGS, CRAFTED, DEFENSES, RESOURCES, UNITS

# In the order they are shown
AWARDS = ('gatherer', 'crafter', 'builder', 'trader', 'settler', 'armorer', 'defender')
# The places an award names: its winners and the two places behind them
PLACES = 3
# The most citizens one award lists. A wider tie is counted, and its first names are listed.
LISTED = 10


def _made(player, worth):
    """What a player made of the given items, each counted by its worth."""
    return sum(player['production'].get(item, 0) * value for item, value in worth.items())


def _claims(state):
    """How many plots each player has settled."""
    claims = {}
    for job in state.get('jobs', []):
        if job['kind'] == 'settle' and job['status'] == 'completed':
            claims[job['user_id']] = claims.get(job['user_id'], 0) + 1
    return claims


def _figures(state, user_id, claims):
    """One citizen's figure for every award."""
    player = state['players'].get(str(user_id)) or {'production': {}}
    return {
        # Raw resources gathered by hand
        'gatherer': _made(player, dict.fromkeys(RESOURCES, 1)),
        # Goods crafted: materials, tools and meals
        'crafter': _made(player, dict.fromkeys(CRAFTED, 1)),
        # Buildings put up, and each level added to one
        'builder': _made(player, dict.fromkeys(BUILDINGS, 1)),
        # TNB that changed hands in the trades the player made on the market, bought and sold alike
        'trader': player.get('traded', 0),
        # Plots of land and sea claimed for the country
        'settler': claims.get(user_id, 0),
        # The damage of every weapon the player built
        'armorer': _made(player, {item: unit['damage'] for item, unit in UNITS.items()}),
        # The defense of every barricade, wall and fortress the player built
        'defender': _made(player, DEFENSES),
    }


def _homes(state):
    return {member['id']: tribe['id'] for tribe in state.get('tribes', []) for member in tribe['members']}


def _names(state):
    return {member['id']: member['username'] for tribe in state.get('tribes', []) for member in tribe['members']}


def figures(state):
    """Every citizen's figure for every award, by citizen."""
    claims = _claims(state)
    return {user_id: _figures(state, user_id, claims) for user_id in _homes(state)}


def _ranked(state):
    """Every award's citizens with something to show for it, best first: `(rank, user_id, figure)`."""
    names = _names(state)
    counted = figures(state)
    tables = {}
    for award in AWARDS:
        rows = sorted(
            ((row[award], user_id) for user_id, row in counted.items() if row[award] > 0),
            key=lambda row: (-row[0], names[row[1]].lower(), row[1]),
        )
        table, previous, rank = [], None, 0
        for index, (figure, user_id) in enumerate(rows, 1):
            if figure != previous:
                rank = index
            table.append((rank, user_id, figure))
            previous = figure
        tables[award] = table
    return tables


def board(state, user_id=None):
    """Every award of a finished tournament, as one reader sees it.

    `leaders` lists the first three places (at most ten citizens), `winners` counts those who share first place and
    `contenders` counts every citizen with a figure above zero. `you` is the reader's own figure and place, and is
    None for a reader who is a citizen of no country.
    """
    homes = _homes(state)
    result = []
    for award, table in _ranked(state).items():
        own = next(((rank, figure) for rank, citizen, figure in table if citizen == user_id), (None, 0))
        result.append(
            {
                'key': award,
                'leaders': [
                    {'rank': rank, 'user_id': citizen, 'tribe_id': homes[citizen], 'value': figure}
                    for rank, citizen, figure in table
                    if rank <= PLACES
                ][:LISTED],
                'winners': sum(1 for rank, _, _ in table if rank == 1),
                'contenders': len(table),
                'you': {'rank': own[0], 'value': own[1]} if user_id in homes else None,
            }
        )
    return result


def winners(state):
    """The awards each citizen won or shares, by citizen, each in the order the awards are shown."""
    won = {}
    for award, table in _ranked(state).items():
        for rank, user_id, _ in table:
            if rank == 1:
                won.setdefault(user_id, []).append(award)
    return won
