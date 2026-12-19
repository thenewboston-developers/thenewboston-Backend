"""A player's record in Tribes, as their public profile shows it.

Every tournament they entered, the country they play or played for there, where that country stands among the others,
and the awards they took home. All of it is public already: who lives in a country and how the countries rank are
open to everyone while a tournament is played, and the awards are named when it ends. Nothing a country keeps to
itself, such as its treasury, its stores or what a citizen has made so far, is read here.
"""

from django.core.cache import cache
from django.db.models import Case, JSONField, When
from django.db.models.fields.json import KeyTransform

from . import awards, career, combat
from .models import Tournament
from .services import _media_url, initialize_new_plots

# The most tournaments a record lists, newest first
LISTED = 50
# A finished tournament never changes, so who won its awards is worked out once and kept
AWARDS_CACHE_SECONDS = 24 * 3600


def _award_winners(tournament):
    """The awards each citizen of a finished tournament won or shares, by citizen."""
    key = f'tribes:award-winners:{tournament.pk}:{tournament.ends_at.isoformat()}'
    won = cache.get(key)
    if won is None:
        # Only what the awards are counted from is read, not the whole world
        parts = (
            Tournament.objects.filter(pk=tournament.pk)
            .annotate(
                players=KeyTransform('players', 'state'),
                jobs=KeyTransform('jobs', 'state'),
                countries=KeyTransform('tribes', 'state'),
            )
            .values('players', 'jobs', 'countries')
            .get()
        )
        won = awards.winners(
            {'players': parts['players'] or {}, 'jobs': parts['jobs'] or [], 'tribes': parts['countries'] or []}
        )
        cache.set(key, won, AWARDS_CACHE_SECONDS)
    return won


def _standing(rows, tribe_id):
    """Where one country stands in a table of standings, and whether it shares that place."""
    own = next((row for row in rows if row['tribe_id'] == tribe_id), None)
    if own is None:
        return None
    return {
        'rank': own['rank'],
        'score': own['score'],
        'countries': len(rows),
        'tied': sum(1 for row in rows if row['rank'] == own['rank']) > 1,
    }


def player_record(user_id, request=None):
    """The tournaments a player entered, newest first, and what they add up to.

    Each tournament names the player's `country` there (null for a player who is in no country), the country's
    `standing` among all of them (null until the tournament starts, and for a player without a country) and the
    `awards` the player won or shares, which are named only once the tournament is finished. A finished tournament
    shows the country and the place it ended with. Retired tournaments are left out, as everywhere else. `career` is
    the level and the lifetime totals the finished ones add up to.
    """
    entered = (
        Tournament.objects.filter(participants__user_id=user_id, gameplay_retired_at__isnull=True)
        # A tournament's world is large. Only its countries and their scores are read.
        .defer('state', 'balance_settings')
        .annotate(
            countries=KeyTransform('tribes', 'state'),
            live_attacks=Case(When(status='active', then=KeyTransform('attacks', 'state')), output_field=JSONField()),
            # Read jobs only until the first advance has saved the new counts for every country.
            uncounted_jobs=Case(
                When(status='active', state__tribes__0__new_plots__isnull=True, then=KeyTransform('jobs', 'state')),
                output_field=JSONField(),
            ),
            final_standings=KeyTransform('standings', KeyTransform('battle', 'state')),
        )
        .order_by('-starts_at', '-id')[:LISTED]
    )
    tournaments = []
    for tournament in entered:
        countries = tournament.countries or []
        country = next((c for c in countries if any(m['id'] == user_id for m in c['members'])), None)
        standing, won = None, []
        if tournament.status == 'finished':
            if country:
                standing = _standing(tournament.final_standings or [], country['id'])
                won = _award_winners(tournament).get(user_id, [])
        elif tournament.status == 'active' and country:
            if tournament.uncounted_jobs is not None:
                initialize_new_plots(countries, tournament.uncounted_jobs)
            table = combat.standings({'tribes': countries, 'attacks': tournament.live_attacks or []})
            standing = _standing(table, country['id'])
        tournaments.append(
            {
                'id': tournament.pk,
                'title': tournament.title,
                'cover_image': _media_url(tournament.cover_image.name, request),
                'status': tournament.status,
                'starts_at': tournament.starts_at.isoformat(),
                'ends_at': tournament.ends_at.isoformat(),
                'country': country
                and {
                    'id': country['id'],
                    'name': country['name'],
                    'country_code': country['country_code'],
                    'emblem_image': _media_url(country.get('emblem_image'), request),
                    'citizens': len(country['members']),
                    'is_leader': country['leader_id'] == user_id,
                },
                'standing': standing,
                'awards': won,
            }
        )
    finished = [row for row in tournaments if row['status'] == 'finished' and row['standing']]
    # The best place a country of theirs ended in. A place held alone counts above the same place shared.
    best = min(finished, key=lambda row: (row['standing']['rank'], row['standing']['tied']), default=None)
    return {
        'tournaments': tournaments,
        'summary': {
            'entered': len(tournaments),
            'finished': sum(1 for row in tournaments if row['status'] == 'finished'),
            'best': best and {'rank': best['standing']['rank'], 'tied': best['standing']['tied']},
            'awards': sum(len(row['awards']) for row in tournaments),
        },
        'career': career.summary(user_id),
    }
