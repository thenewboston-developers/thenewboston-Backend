import json
from datetime import date
from uuid import UUID
from zoneinfo import ZoneInfoNotFoundError

from django.core.management.base import BaseCommand, CommandError
from rest_framework.exceptions import APIException

from thenewboston.tribes.restarts import restart_tournaments
from thenewboston.users.models import User


class Command(BaseCommand):
    help = 'Preview or atomically restart playtests, archive progress, refund reserves, and fund wallet shortfalls.'

    def add_arguments(self, parser):
        parser.add_argument('--tournament', type=int, action='append', required=True, dest='tournament_ids')
        parser.add_argument('--start-date', type=date.fromisoformat, required=True)
        parser.add_argument('--timezone', default='America/New_York', dest='timezone_name')
        parser.add_argument('--funding-user', required=True)
        parser.add_argument('--target-balance', type=int, default=5000)
        parser.add_argument('--operation-key', type=UUID, required=True)
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        try:
            actor = User.objects.get(username=options['funding_user'])
            result = restart_tournaments(
                actor=actor,
                **{
                    name: options[name]
                    for name in (
                        'tournament_ids',
                        'start_date',
                        'timezone_name',
                        'target_balance',
                        'operation_key',
                        'apply',
                    )
                },
            )
        except (User.DoesNotExist, APIException, ValueError, ZoneInfoNotFoundError) as error:
            raise CommandError(str(error)) from error
        self.stdout.write(json.dumps(result, sort_keys=True))
