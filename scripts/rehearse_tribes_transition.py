#!/usr/bin/env python3
# ruff: noqa: E402
"""Forward-only cutover rehearsal in a newly created, automatically dropped database.

Run only with scripts/tribes-local. No production settings, data, wallets, queues,
network payments, reverse migrations, or migration-history deletion are used.
"""

import json
import os
from uuid import uuid4

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'thenewboston.project.settings')

import django

django.setup()

import psycopg2
from django.conf import settings
from django.db import connection, connections
from django.db.migrations.executor import MigrationExecutor
from django.utils.dateparse import parse_datetime
from freezegun import freeze_time
from psycopg2 import sql


def main():
    configured = settings.DATABASES['default']
    if settings.ENV_NAME != 'tribes-disposable-local' or configured['HOST'] != '/tmp/tribes-504-local':
        raise RuntimeError('Use scripts/tribes-local and its dedicated disposable PostgreSQL cluster.')
    database_name = f'tribes_transition_{uuid4().hex}'
    admin = psycopg2.connect(
        dbname='postgres', user=configured['USER'], host=configured['HOST'], port=configured['PORT']
    )
    admin.autocommit = True
    created = False
    try:
        with admin.cursor() as cursor:
            cursor.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(database_name)))
        created = True
        connection.close()
        configured['NAME'] = database_name
        connection.settings_dict['NAME'] = database_name
        executor = MigrationExecutor(connection)
        legacy_target = [target for target in executor.loader.graph.leaf_nodes() if target[0] != 'tribes']
        legacy_target.append(('tribes', '0008_diplomacyreadreceipt'))
        executor.migrate(legacy_target)
        old = executor.loader.project_state(legacy_target).apps
        User = old.get_model('users', 'User')
        Currency = old.get_model('currencies', 'Currency')
        Wallet = old.get_model('wallets', 'Wallet')
        Tournament = old.get_model('tribes', 'Tournament')
        MoneyEntry = old.get_model('tribes', 'MoneyEntry')
        ActionReceipt = old.get_model('tribes', 'ActionReceipt')
        TournamentRestart = old.get_model('tribes', 'TournamentRestart')
        user = User.objects.create(username='synthetic-accounting-player')
        currency = Currency.objects.create(owner_id=user.pk, ticker='TNB', domain=None)
        wallet = Wallet.objects.create(owner_id=user.pk, currency_id=currency.pk, balance=9550)
        sentinel = old.get_model('social', 'Post').objects.create(owner_id=user.pk, content='Unrelated sentinel')
        ids = []
        for index in range(3):
            tournament = Tournament.objects.create(
                title=f'Synthetic old tournament {index}',
                max_players=16,
                status='finished',
                currency_id=currency.pk,
                starts_at=parse_datetime('2026-11-30T12:00:00Z'),
                ends_at=parse_datetime('2026-12-06T23:00:00Z'),
                total_deposited=500,
                total_withdrawn=350,
                system_revenue=150,
                state={
                    'tribes': [{'id': 1, 'founder_id': user.pk, 'members': [{'id': user.pk}], 'treasury': 0}],
                    'jobs': [{'id': 2, 'kind': 'settle', 'status': 'cancelled', 'reserved_tnb': 50}],
                    'listings': [{'id': 3, 'kind': 'buy', 'quantity': 0, 'price': 5}],
                    'messages': [{'id': 4, 'text': 'Old gameplay'}],
                },
            )
            ids.append(tournament.pk)
            MoneyEntry.objects.create(tournament_id=tournament.pk, wallet_id=wallet.pk, amount=500, reason='deposit')
            MoneyEntry.objects.create(
                tournament_id=tournament.pk, wallet_id=wallet.pk, amount=-350, reason='tournament_refund'
            )
            ActionReceipt.objects.create(
                tournament_id=tournament.pk,
                actor_id=user.pk,
                request_id=uuid4(),
                fingerprint='synthetic',
                action='deposit',
            )
            old.get_model('tribes', 'TournamentParticipant').objects.create(
                tournament_id=tournament.pk, user_id=user.pk
            )
            old.get_model('tribes', 'Activity').objects.create(
                tournament_id=tournament.pk, tribe_id=1, text='Old gameplay'
            )
        restart = TournamentRestart.objects.create(
            operation_key=uuid4(),
            actor_id=user.pk,
            specification={},
            snapshot={'financial_source': 'preserved'},
            result={'topup_receipts': [{'wallet_id': wallet.pk, 'amount': 10}]},
        )
        # Apply the additive accounting boundary first, without any reverse operation.
        executor = MigrationExecutor(connection)
        executor.migrate([('tribes', '0009_accounting_transition')])
        from thenewboston.game_rewards.models import GameFund
        from thenewboston.tribes.accounting import (
            enable_tribes,
            pause_tribes,
            transfer_historical_revenue,
            transition_gameplay,
            verify_accounting,
            verify_fund,
        )
        from thenewboston.tribes.models import (
            Tournament as CurrentTournament,
            TournamentRevenueTransfer,
            TribesTransition,
        )

        with freeze_time('2026-12-08T12:00:00Z'):
            pause_tribes()
            plan = transfer_historical_revenue(ids)
            assert not GameFund.objects.exists() and not TournamentRevenueTransfer.objects.exists()
            transfer_historical_revenue(ids, apply=True)
            transfer_historical_revenue(ids, apply=True)
            assert GameFund.objects.get().balance == 450
            key = uuid4()
            transition_gameplay(operation_key=key, tournament_ids=ids)
            assert CurrentTournament.objects.exclude(state={}).count() == 3
            transition_gameplay(operation_key=key, tournament_ids=ids, apply=True)
            retry = transition_gameplay(operation_key=key, tournament_ids=ids, apply=True)
            assert retry['already_applied']
        # Install new gameplay tables only after old gameplay has been explicitly retired.
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        for tournament in CurrentTournament.objects.all():
            assert tournament.state == {} and tournament.gameplay_retired_at
            assert verify_accounting(tournament) == 0
        assert verify_fund() == {'balance': 450, 'tournament_revenue': 450}
        assert Wallet.objects.get(pk=wallet.pk).balance == 9550
        assert User.objects.filter(pk=user.pk).exists()
        assert MoneyEntry.objects.count() == 6 and ActionReceipt.objects.count() == 3
        assert TournamentRestart.objects.get(pk=restart.pk).result['topup_receipts'][0]['amount'] == 10
        assert old.get_model('social', 'Post').objects.get(pk=sentinel.pk).content == 'Unrelated sentinel'
        assert TribesTransition.objects.count() == 1
        assert not old.get_model('tribes', 'Activity').objects.exists()
        assert not old.get_model('tribes', 'TournamentParticipant').objects.exists()
        enable_tribes()
        print(
            json.dumps(
                {
                    'result': 'passed',
                    'synthetic_tournaments': len(ids),
                    'transferred_tnb': 450,
                    'wallet_balance_unchanged': 9550,
                    'preserved_wallet_receipts': 6,
                    'preserved_action_receipts': 3,
                    'preserved_restart_receipts': 1,
                    'unrelated_post_preserved': True,
                    'retry_did_not_duplicate': True,
                    'forward_migration_path': '0008 -> 0009 -> explicit reset -> latest',
                    'database_is_disposable': True,
                    'dry_run_plan': plan,
                },
                sort_keys=True,
            )
        )
    finally:
        connections.close_all()
        if created:
            with admin.cursor() as cursor:
                cursor.execute(sql.SQL('DROP DATABASE {}').format(sql.Identifier(database_name)))
        admin.close()


if __name__ == '__main__':
    main()
