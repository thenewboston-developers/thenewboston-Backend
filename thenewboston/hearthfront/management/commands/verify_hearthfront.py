"""Read-only deployment smoke check for Hearthfront's schema, rules, and worker registration."""

import json

from django.apps import apps
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from thenewboston.hearthfront import catalog, editions
from thenewboston.hearthfront.models import Account, Match
from thenewboston.hearthfront.services import MAX_COINS, rules
from thenewboston.project.celery import app


class Command(BaseCommand):
    help = 'Verify Hearthfront tables, catalog, coin bounds, and scheduled timers without changing player data.'

    def handle(self, *args, **options):
        expected_tables = {model._meta.db_table for model in apps.get_app_config('hearthfront').get_models()}
        missing_tables = expected_tables - set(connection.introspection.table_names())
        if missing_tables:
            raise CommandError(f'Hearthfront migrations are missing tables: {", ".join(sorted(missing_tables))}.')

        if len(catalog.CARD_DEFINITIONS) < 128:
            raise CommandError('The Hearthfront card catalog is incomplete.')
        if len(catalog.STARTER_IDS) * catalog.MAX_COPIES != catalog.DECK_SIZE:
            raise CommandError('The starter collection cannot form the expected battle deck.')
        if any(card_id not in catalog.CARD_DEFINITIONS for card_id in catalog.STARTER_IDS):
            raise CommandError('A starter card is missing from the catalog.')
        if set(editions.CHAPTER_BOSSES) != set(editions.EDITIONS) - {editions.FOUNDING_EDITION}:
            raise CommandError('A campaign chapter is missing its boss configuration.')

        task_name = 'tasks.sweep_hearthfront'
        if not any(entry.get('task') == task_name for entry in settings.CELERY_BEAT_SCHEDULE.values()):
            raise CommandError('The Hearthfront match, war, and crafting sweep is not scheduled.')
        app.loader.import_default_modules()
        if task_name not in app.tasks:
            raise CommandError('Celery does not register the Hearthfront timer task.')
        if Account.objects.filter(balance__gt=MAX_COINS).exists():
            raise CommandError('A Hearthfront wallet exceeds its supported coin limit.')

        result = {
            'active_matches': Match.objects.filter(status='active').count(),
            'cards': len(catalog.CARD_DEFINITIONS),
            'editions': len(editions.EDITIONS),
            'game_wallets': Account.objects.count(),
            'rules': rules(),
            'scheduled_task': task_name,
            'tables': len(expected_tables),
        }
        self.stdout.write(self.style.SUCCESS(f'Hearthfront verified: {json.dumps(result, sort_keys=True)}'))
