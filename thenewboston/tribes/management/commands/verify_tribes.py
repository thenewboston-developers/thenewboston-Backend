"""Read-only validation of country gameplay and retained financial history."""

import json

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from rest_framework.exceptions import ValidationError

from thenewboston.tribes.accounting import verify_accounting, verify_fund
from thenewboston.tribes.models import Tournament


def verify_tournament(tournament):
    try:
        reserve = verify_accounting(tournament)
    except ValidationError as exc:
        raise CommandError(str(exc)) from exc
    if tournament.gameplay_retired_at:
        return reserve
    state = tournament.state
    participants = set(tournament.participants.values_list('user_id', flat=True))
    if len(participants) > tournament.max_players:
        raise CommandError(f'Tournament {tournament.pk}: roster exceeds capacity.')
    seen = set()
    for country in state.get('tribes', []):
        members = [member['id'] for member in country['members']]
        if len(members) != len(set(members)) or seen.intersection(members):
            raise CommandError(f'Tournament {tournament.pk}: duplicate country membership.')
        if not set(members).issubset(participants):
            raise CommandError(f'Tournament {tournament.pk}: unenrolled country member.')
        if country.get('leader_id') is not None and country['leader_id'] not in members:
            raise CommandError(f'Tournament {tournament.pk}: leader is not a country member.')
        if 'shelter' in country and len(members) > country['shelter']:
            raise CommandError(f'Tournament {tournament.pk}: population exceeds shelter.')
        seen.update(members)
    for listing in state.get('listings', []):
        if listing['quantity'] < 0 or listing['price'] <= 0:
            raise CommandError(f'Tournament {tournament.pk}: invalid market quantity or price.')
    if tournament.ends_at <= tournament.starts_at:
        raise CommandError(f'Tournament {tournament.pk}: invalid tournament deadline.')
    battle = state.get('battle')
    if battle:
        standings = battle['standings']
        if sum(row['outgoing'] for row in standings) != sum(row['incoming'] for row in standings):
            raise CommandError(f'Tournament {tournament.pk}: battle damage is not conserved.')
        if any(row['score'] != row['outgoing'] - row['incoming'] for row in standings):
            raise CommandError(f'Tournament {tournament.pk}: incorrect battle score.')
    return reserve


class Command(BaseCommand):
    help = (
        'Verify Tribes scheduler, country rules, source receipts, rewards transfers and balances without moving funds.'
    )

    def handle(self, *args, **options):
        from thenewboston.tribes.rules import BUILDINGS, DEFENSES, RECIPES, UNITS

        for item in (*BUILDINGS, *UNITS, *DEFENSES):
            if item not in RECIPES or RECIPES[item]['seconds'] <= 0:
                raise CommandError(f'Missing or invalid recipe: {item}.')
        if 'infantry' in UNITS:
            raise CommandError('The replaced infantry mechanic is still configured.')
        if not any(entry['task'] == 'tasks.sweep_tribes' for entry in settings.CELERY_BEAT_SCHEDULE.values()):
            raise CommandError('The Tribes tournament and production sweep is not scheduled.')
        count, reserve, retired = 0, 0, 0
        for tournament_id in Tournament.objects.order_by('id').values_list('id', flat=True).iterator():
            with transaction.atomic():
                tournament = Tournament.objects.select_for_update().get(pk=tournament_id)
                reserve += verify_tournament(tournament)
                retired += int(tournament.gameplay_retired_at is not None)
                count += 1
        try:
            with transaction.atomic():
                fund = verify_fund()
        except ValidationError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(
            self.style.SUCCESS(
                f'Tribes verified: {json.dumps({"tournaments": count, "retired": retired, "tnb_reserve": reserve, "fund": fund})}'
            )
        )
