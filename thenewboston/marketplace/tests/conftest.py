import pytest
from django.contrib.auth.models import Permission

from thenewboston.wallets.models import Wallet

from .factories import make_user


@pytest.fixture(autouse=True)
def no_streams(monkeypatch):
    """Streams run after commit in production. Tests check balances and notifications in the database instead."""
    monkeypatch.setattr(Wallet, 'stream', lambda self: None)
    monkeypatch.setattr(
        'thenewboston.notifications.consumers.NotificationConsumer.stream_notification', lambda **kwargs: None
    )


@pytest.fixture
def creator(bucky):
    return bucky


@pytest.fixture
def developer(dmitry):
    return dmitry


@pytest.fixture
def outsider(db):
    return make_user('outsider')


@pytest.fixture
def moderator(db):
    user = make_user('moderator', is_staff=True)
    user.user_permissions.add(Permission.objects.get(codename='resolve_bountydispute'))
    # Drop the permission cache baker may have filled
    return type(user).objects.get(pk=user.pk)


@pytest.fixture
def creator_wallet(bucky_tnb_wallet):
    return bucky_tnb_wallet


@pytest.fixture
def developer_wallet(dmitry_tnb_wallet):
    # A plain update: saving a wallet needs a transaction, which transactional (race) tests do not open
    Wallet.objects.filter(pk=dmitry_tnb_wallet.pk).update(balance=100)
    dmitry_tnb_wallet.refresh_from_db()
    return dmitry_tnb_wallet
