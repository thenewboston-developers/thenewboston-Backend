"""Staff-only completed battle exports; ordinary player endpoints stay private."""

import base64
import json
from functools import wraps
from uuid import UUID

from django.db.models import Q
from django.http import JsonResponse
from django.urls import re_path
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from . import balance
from .models import Match
from .views import endpoint


class QueryError(ValueError):
    pass


def staff_read(function):
    @wraps(function)
    @endpoint(public=True)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            response = JsonResponse({'error': 'Sign in with a staff account.'}, status=401)
        elif not request.user.is_active or not request.user.is_staff:
            response = JsonResponse({'error': 'Staff access is required for battle analysis.'}, status=403)
        elif request.method != 'GET':
            response = JsonResponse({'error': 'Method not allowed.'}, status=405)
            response['Allow'] = 'GET'
        else:
            try:
                response = JsonResponse(function(request, *args, **kwargs))
            except QueryError as exc:
                response = JsonResponse({'error': str(exc)}, status=400)
            except Match.DoesNotExist:
                response = JsonResponse({'error': 'Completed battle not found.'}, status=404)
        response['Cache-Control'] = 'private, no-store'
        response['Vary'] = 'Authorization, Cookie'
        return response

    return wrapped


def integer(value, name, default, maximum):
    try:
        number = int(value) if value is not None else default
    except (ValueError, TypeError, OverflowError):
        raise QueryError(f'{name} must be a whole number between 1 and {maximum}.') from None
    if number < 1 or number > maximum:
        raise QueryError(f'{name} must be a whole number between 1 and {maximum}.')
    return number


def timestamp(value, name):
    try:
        parsed = parse_datetime(value)
    except (ValueError, TypeError):
        parsed = None
    if parsed is None or timezone.is_naive(parsed):
        raise QueryError(f'{name} must be an ISO 8601 datetime with a timezone.')
    return parsed


def encode_cursor(match):
    payload = json.dumps([match.finished_at.isoformat(), str(match.id)]).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip('=')


def decode_cursor(value):
    try:
        if len(value) > 256:
            raise ValueError()
        data = json.loads(base64.b64decode(value + '=' * (-len(value) % 4), altchars=b'-_', validate=True))
        if not isinstance(data, list) or len(data) != 2:
            raise ValueError()
        return timestamp(data[0], 'cursor'), UUID(data[1])
    except (ValueError, TypeError, UnicodeError, AttributeError):
        raise QueryError('Invalid battle cursor.') from None


def page(request, default=50, maximum=100):
    allowed = {
        'limit',
        'cursor',
        'username',
        'since',
        'until',
        'chapter_id',
        'stage',
        'winner',
        'release',
        'rules_fingerprint',
    }
    if set(request.GET) - allowed or any(len(values) != 1 for _, values in request.GET.lists()):
        raise QueryError('Unknown or repeated query parameter.')
    limit = integer(request.GET.get('limit'), 'limit', default, maximum)
    query = Match.objects.filter(status='finished', finished_at__isnull=False).select_related('player__user')
    if 'username' in request.GET:
        query = query.filter(player__user__username=request.GET['username'])
    since = timestamp(request.GET['since'], 'since') if 'since' in request.GET else None
    until = timestamp(request.GET['until'], 'until') if 'until' in request.GET else None
    if since and until and since >= until:
        raise QueryError('since must be earlier than until.')
    if since:
        query = query.filter(finished_at__gte=since)
    if until:
        query = query.filter(finished_at__lt=until)
    if 'chapter_id' in request.GET:
        value = request.GET['chapter_id']
        from .editions import EDITIONS

        if value not in EDITIONS and value != 'skirmish':
            raise QueryError('Unknown chapter_id.')
        query = query.filter(chapter_id='' if value == 'skirmish' else value)
    if 'stage' in request.GET:
        query = query.filter(stage_number=integer(request.GET['stage'], 'stage', 1, 5))
    if 'winner' in request.GET:
        value = request.GET['winner']
        if value not in ('player', 'opponent', 'draw'):
            raise QueryError('winner must be player, opponent, or draw.')
        query = query.filter(state__winner=value)
    for name in ('release', 'rules_fingerprint'):
        if name in request.GET:
            query = query.filter(**{f'state___balance_snapshot__{name}': request.GET[name]})
    if 'cursor' in request.GET:
        finished_at, match_id = decode_cursor(request.GET['cursor'])
        query = query.filter(Q(finished_at__lt=finished_at) | Q(finished_at=finished_at, id__lt=match_id))
    rows = list(query.order_by('-finished_at', '-id')[: limit + 1])
    more = len(rows) > limit
    rows = rows[:limit]
    return rows, {'count': len(rows), 'has_more': more, 'next_cursor': encode_cursor(rows[-1]) if more else None}


@staff_read
def battles(request):
    rows, pagination = page(request)
    return {
        'schema_version': balance.SCHEMA_VERSION,
        'battles': [balance.battle_summary(row) for row in rows],
        **pagination,
    }


@staff_read
def battle(request, match_id):
    try:
        match_id = UUID(match_id)
    except ValueError:
        raise QueryError('Invalid battle ID.') from None
    return balance.battle_detail(
        Match.objects.select_related('player__user').get(
            id=match_id,
            status='finished',
            finished_at__isnull=False,
        )
    )


@staff_read
def cards(request):
    rows, pagination = page(request, default=100, maximum=250)
    return {
        'schema_version': balance.SCHEMA_VERSION,
        'scope': 'This page of completed battles; follow next_cursor for additional pages.',
        'interpretation': 'Deck win rates are associations, not causal power ratings. Compare side, card level, '
        'chapter, stage, and rules version; consider sample size and player skill.',
        'legacy_battles': sum(not row.state.get('_balance_snapshot') for row in rows),
        'cards': balance.card_metrics(rows),
        **pagination,
    }


urlpatterns = [
    re_path(r'^battles/?$', battles),
    re_path(r'^battles/(?P<match_id>[0-9a-f-]{36})/?$', battle),
    re_path(r'^card-balance/?$', cards),
]
