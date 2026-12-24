from django.core.management.base import BaseCommand, CommandError

from thenewboston.hearthfront.services import GameError, grant_coins


class Command(BaseCommand):
    help = 'Grant N game coins into a player’s existing Hearthfront game wallet and write an audit record.'

    def add_arguments(self, parser):
        parser.add_argument('username')
        parser.add_argument('amount', type=int)
        parser.add_argument('--reason', required=True, help='Audit reason; shell grants have no staff actor.')

    def handle(self, *args, **options):
        try:
            result = grant_coins(options['username'], options['amount'], reason=options['reason'])
        except GameError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(
            self.style.SUCCESS(
                f'Granted {result["granted"]} coins to {result["username"]}. Balance: {result["account"]["balance"]}.'
            )
        )
