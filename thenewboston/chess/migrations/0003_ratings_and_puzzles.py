import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('chess', '0002_chessmatch_moves'),
        ('general', '0002_guestgamesession'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='ChessPuzzleAttempt',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_date', models.DateTimeField(auto_now_add=True)),
                ('modified_date', models.DateTimeField(auto_now=True)),
                ('puzzle_id', models.CharField(max_length=64)),
                ('ply', models.PositiveSmallIntegerField(default=0)),
                (
                    'status',
                    models.CharField(
                        choices=[('active', 'Active'), ('missed', 'Missed'), ('solved', 'Solved')],
                        default='active',
                        max_length=8,
                    ),
                ),
                ('rated', models.BooleanField(default=True)),
                (
                    'guest_session',
                    models.OneToOneField(
                        null=True, on_delete=django.db.models.deletion.CASCADE, to='general.guestgamesession'
                    ),
                ),
                (
                    'user',
                    models.OneToOneField(
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name='chess_puzzle_attempt',
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                'constraints': [
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(('guest_session__isnull', True), ('user__isnull', False)),
                            models.Q(('guest_session__isnull', False), ('rated', False), ('user__isnull', True)),
                            _connector='OR',
                        ),
                        name='chess_puzzle_owner',
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name='ChessRating',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_date', models.DateTimeField(auto_now_add=True)),
                ('modified_date', models.DateTimeField(auto_now=True)),
                (
                    'pool',
                    models.CharField(
                        choices=[
                            ('blitz', 'Blitz'),
                            ('rapid', 'Rapid'),
                            ('classical', 'Classical'),
                            ('puzzles', 'Puzzles'),
                        ],
                        max_length=12,
                    ),
                ),
                ('rating', models.PositiveIntegerField(default=1200)),
                ('peak', models.PositiveIntegerField(default=1200)),
                ('games', models.PositiveIntegerField(default=0)),
                (
                    'user',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name='chess_ratings',
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('user', 'pool'), name='chess_rating_per_pool')],
            },
        ),
        migrations.CreateModel(
            name='ChessRatingEvent',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_date', models.DateTimeField(auto_now_add=True)),
                ('modified_date', models.DateTimeField(auto_now=True)),
                (
                    'pool',
                    models.CharField(
                        choices=[
                            ('blitz', 'Blitz'),
                            ('rapid', 'Rapid'),
                            ('classical', 'Classical'),
                            ('puzzles', 'Puzzles'),
                        ],
                        max_length=12,
                    ),
                ),
                ('puzzle_id', models.CharField(max_length=64, null=True)),
                (
                    'result',
                    models.CharField(choices=[('win', 'Win'), ('draw', 'Draw'), ('loss', 'Loss')], max_length=4),
                ),
                ('opponent_rating', models.PositiveIntegerField()),
                ('before', models.PositiveIntegerField()),
                ('after', models.PositiveIntegerField()),
                (
                    'match',
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='rating_events',
                        to='chess.chessmatch',
                    ),
                ),
                (
                    'user',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name='chess_rating_events',
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                'indexes': [models.Index(fields=['user', 'pool', '-id'], name='chess_rating_history')],
                'constraints': [
                    models.UniqueConstraint(fields=('user', 'match'), name='chess_rate_match_once'),
                    models.UniqueConstraint(fields=('user', 'puzzle_id'), name='chess_rate_puzzle_once'),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(('match__isnull', True), ('pool', 'puzzles'), ('puzzle_id__isnull', False)),
                            models.Q(
                                ('match__isnull', False),
                                ('pool__in', ['blitz', 'rapid', 'classical']),
                                ('puzzle_id__isnull', True),
                            ),
                            _connector='OR',
                        ),
                        name='chess_rating_source',
                    ),
                ],
            },
        ),
    ]
