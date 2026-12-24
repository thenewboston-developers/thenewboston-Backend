"""One-shot operator command; production scheduling is owned by Celery beat."""

from django.core.management.base import BaseCommand

from thenewboston.hearthfront.tasks import sweep_hearthfront


class Command(BaseCommand):
    help = 'Advance Hearthfront battle, alliance war and crafting deadlines once.'

    def handle(self, *args, **options):
        processed = sweep_hearthfront()
        self.stdout.write(f'Processed {processed} expired Hearthfront matches.')
