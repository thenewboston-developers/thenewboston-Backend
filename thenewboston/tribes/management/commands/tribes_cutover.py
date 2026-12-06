"""Explicit operator-controlled transition, never invoked by deployment or Beat."""

import json

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from rest_framework.exceptions import ValidationError

from thenewboston.tribes.accounting import (
    enable_tribes,
    held_balances,
    money_evidence,
    pause_tribes,
    transfer_historical_revenue,
    transition_gameplay,
    verify_accounting,
)
from thenewboston.tribes.models import Tournament, TribesControl


class Command(BaseCommand):
    help = 'Inspect, pause, transfer settled revenue, retire gameplay, or enable Tribes. Dry-run unless --apply.'

    def add_arguments(self, parser):
        parser.add_argument('operation', choices=['inspect', 'pause', 'transfer', 'reset', 'enable'])
        parser.add_argument(
            '--tournament', type=int, action='append', default=[], help='Repeat each explicit tournament ID.'
        )
        parser.add_argument('--operation-key', help='Stable UUID for reset retries.')
        parser.add_argument(
            '--apply', action='store_true', help='Apply the reviewed operation; otherwise only report it.'
        )

    def handle(self, *args, **options):
        operation = options['operation']
        ids = sorted(set(options['tournament']))
        apply = options['apply']
        try:
            if operation == 'inspect':
                query = Tournament.objects.order_by('pk')
                if ids:
                    query = query.filter(pk__in=ids)
                result = {'gate': TribesControl.objects.filter(pk=1).values().first(), 'tournaments': []}
                for tournament_id in query.values_list('pk', flat=True):
                    with transaction.atomic():
                        tournament = Tournament.objects.select_for_update().get(pk=tournament_id)
                        reserve = verify_accounting(tournament)
                        result['tournaments'].append(
                            {
                                'id': tournament.pk,
                                'title': tournament.title,
                                'status': tournament.status,
                                'ends_at': tournament.ends_at.isoformat(),
                                'gameplay_retired_at': tournament.gameplay_retired_at,
                                'total_deposited': tournament.total_deposited,
                                'total_withdrawn': tournament.total_withdrawn,
                                'system_revenue': tournament.system_revenue,
                                'remaining_reserve': reserve,
                                'held_balances': held_balances(tournament),
                                'wallet_movements': money_evidence(tournament),
                            }
                        )
            elif operation == 'pause':
                result = pause_tribes() if apply else {'would_pause': True, 'applied': False}
            elif operation == 'transfer':
                if not ids:
                    raise CommandError('Explicit --tournament IDs are required for revenue transfer.')
                result = transfer_historical_revenue(ids, apply=apply)
            elif operation == 'reset':
                if not options['operation_key']:
                    raise CommandError('A stable --operation-key UUID is required for reset and retries.')
                result = transition_gameplay(operation_key=options['operation_key'], tournament_ids=ids, apply=apply)
            else:
                result = enable_tribes() if apply else {'would_enable': True, 'applied': False}
        except (ValidationError, ValueError, TribesControl.DoesNotExist) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(json.dumps(result, sort_keys=True, default=str))
