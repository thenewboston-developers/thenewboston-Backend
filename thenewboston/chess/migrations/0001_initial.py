import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

import thenewboston.chess.rules


class Migration(migrations.Migration):
    initial = True

    dependencies = [
        ('currencies', '0008_whitepaper'),
        ('general', '0002_guestgamesession'),
        ('wallets', '0003_alter_wallet_created_date_alter_wallet_modified_date'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='ChessMatch',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_date', models.DateTimeField(auto_now_add=True)),
                ('modified_date', models.DateTimeField(auto_now=True)),
                ('request_id', models.UUIDField(default=uuid.uuid4)),
                ('mode', models.CharField(choices=[('computer', 'Computer'), ('human', 'Human')], max_length=8)),
                ('difficulty', models.CharField(default='normal', max_length=6)),
                ('computer_reward', models.JSONField(blank=True, null=True)),
                (
                    'status',
                    models.CharField(
                        choices=[
                            ('pending', 'Pending'),
                            ('active', 'Active'),
                            ('finished', 'Finished'),
                            ('cancelled', 'Cancelled'),
                            ('declined', 'Declined'),
                            ('expired', 'Expired'),
                        ],
                        db_index=True,
                        default='pending',
                        max_length=16,
                    ),
                ),
                ('stake_amount', models.PositiveBigIntegerField(default=0)),
                ('prize_pool_total', models.PositiveBigIntegerField(default=0)),
                ('settled', models.BooleanField(default=False)),
                ('host_side', models.CharField(choices=[('black', 'Black'), ('white', 'White')], max_length=5)),
                ('position', models.JSONField(default=thenewboston.chess.rules.initial_position)),
                ('history', models.JSONField(blank=True, default=list)),
                (
                    'active_side',
                    models.CharField(
                        blank=True, choices=[('black', 'Black'), ('white', 'White')], max_length=5, null=True
                    ),
                ),
                ('last_move', models.JSONField(blank=True, null=True)),
                ('move_count', models.PositiveSmallIntegerField(default=0)),
                ('time_limit_seconds', models.PositiveIntegerField(default=900)),
                ('clock_black_ms', models.PositiveIntegerField(default=900000)),
                ('clock_white_ms', models.PositiveIntegerField(default=900000)),
                ('turn_started_at', models.DateTimeField(blank=True, null=True)),
                ('expires_at', models.DateTimeField(blank=True, null=True)),
                ('finished_at', models.DateTimeField(blank=True, null=True)),
                (
                    'winner',
                    models.CharField(
                        blank=True, choices=[('black', 'Black'), ('white', 'White')], max_length=5, null=True
                    ),
                ),
                ('result_reason', models.CharField(blank=True, max_length=24)),
                ('version', models.PositiveIntegerField(default=1)),
                (
                    'currency',
                    models.ForeignKey(
                        blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, to='currencies.currency'
                    ),
                ),
                (
                    'guest',
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='chess_as_guest',
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    'guest_session',
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        to='general.guestgamesession',
                    ),
                ),
                (
                    'host',
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='chess_as_host',
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    'rematch_of',
                    models.ForeignKey(
                        blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, to='chess.chessmatch'
                    ),
                ),
            ],
            options={
                'ordering': ['-created_date'],
            },
        ),
        migrations.CreateModel(
            name='ChessLedgerEntry',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_date', models.DateTimeField(auto_now_add=True)),
                ('modified_date', models.DateTimeField(auto_now=True)),
                (
                    'action',
                    models.CharField(
                        choices=[('stake', 'Stake'), ('refund', 'Refund'), ('payout', 'Payout')], max_length=12
                    ),
                ),
                ('amount', models.BigIntegerField()),
                ('wallet', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='wallets.wallet')),
                (
                    'match',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name='ledger_entries',
                        to='chess.chessmatch',
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name='ChessEvent',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_date', models.DateTimeField(auto_now_add=True)),
                ('modified_date', models.DateTimeField(auto_now=True)),
                ('version', models.PositiveIntegerField()),
                ('event_type', models.CharField(max_length=24)),
                ('payload', models.JSONField(default=dict)),
                (
                    'match',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, related_name='events', to='chess.chessmatch'
                    ),
                ),
            ],
            options={
                'ordering': ['version'],
            },
        ),
        migrations.AddConstraint(
            model_name='chessmatch',
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(('guest_session__isnull', True), ('host__isnull', False)),
                    models.Q(
                        ('guest_session__isnull', False),
                        ('host__isnull', True),
                        ('mode', 'computer'),
                        ('stake_amount', 0),
                    ),
                    _connector='OR',
                ),
                name='chess_owner',
            ),
        ),
        migrations.AddConstraint(
            model_name='chessmatch',
            constraint=models.UniqueConstraint(fields=('guest_session', 'request_id'), name='chess_guest_request_once'),
        ),
        migrations.AddConstraint(
            model_name='chessmatch',
            constraint=models.UniqueConstraint(fields=('host', 'request_id'), name='chess_create_request_once'),
        ),
        migrations.AddConstraint(
            model_name='chessmatch',
            constraint=models.CheckConstraint(
                condition=models.Q(('host', models.F('guest')), _negated=True), name='chess_distinct_players'
            ),
        ),
        migrations.AddConstraint(
            model_name='chessmatch',
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(('guest__isnull', False), ('mode', 'human')),
                    models.Q(('guest__isnull', True), ('mode', 'computer'), ('stake_amount', 0)),
                    _connector='OR',
                ),
                name='chess_mode_players',
            ),
        ),
        migrations.AddConstraint(
            model_name='chessmatch',
            constraint=models.CheckConstraint(
                condition=models.Q(('stake_amount__lte', 1000000000)), name='chess_stake_cap'
            ),
        ),
        migrations.AddConstraint(
            model_name='chessmatch',
            constraint=models.CheckConstraint(
                condition=models.Q(('time_limit_seconds__in', [300, 600, 900, 1800])), name='chess_clock'
            ),
        ),
        migrations.AddConstraint(
            model_name='chessmatch',
            constraint=models.CheckConstraint(
                condition=models.Q(('host_side__in', ['black', 'white'])), name='chess_host_side'
            ),
        ),
        migrations.AddConstraint(
            model_name='chessledgerentry',
            constraint=models.UniqueConstraint(fields=('match', 'wallet', 'action'), name='chess_ledger_once'),
        ),
        migrations.AddConstraint(
            model_name='chessevent',
            constraint=models.UniqueConstraint(fields=('match', 'version'), name='chess_event_version'),
        ),
    ]
