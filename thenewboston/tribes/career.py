"""A player's career in Tribes: what they take from every tournament into the next one.

A tournament ends and its world is gone. What a citizen did there stays. When a tournament finishes, every citizen's
work is written down once as a career entry (`record`), and a career is the sum of a player's entries: a level, the
totals of a lifetime and a place among all players. A new tournament starts none of it over.

XP is counted from the figures the awards are counted from, so nothing is judged and nothing can be claimed.

Work is worth the time it takes at the starting pace, one XP a minute. A resource gathered by hand is six minutes, a
crafted good, a building, a weapon or a defense takes what its recipe says, and a settled plot takes the standard
settlement time. No kind of work pays better than another, so the only way to earn more is to keep working. Better
tools and higher buildings make the same work go faster, and so earn XP faster.

Seeing a tournament through, the country's final place and each award add a bonus. Together the bonuses never come
to more than the citizen's own work earned there, so joining the winner on the last day earns next to nothing.

TNB traded is kept as a figure and earns no XP: two players could pass the same goods back and forth for ever.

Nothing is added while a tournament is played. What a country gathers, builds or arms is its own business until the
end, as with the awards. A player is only told what their own work is worth so far (`earned`).
"""

import logging
from datetime import timedelta

from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone

from thenewboston.users.models import User

from . import awards
from .balance import DEFAULT_BALANCE
from .countries import COUNTRIES
from .models import CareerEntry, Tournament
from .rules import BUILDINGS, CRAFTED, DEFENSES, RECIPES, RESOURCES, UNITS

logger = logging.getLogger(__name__)

# How much work one XP is
SECONDS_PER_XP = 60
# A citizen gathers ten of a resource an hour by hand
GATHER_SECONDS = 360
# Uranium ore is found by chance: one hour in twenty by hand, before the luck of a long search is counted
URANIUM_SECONDS = 72000
SETTLE_SECONDS = DEFAULT_BALANCE['settlement_seconds']
# What seeing a tournament through as a citizen adds
FINISHED_XP = 250
# What the country's final place adds, when it ended ahead of at least one other country: a share of the citizen's own
# work XP, in percent, so that winning is worth as much to a busy citizen as to a casual one
PLACE_PERCENT = {1: 15, 2: 10, 3: 5}
# What each award won or shared adds, as a share of the citizen's own work XP in percent
AWARD_PERCENT = 5
# The rules careers are written under. Raise it whenever what a tournament is worth changes: every finished tournament
# is then written again under the new rules, oldest first.
RULES = 2
WORK = ('gathering', 'crafting', 'building', 'settling', 'military')
BONUSES = ('finished', 'placement', 'awards')
SOURCES = (*WORK, *BONUSES)

# Level n begins at STEP * n * (n - 1) * (n + EASE) XP: 500 for the second, 1,650 for the third, 40,500 for the tenth
# and 1,872,000 for the fortieth. The first levels come within hours of work. The later ones are set by what players
# really earn: a busy citizen takes some 20,000 XP from a tournament and the busiest ten times that, so the tenth
# level is a few tournaments away for most and the last title is many tournaments away for everyone.
STEP = 25
EASE = 8
# The title a player holds from each level on
TITLES = (
    (1, 'Newcomer'),
    (2, 'Homesteader'),
    (4, 'Pioneer'),
    (6, 'Artisan'),
    (8, 'Foreman'),
    (10, 'Steward'),
    (13, 'Councillor'),
    (16, 'Governor'),
    (20, 'Minister'),
    (25, 'Chancellor'),
    (30, 'Statesman'),
    (40, 'Founder'),
)

# The career figure each award's figure is kept as
FIGURES = {
    'gathered': 'gatherer',
    'crafted': 'crafter',
    'built': 'builder',
    'settled': 'settler',
    'firepower': 'armorer',
    'defense': 'defender',
    'traded': 'trader',
}
# What the players can be ranked by
SORTS = ('xp', 'tournaments', 'wins', 'awards', *FIGURES)
# The stretches of time the players can be ranked over: all of it, or the tournaments that ended lately
PERIODS = {'all': None, 'recent': timedelta(days=30)}
# The most players one page of the ranking lists
LISTED = 100
# The most tournaments a career lists, newest first
ENTRIES = 50


def level_xp(level):
    """The career XP at which a level begins."""
    return STEP * level * (level - 1) * (level + EASE)


def level_of(xp):
    # The cube root is close to the level for a long career, and the steps on either side settle it exactly
    level = max(1, round((xp / STEP) ** (1 / 3)) - EASE // 2)
    while level_xp(level + 1) <= xp:
        level += 1
    while level > 1 and level_xp(level) > xp:
        level -= 1
    return level


def title_of(level):
    return next(title for first, title in reversed(TITLES) if level >= first)


def standing(xp):
    """Where a career of this much XP stands: its level and title, and what the next level and title take."""
    level = level_of(xp)
    ahead = next(((first, title) for first, title in TITLES if first > level), None)
    return {
        'level': level,
        'title': title_of(level),
        'xp': xp,
        # The XP at which this level began and at which the next begins
        'floor': level_xp(level),
        'ceiling': level_xp(level + 1),
        'next_title': ahead and {'level': ahead[0], 'title': ahead[1], 'xp': level_xp(ahead[0])},
    }


def rules():
    """How XP is earned and what the levels take, for a page that explains it."""
    return {
        'work_minutes_per_xp': SECONDS_PER_XP // 60,
        'gather_minutes': GATHER_SECONDS // 60,
        'settle_minutes': SETTLE_SECONDS // 60,
        'finished': FINISHED_XP,
        'places': [{'rank': rank, 'percent': percent} for rank, percent in PLACE_PERCENT.items()],
        'award_percent': AWARD_PERCENT,
        'titles': [{'level': first, 'title': title, 'xp': level_xp(first)} for first, title in TITLES],
    }


def work_xp(production, settled):
    """What a citizen's work is worth, by the kind of work."""
    seconds = {
        'gathering': sum(
            production.get(item, 0) * (URANIUM_SECONDS if item == 'uranium_ore' else GATHER_SECONDS)
            for item in RESOURCES
        ),
        'crafting': sum(production.get(item, 0) * RECIPES[item]['seconds'] for item in CRAFTED),
        'building': sum(production.get(item, 0) * RECIPES[item]['seconds'] for item in BUILDINGS),
        'settling': settled * SETTLE_SECONDS,
        'military': sum(production.get(item, 0) * RECIPES[item]['seconds'] for item in (*UNITS, *DEFENSES)),
    }
    return {source: seconds[source] // SECONDS_PER_XP for source in WORK}


def _bonus_xp(worked, rank, beaten, won):
    """The bonuses a citizen is credited with. Finishing adds a set amount, and the place and each award add a share of
    the citizen's own work. They are paid in this order until they match the citizen's work."""
    due = {
        'finished': FINISHED_XP,
        'placement': worked * PLACE_PERCENT.get(rank, 0) // 100 if beaten else 0,
        'awards': worked * AWARD_PERCENT * won // 100,
    }
    credited, left = {}, worked
    for source in BONUSES:
        credited[source] = min(due[source], left)
        left -= credited[source]
    return credited


def _settled(state, user_id):
    return sum(
        1
        for job in state.get('jobs', [])
        if job['kind'] == 'settle' and job['status'] == 'completed' and job['user_id'] == user_id
    )


def earned(state, user_id):
    """What one player's work in a running tournament is worth so far. The bonuses are only known at the end."""
    player = state.get('players', {}).get(str(user_id)) or {}
    sources = work_xp(player.get('production', {}), _settled(state, user_id))
    return {**sources, 'total': sum(sources.values())}


def _counted():
    """The entries careers are made of. A retired tournament is left out, as everywhere else."""
    return CareerEntry.objects.filter(tournament__gameplay_retired_at__isnull=True)


def xp_of(user_ids):
    """The career XP of each listed player who has any."""
    rows = _counted().filter(user_id__in=set(user_ids)).values_list('user_id').annotate(total=Sum('xp'))
    return dict(rows)


def levels_of(user_ids):
    """The level of every listed player. A player with no finished tournament is at the first."""
    held = xp_of(user_ids)
    return {user_id: level_of(held.get(user_id, 0)) for user_id in user_ids}


def record(tournament):
    """Write what every citizen of a finished tournament takes into their career. It is done once.

    The caller holds the tournament's lock and saves it afterwards. Answers the entries written, or None for a
    tournament that is not finished, is retired or was recorded before.
    """
    if tournament.status != 'finished' or tournament.career_recorded_at or tournament.gameplay_retired_at:
        return None
    state = tournament.state
    table = (state.get('battle') or {}).get('standings') or []
    places = {row['tribe_id']: row for row in table}
    figures, won = awards.figures(state), awards.winners(state)
    homes = {}
    for tribe in state.get('tribes', []):
        for member in tribe['members']:
            homes.setdefault(member['id'], tribe)
    before = xp_of(homes)
    entries = []
    for user_id, tribe in homes.items():
        place = places.get(tribe['id'])
        rank = place and place['rank']
        # A place counts when at least one country ended behind it: everyone level on nothing has beaten nobody
        beaten = bool(place) and any(row['rank'] > rank for row in table)
        player = state.get('players', {}).get(str(user_id)) or {}
        own, taken = figures[user_id], won.get(user_id, [])
        sources = work_xp(player.get('production', {}), own['settler'])
        sources.update(_bonus_xp(sum(sources.values()), rank, beaten, len(taken)))
        entries.append(
            CareerEntry(
                tournament=tournament,
                user_id=user_id,
                tribe_id=tribe['id'],
                country_code=tribe['country_code'],
                country_name=tribe['name'],
                is_leader=tribe['leader_id'] == user_id,
                rank=rank,
                tied=bool(place) and sum(1 for row in table if row['rank'] == rank) > 1,
                countries=len(table),
                score=place['score'] if place else 0,
                won=beaten and rank == 1,
                awards=taken,
                award_count=len(taken),
                xp=sum(sources.values()),
                xp_sources=sources,
                xp_before=before.get(user_id, 0),
                ended_at=tournament.ends_at,
                **{field: own[award] for field, award in FIGURES.items()},
            )
        )
    CareerEntry.objects.bulk_create(entries)
    tournament.career_recorded_at = timezone.now()
    tournament.career_rules = RULES
    return entries


def record_finished(tournament):
    """Record a tournament that has just finished. A failure is logged and tried again by `record_pending`: what a
    player takes into their career never stands in the way of settling a tournament."""
    try:
        with transaction.atomic():
            record(tournament)
    except Exception:
        tournament.career_recorded_at = tournament.career_rules = None
        logger.exception('Could not record the careers of Tribes tournament %s', tournament.pk)


def _clear_outdated():
    """Take back what was written under earlier rules, so that `record_pending` writes it again under these.

    Every outdated tournament is cleared together: an entry counts the XP its player held before it, and that is
    only right when the tournaments before it were written under the same rules.
    """
    outdated = Tournament.objects.filter(
        status='finished', career_recorded_at__isnull=False, gameplay_retired_at__isnull=True
    ).exclude(career_rules=RULES)
    if not outdated.exists():
        return
    with transaction.atomic():
        tournament_ids = list(outdated.select_for_update().values_list('pk', flat=True))
        CareerEntry.objects.filter(tournament_id__in=tournament_ids).delete()
        Tournament.objects.filter(pk__in=tournament_ids).update(career_recorded_at=None)


def record_pending():
    """Record every finished tournament that has no career entries yet: the ones that ended before careers were kept,
    any that could not be recorded when it ended, and all of them again when the rules have changed since. The oldest
    goes first, so each entry knows what came before."""
    _clear_outdated()
    pending = (
        Tournament.objects.filter(status='finished', career_recorded_at__isnull=True, gameplay_retired_at__isnull=True)
        .order_by('ends_at', 'pk')
        .values_list('pk', flat=True)
    )
    recorded = []
    for tournament_id in pending:
        try:
            with transaction.atomic():
                tournament = Tournament.objects.select_for_update().get(pk=tournament_id)
                if record(tournament) is not None:
                    tournament.save(update_fields=['career_recorded_at', 'career_rules'])
                    recorded.append(tournament_id)
        except Exception:
            logger.exception('Could not record the careers of Tribes tournament %s', tournament_id)
    return recorded


def _url(name, request=None):
    if not name:
        return None
    url = default_storage.url(name)
    return request.build_absolute_uri(url) if request else url


def _people(user_ids, request=None):
    rows = User.objects.filter(pk__in=set(user_ids)).values_list('pk', 'username', 'avatar')
    return {
        user_id: {'id': user_id, 'username': username, 'avatar': _url(avatar, request)}
        for user_id, username, avatar in rows
    }


def gain(entry):
    """What one tournament did to a career: the XP it added and the level it led to."""
    before, after = standing(entry.xp_before), standing(entry.xp_before + entry.xp)
    return {
        'xp': entry.xp,
        'level_before': before['level'],
        'level': after['level'],
        'title': after['title'],
        # The title is named when the tournament brought a new one
        'new_title': after['title'] != before['title'],
    }


def entry_view(entry, tournament=None, request=None):
    """One tournament of a career. `tournament` is given when it is at hand already."""
    tournament = tournament or entry.tournament
    gained = gain(entry)
    return {
        'tournament': {
            'id': tournament.pk,
            'title': tournament.title,
            'cover_image': _url(tournament.cover_image.name, request),
            'starts_at': tournament.starts_at.isoformat(),
            'ends_at': tournament.ends_at.isoformat(),
        },
        'country': {
            'id': entry.tribe_id,
            'name': entry.country_name,
            'country_code': entry.country_code,
            'is_leader': entry.is_leader,
        },
        'standing': entry.rank
        and {'rank': entry.rank, 'tied': entry.tied, 'countries': entry.countries, 'score': entry.score},
        'won': entry.won,
        'awards': entry.awards,
        'figures': {field: getattr(entry, field) for field in FIGURES},
        # What the XP was earned for, and the level it led from and to
        'xp': {**{source: entry.xp_sources.get(source, 0) for source in SOURCES}, 'total': entry.xp},
        **{key: gained[key] for key in ('level_before', 'level', 'title', 'new_title')},
    }


def _totals(entries):
    """Every player's sums over the given entries, by player."""
    rows = entries.values('user_id').annotate(
        xp_sum=Sum('xp'),
        tournaments=Count('pk'),
        wins=Count('pk', filter=Q(won=True)),
        awards_sum=Sum('award_count'),
        **{f'{field}_sum': Sum(field) for field in FIGURES},
    )
    return {
        row['user_id']: {
            'xp': row['xp_sum'],
            'tournaments': row['tournaments'],
            'wins': row['wins'],
            'awards': row['awards_sum'],
            **{field: row[f'{field}_sum'] for field in FIGURES},
        }
        for row in rows
    }


def _ranked(totals, sort):
    """The players in order of one figure, best first: `(rank, user_id)`. Equal figures share a place."""
    order = sorted(totals, key=lambda user_id: (-totals[user_id][sort], -totals[user_id]['xp'], user_id))
    table, previous, rank = [], None, 0
    for index, user_id in enumerate(order, 1):
        if totals[user_id][sort] != previous:
            rank = index
        table.append((rank, user_id))
        previous = totals[user_id][sort]
    return table


def board(period='all', sort='xp', user_id=None, limit=LISTED, request=None):
    """The players of Tribes, ranked by one figure over one stretch of time.

    `results` lists the first `limit` of them and `you` is the reader's own row wherever they stand, or None for a
    reader with nothing to show in that time. A row's level is always the one the player holds, whatever the period.
    """
    entries = _counted()
    if PERIODS[period]:
        entries = entries.filter(ended_at__gte=timezone.now() - PERIODS[period])
    totals = _totals(entries)
    table = _ranked(totals, sort)
    listed = table[:limit]
    own = next((row for row in table if row[1] == user_id), None)
    shown = [row[1] for row in listed] + ([user_id] if own else [])
    people = _people(shown, request)
    held = {player: totals[player]['xp'] for player in shown} if period == 'all' else xp_of(shown)

    def view(row):
        rank, player = row
        level = level_of(held.get(player, 0))
        return {
            'rank': rank,
            'user': people.get(player),
            'level': {'level': level, 'title': title_of(level)},
            **totals[player],
        }

    return {
        'period': period,
        'sort': sort,
        'players': len(table),
        'results': [view(row) for row in listed],
        'you': own and view(own),
    }


def summary(user_id):
    """A career in brief, as a profile shows it: the level and the totals of a lifetime."""
    totals = _totals(_counted().filter(user_id=user_id)).get(user_id)
    return {
        'level': standing(totals['xp'] if totals else 0),
        'totals': totals or dict.fromkeys(('xp', 'tournaments', 'wins', 'awards', *FIGURES), 0),
    }


def overview(user, request=None):
    """A player's whole career: level, totals, place among all players, and every tournament behind it."""
    everyone = _totals(_counted())
    table = _ranked(everyone, 'xp')
    place = next((rank for rank, player in table if player == user.pk), None)
    entries = list(
        _counted()
        .filter(user_id=user.pk)
        .select_related('tournament')
        # A tournament's world is large and is not read here
        .defer('tournament__state', 'tournament__balance_settings')
        .order_by('-ended_at', '-pk')[:ENTRIES]
    )
    countries = {}
    for entry in reversed(entries):
        row = countries.setdefault(
            entry.country_code, {'country_code': entry.country_code, 'name': entry.country_name, 'tournaments': 0}
        )
        row['tournaments'] += 1
    playing = (
        Tournament.objects.filter(
            participants__user_id=user.pk, status__in=('upcoming', 'active'), gameplay_retired_at__isnull=True
        )
        .defer('state', 'balance_settings')
        .order_by('starts_at', 'pk')
    )
    brief = summary(user.pk)
    return {
        'user': _people([user.pk], request).get(user.pk),
        **brief,
        'place': place and {'rank': place, 'players': len(table)},
        'countries': {
            'played': sorted(countries.values(), key=lambda row: (-row['tournaments'], row['name'])),
            'available': len(COUNTRIES),
        },
        'entries': [entry_view(entry, request=request) for entry in entries],
        # The tournaments still to be added: the ones the player is in that have not ended
        'playing': [
            {
                'id': tournament.pk,
                'title': tournament.title,
                'status': tournament.status,
                'starts_at': tournament.starts_at.isoformat(),
                'ends_at': tournament.ends_at.isoformat(),
            }
            for tournament in playing
        ],
        'rules': rules(),
    }


def for_state(tournament, user_id, request=None):
    """What a signed-in reader of a tournament is told about their career there.

    `level` is where their career stands. While the tournament runs, `earned` is what a citizen's work in it is worth
    so far. Once it is over, `entry` is what it added.
    """
    if user_id is None:
        return None
    result = {'level': standing(xp_of([user_id]).get(user_id, 0)), 'earned': None, 'entry': None}
    citizen = any(
        member['id'] == user_id for tribe in tournament.state.get('tribes', []) for member in tribe['members']
    )
    if tournament.status == 'active' and citizen:
        result['earned'] = earned(tournament.state, user_id)
    elif tournament.status == 'finished':
        entry = _counted().filter(tournament=tournament, user_id=user_id).first()
        result['entry'] = entry and entry_view(entry, tournament, request)
    return result
