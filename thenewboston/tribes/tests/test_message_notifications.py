"""Telling citizens about the messages they have not read yet: one notification for each conversation."""

from datetime import timedelta
from itertools import count

import pytest
from django.apps import apps
from django.utils import timezone
from freezegun import freeze_time
from model_bakery import baker

from thenewboston.notifications.consumers import NotificationConsumer
from thenewboston.notifications.models import Notification
from thenewboston.tribes import unread
from thenewboston.tribes.models import DiplomacyReadReceipt, Tournament
from thenewboston.tribes.services import add_participant, assign_participant, create_country

from .test_integrity import action, client_for, snapshot

pytestmark = pytest.mark.django_db(transaction=True)

migration = __import__('thenewboston.tribes.migrations.0016_country_chat_read_positions', fromlist=['start_at_latest'])


@pytest.fixture
def streamed(monkeypatch):
    """The message notifications pushed to open pages, in the order they were pushed."""
    sent = []

    def stream(notification):
        if notification.payload['notification_type'] == 'TRIBES_NEW_MESSAGES':
            sent.append(notification.pk)

    monkeypatch.setattr(Notification, 'stream', stream)
    return sent


@pytest.fixture
def withdrawn(monkeypatch):
    """The notifications open pages were told to drop, as (owner, notification)."""
    dropped = []
    monkeypatch.setattr(
        NotificationConsumer,
        'stream_removal',
        lambda *, owner_id, notification_id: dropped.append((owner_id, notification_id)),
    )
    return dropped


@pytest.fixture
def game(tribes_game, streamed, withdrawn):
    """Alice leads the United States with Ada and Eve. Bob leads India, and Carol leads Germany."""
    tournament, admin = tribes_game['tournament'], tribes_game['admin']
    ada = baker.make('users.User', username='ada_99')
    eve = baker.make('users.User', username='eve')
    carol = baker.make('users.User', username='carol')
    for user in (ada, eve, carol):
        add_participant(tournament.pk, user.pk, actor=admin)
    for user in (ada, eve):
        assign_participant(tournament.pk, user.pk, tribes_game['alice_tribe'], actor=admin)
    third = create_country(tournament.pk, country_code='DE', actor=admin)
    assign_participant(third.pk, carol.pk, third.state['tribes'][-1]['id'], actor=admin)
    clock = count(1)
    return {
        **tribes_game,
        'ada': client_for(ada),
        'ada_user': ada,
        'alice_user': tribes_game['alice_wallet'].owner,
        'bob_user': tribes_game['bob_wallet'].owner,
        'carol': client_for(carol),
        'carol_tribe': third.state['tribes'][-1]['id'],
        'carol_user': carol,
        # Every message is sent a few seconds after the one before, so none is refused as sent too soon
        'clock': lambda: timezone.now() + timedelta(seconds=3 * next(clock)),
        'eve': client_for(eve),
        'eve_user': eve,
    }


def send(game, sender, recipient, text='', **fields):
    tribe = game[f'{recipient}_tribe']
    with freeze_time(game['clock']()):
        state = action(game[sender], game['tournament'], 'message', to_tribe_id=tribe, text=text, **fields)
    return next(message for message in reversed(state['messages']) if message['text'] == text)


def told(user):
    return list(
        Notification.objects.filter(owner=user, payload__notification_type='TRIBES_NEW_MESSAGES').order_by('pk')
    )


def read(game, reader, message, *, tribe=None):
    response = game[reader].post(
        '/api/tribes/messages/read',
        {
            'tournament_id': game['tournament'].pk,
            'tribe_id': tribe or message['from_tribe_id'],
            'message_id': message['id'],
        },
        format='json',
    )
    assert response.status_code == 200, response.data
    return response.data


def person(user):
    return {'id': user.pk, 'username': user.username, 'avatar': None}


def country(game, owner):
    tribe = next(t for t in Tournament.objects.get(pk=game['tournament'].pk).state['tribes'] if t['id'] == game[owner])
    return {'id': tribe['id'], 'name': tribe['name'], 'country_code': tribe['country_code']}


def test_a_message_in_the_country_chat_is_one_notification_for_every_other_citizen(game, streamed):
    message = send(game, 'alice', 'alice', 'Who can gather timber?')

    assert told(game['alice_user']) == []
    assert told(game['bob_user']) == told(game['carol_user']) == []
    [for_ada] = told(game['ada_user'])
    [for_eve] = told(game['eve_user'])
    us = country(game, 'alice_tribe')
    assert for_ada.payload == {
        'notification_type': 'TRIBES_NEW_MESSAGES',
        'tournament_id': game['tournament'].pk,
        'tournament_title': game['tournament'].title,
        'tribe': us,
        'from_tribe': us,
        'unread_count': 1,
        'first_unread_id': message['id'],
        'message_id': message['id'],
        'message_preview': 'Who can gather timber?',
        'image_count': 0,
        'author': person(game['alice_user']),
        'authors': [person(game['alice_user'])],
        'author_count': 1,
    }
    assert for_eve.payload == for_ada.payload
    assert not for_ada.is_read
    assert sorted(streamed) == sorted([for_ada.pk, for_eve.pk])
    assert snapshot(game['ada'], game['tournament'])['chat_unread'] == {
        'unread_count': 1,
        'latest_message_id': message['id'],
        'first_unread_id': message['id'],
    }
    assert snapshot(game['alice'], game['tournament'])['chat_unread'] == {
        'unread_count': 0,
        'latest_message_id': 0,
        'first_unread_id': None,
    }


def test_more_messages_rewrite_the_same_notification_and_bring_it_back_to_the_top(game, streamed):
    first = send(game, 'alice', 'alice', 'Who can gather timber?')
    [notification] = told(game['ada_user'])
    # Seeing it in the list is not reading the conversation
    notification.is_read = True
    notification.save()
    send(game, 'eve', 'alice', 'I can')
    with freeze_time(timezone.now() + timedelta(minutes=5)):
        latest = send(game, 'alice', 'alice', 'Great, take the forest by the river')

    [again] = told(game['ada_user'])
    assert again.pk == notification.pk
    assert not again.is_read
    assert again.created_date > notification.created_date
    assert again.payload['unread_count'] == 3
    assert again.payload['first_unread_id'] == first['id']
    assert again.payload['message_id'] == latest['id']
    assert again.payload['message_preview'] == 'Great, take the forest by the river'
    assert again.payload['authors'] == [person(game['alice_user']), person(game['eve_user'])]
    assert again.payload['author_count'] == 2
    assert streamed.count(notification.pk) == 3
    # Eve's own message is not news to her
    assert told(game['eve_user'])[0].payload['unread_count'] == 2


def test_a_letter_is_told_to_the_country_it_was_sent_to(game):
    letter = send(game, 'bob', 'alice', 'Shall we trade iron for wheat?')

    assert told(game['bob_user']) == []
    assert told(game['carol_user']) == []
    for user in ('alice_user', 'ada_user', 'eve_user'):
        [notification] = told(game[user])
        assert notification.payload['tribe'] == country(game, 'alice_tribe')
        assert notification.payload['from_tribe'] == country(game, 'bob_tribe')
        assert notification.payload['message_id'] == letter['id']
    # The answer is news to India, and not to the other citizens of the United States who can read it
    send(game, 'alice', 'bob', 'Deal')
    assert [n.payload['from_tribe']['id'] for n in told(game['bob_user'])] == [game['alice_tribe']]
    assert len(told(game['ada_user'])) == 1


def test_the_country_chat_and_each_country_that_writes_have_their_own_notification(game):
    send(game, 'alice', 'alice', 'Hello team')
    send(game, 'bob', 'alice', 'Hello from India')
    send(game, 'carol', 'alice', 'Hello from Germany')

    assert [n.payload['from_tribe']['id'] for n in told(game['ada_user'])] == [
        game['alice_tribe'],
        game['bob_tribe'],
        game['carol_tribe'],
    ]


def test_a_tagged_citizen_hears_of_the_message_through_the_mention_only(game, streamed):
    tagging = send(game, 'alice', 'alice', 'Can you build the furnace, @ada_99?')

    assert told(game['ada_user']) == []
    assert Notification.objects.filter(owner=game['ada_user'], payload__notification_type='TRIBES_MENTION').exists()
    assert told(game['eve_user'])[0].payload['message_id'] == tagging['id']
    # A later message is news again, and what is unread still counts the tagging one
    send(game, 'eve', 'alice', 'I will help')
    [notification] = told(game['ada_user'])
    assert notification.payload['unread_count'] == 2
    assert notification.payload['first_unread_id'] == tagging['id']


def test_reading_the_conversation_marks_its_notification_read(game, streamed):
    first = send(game, 'alice', 'alice', 'One')
    second = send(game, 'alice', 'alice', 'Two')
    [notification] = told(game['ada_user'])
    streamed.clear()

    answer = read(game, 'ada', first)
    assert answer['chat_unread'] == {
        'unread_count': 1,
        'latest_message_id': second['id'],
        'first_unread_id': second['id'],
    }
    notification.refresh_from_db()
    assert not notification.is_read
    assert (notification.payload['unread_count'], notification.payload['first_unread_id']) == (1, second['id'])

    answer = read(game, 'ada', second)
    assert answer['chat_unread']['unread_count'] == 0
    notification.refresh_from_db()
    assert notification.is_read
    # A read notification keeps saying what arrived
    assert notification.payload['message_id'] == second['id']
    assert streamed == [notification.pk, notification.pk]
    # Reading again changes nothing, and Eve has still not read anything
    read(game, 'ada', second)
    assert streamed == [notification.pk, notification.pk]
    assert not told(game['eve_user'])[0].is_read


def test_reading_letters_marks_the_notification_of_their_country_read(game):
    letter = send(game, 'bob', 'alice', 'Peace?')
    send(game, 'alice', 'alice', 'India wrote to us')

    read(game, 'ada', letter)

    letters, chat = told(game['ada_user'])
    assert not chat.is_read
    assert letters.is_read


def test_editing_a_message_rewrites_the_notification_without_bringing_it_back(game, streamed):
    message = send(game, 'alice', 'alice', 'Meet at the quary')
    [notification] = told(game['ada_user'])
    streamed.clear()

    with freeze_time(game['clock']()):
        action(game['alice'], game['tournament'], 'edit_message', message_id=message['id'], text='Meet at the quarry')

    [edited] = told(game['ada_user'])
    assert edited.payload['message_preview'] == 'Meet at the quarry'
    assert edited.created_date == notification.created_date
    assert notification.pk in streamed


def test_deleting_the_messages_a_notification_was_about_removes_it(game, withdrawn):
    first = send(game, 'alice', 'alice', 'One')
    second = send(game, 'eve', 'alice', 'Two')
    [notification] = told(game['ada_user'])

    with freeze_time(game['clock']()):
        action(game['eve'], game['tournament'], 'delete_message', message_id=second['id'])
    notification.refresh_from_db()
    assert notification.payload['unread_count'] == 1
    assert notification.payload['message_id'] == first['id']
    assert notification.payload['authors'] == [person(game['alice_user'])]

    with freeze_time(game['clock']()):
        action(game['alice'], game['tournament'], 'delete_message', message_id=first['id'])
    assert told(game['ada_user']) == []
    assert (game['ada_user'].pk, notification.pk) in withdrawn
    assert snapshot(game['ada'], game['tournament'])['chat_unread']['unread_count'] == 0


def test_a_message_of_pictures_says_how_many_it_has(game, monkeypatch):
    message = send(game, 'alice', 'alice', 'Our camp')
    tournament = Tournament.objects.get(pk=game['tournament'].pk)
    stored = next(m for m in tournament.state['messages'] if m['id'] == message['id'])
    stored.update(text='', images=[{'id': 1, 'image': 'a.jpg', 'width': 1, 'height': 1}] * 2)
    unread.revise(tournament, stored)

    [notification] = told(game['ada_user'])
    assert (notification.payload['message_preview'], notification.payload['image_count']) == ('', 2)


def test_a_citizen_who_joins_starts_reading_at_the_latest_message(game):
    for index in range(3):
        send(game, 'alice', 'alice', f'Message {index}')
    newcomer = baker.make('users.User', username='newcomer')
    add_participant(game['tournament'].pk, newcomer.pk, actor=game['admin'])
    assign_participant(game['tournament'].pk, newcomer.pk, game['alice_tribe'], actor=game['admin'])
    client = client_for(newcomer)

    assert snapshot(client, game['tournament'])['chat_unread']['unread_count'] == 0
    send(game, 'ada', 'alice', 'Welcome!')
    assert snapshot(client, game['tournament'])['chat_unread']['unread_count'] == 1
    assert told(newcomer)[0].payload['unread_count'] == 1


def test_a_citizen_who_leaves_loses_the_notifications_of_their_old_country(game, withdrawn):
    send(game, 'alice', 'alice', 'Hello team')
    send(game, 'bob', 'alice', 'Hello from India')
    held = [notification.pk for notification in told(game['eve_user'])]
    assert len(held) == 2

    assign_participant(game['tournament'].pk, game['eve_user'].pk, None, actor=game['admin'])

    assert told(game['eve_user']) == []
    assert sorted(pk for owner, pk in withdrawn if owner == game['eve_user'].pk) == sorted(held)
    assert len(told(game['ada_user'])) == 2


def test_a_failure_to_notify_never_stops_the_message(game, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError('notifications are down')

    monkeypatch.setattr(unread, '_payload', broken)
    message = send(game, 'alice', 'alice', 'Still sent')

    assert message['text'] == 'Still sent'
    assert told(game['ada_user']) == []


def test_existing_citizens_start_reading_their_country_chat_at_its_latest_message(game):
    send(game, 'alice', 'alice', 'Before')
    latest = send(game, 'ada', 'alice', 'Latest')
    send(game, 'bob', 'alice', 'A letter stays unread')
    DiplomacyReadReceipt.objects.all().delete()

    migration.start_at_latest(apps, None)

    places = set(DiplomacyReadReceipt.objects.values_list('user_id', 'tribe_id', 'from_tribe_id', 'message_id'))
    us = game['alice_tribe']
    assert places == {
        (user.pk, us, us, latest['id']) for user in (game['alice_user'], game['ada_user'], game['eve_user'])
    }
    assert snapshot(game['eve'], game['tournament'])['chat_unread']['unread_count'] == 0
    assert snapshot(game['eve'], game['tournament'])['diplomacy_unread'][0]['unread_count'] == 1
    # Running it again changes nothing
    migration.start_at_latest(apps, None)
    assert DiplomacyReadReceipt.objects.count() == 3
