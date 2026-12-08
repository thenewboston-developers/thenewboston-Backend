"""Unread correspondence belongs to each reader and survives history pagination."""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone
from freezegun import freeze_time
from model_bakery import baker

from thenewboston.tribes.models import DiplomacyReadReceipt, Tournament
from thenewboston.tribes.services import add_participant, assign_participant, create_country

from .test_integrity import action, client_for, snapshot
from .test_messages import send

pytestmark = pytest.mark.django_db(transaction=True)


def unread(game, reader='bob'):
    return snapshot(game[reader], game['tournament'])['diplomacy_unread']


def mark_read(game, message, *, client=None, expected=200, **fields):
    response = (client or game['bob']).post(
        '/api/tribes/messages/read',
        {
            'tournament_id': game['tournament'].pk,
            'tribe_id': message['from_tribe_id'],
            'message_id': message['id'],
            **fields,
        },
        format='json',
    )
    assert response.status_code == expected, response.data
    return response.data


def test_unread_is_incoming_only_and_reading_is_explicit_and_per_member(tribes_game):
    game = tribes_game
    teammate = baker.make('users.User')
    add_participant(game['tournament'].pk, teammate.pk, actor=game['admin'])
    assign_participant(game['tournament'].pk, teammate.pk, game['bob_tribe'], actor=game['admin'])
    incoming = send(game, 'alice', 'bob', 'Peace?')
    send(game, 'bob', 'bob', 'Team chat')
    send(game, 'bob', 'alice', 'Our reply')
    expected = [
        {
            'tribe_id': game['alice_tribe'],
            'unread_count': 1,
            'latest_message_id': incoming['id'],
            'first_unread_id': incoming['id'],
        }
    ]
    assert unread(game) == expected
    assert snapshot(client_for(teammate), game['tournament'])['diplomacy_unread'] == expected

    # Polling state and fetching history never acknowledge a conversation.
    game['bob'].get('/api/tribes/messages', {'tournament_id': game['tournament'].pk})
    assert unread(game) == expected
    assert mark_read(game, incoming)['diplomacy_unread'] == [
        {**expected[0], 'unread_count': 0, 'first_unread_id': None}
    ]
    assert unread(game)[0]['unread_count'] == 0
    assert snapshot(client_for(teammate), game['tournament'])['diplomacy_unread'] == expected


def test_acknowledging_old_messages_never_consumes_new_arrivals_or_moves_backwards(tribes_game):
    game = tribes_game
    first = send(game, 'alice', 'bob', 'First')
    with freeze_time(timezone.now() + timedelta(seconds=3)):
        second = send(game, 'alice', 'bob', 'Second')
    assert mark_read(game, first)['diplomacy_unread'][0]['unread_count'] == 1
    assert mark_read(game, second)['diplomacy_unread'][0]['unread_count'] == 0
    assert mark_read(game, first)['diplomacy_unread'][0]['unread_count'] == 0
    assert DiplomacyReadReceipt.objects.get().message_id == second['id']


def test_unread_and_conversation_history_include_letters_older_than_recent_state(tribes_game):
    game = tribes_game
    letter = send(game, 'alice', 'bob', 'An older diplomatic letter')
    tournament = Tournament.objects.get(pk=game['tournament'].pk)
    for index in range(205):
        tournament.state['messages'].append(
            {
                **letter,
                'id': tournament.state['next_id'],
                'from_tribe_id': game['bob_tribe'],
                'to_tribe_id': game['bob_tribe'],
                'text': f'Team message {index}',
            }
        )
        tournament.state['next_id'] += 1
    tournament.save(update_fields=['state'])
    state = snapshot(game['bob'], tournament)
    assert len(state['messages']) == 200
    assert letter['id'] not in [message['id'] for message in state['messages']]
    assert state['diplomacy_unread'] == [
        {
            'tribe_id': game['alice_tribe'],
            'unread_count': 1,
            'latest_message_id': letter['id'],
            'first_unread_id': letter['id'],
        }
    ]
    page = game['bob'].get('/api/tribes/messages', {'tournament_id': tournament.pk, 'tribe_id': game['alice_tribe']})
    assert [message['id'] for message in page.data['results']] == [letter['id']]
    assert page.data['next_before'] is None
    private = game['bob'].get('/api/tribes/messages', {'tournament_id': tournament.pk, 'tribe_id': game['bob_tribe']})
    assert len(private.data['results']) == 100
    assert letter['id'] not in [message['id'] for message in private.data['results']]
    older = game['bob'].get(
        '/api/tribes/messages',
        {'tournament_id': tournament.pk, 'tribe_id': game['bob_tribe'], 'before': private.data['next_before']},
    )
    assert len(older.data['results']) == 100
    assert max(message['id'] for message in older.data['results']) < private.data['next_before']


def test_deleting_unread_letters_removes_the_badge_but_edits_do_not_restore_it(tribes_game):
    game = tribes_game
    letter = send(game, 'alice', 'bob', 'Peace?')
    mark_read(game, letter)
    action(game['alice'], game['tournament'], 'edit_message', message_id=letter['id'], text='Still peace?')
    assert unread(game)[0]['unread_count'] == 0
    with freeze_time(timezone.now() + timedelta(seconds=3)):
        newer = send(game, 'alice', 'bob', 'Never mind')
    assert unread(game)[0]['unread_count'] == 1
    action(game['alice'], game['tournament'], 'delete_message', message_id=newer['id'])
    assert unread(game)[0]['unread_count'] == 0
    assert unread(game)[0]['latest_message_id'] == letter['id']
    mark_read(game, newer)


def test_read_cursors_cannot_expose_or_acknowledge_other_conversations(tribes_game):
    game = tribes_game
    other_user = baker.make('users.User')
    add_participant(game['tournament'].pk, other_user.pk, actor=game['admin'])
    third = create_country(game['tournament'].pk, country_code='DE', actor=game['admin'])
    assign_participant(third.pk, other_user.pk, third.state['tribes'][-1]['id'], actor=game['admin'])
    outsider = client_for(other_user)
    letter = send(game, 'alice', 'bob', 'Secret diplomacy')
    own = send(game, 'bob', 'bob', 'Private chat')
    mark_read(game, letter, client=outsider, expected=404)
    mark_read(game, own, client=outsider, expected=404)
    mark_read(game, letter, tribe_id=game['bob_tribe'], expected=404)
    mark_read(game, letter, message_id=999999, expected=404)
    mark_read(game, letter, client=client_for(baker.make('users.User')), expected=403)
    mark_read(game, letter, client=client_for(), expected=401)
    assert not DiplomacyReadReceipt.objects.exists()
    assert snapshot(client_for(), game['tournament'])['diplomacy_unread'] == []
    assert snapshot(outsider, game['tournament'])['diplomacy_unread'] == []
    page = outsider.get(
        '/api/tribes/messages', {'tournament_id': game['tournament'].pk, 'tribe_id': game['alice_tribe']}
    )
    assert page.data['results'] == []


def test_reading_remains_available_after_tournament_finishes(tribes_game):
    game = tribes_game
    letter = send(game, 'alice', 'bob', 'A final letter')
    Tournament.objects.filter(pk=game['tournament'].pk).update(status='finished')
    assert mark_read(game, letter)['diplomacy_unread'][0]['unread_count'] == 0


def test_sent_messages_keep_the_request_id_for_exact_optimistic_reconciliation(tribes_game):
    game = tribes_game
    request_id = uuid4()
    first = action(game['alice'], game['tournament'], 'message', text='Hello team', request_id=request_id)
    retry = action(game['alice'], game['tournament'], 'message', text='Hello team', request_id=request_id)
    assert first['messages'] == retry['messages']
    assert first['messages'][-1]['request_id'] == str(request_id)
    assert snapshot(game['alice'], game['tournament'])['messages'][-1]['request_id'] == str(request_id)
    page = game['alice'].get('/api/tribes/messages', {'tournament_id': game['tournament'].pk})
    assert page.data['results'][0]['request_id'] == str(request_id)
