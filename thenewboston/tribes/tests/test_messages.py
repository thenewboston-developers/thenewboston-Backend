"""Editing, deleting and reacting to chat messages, in tribe chat and in letters between tribes."""

from datetime import timedelta

import pytest
from django.utils import timezone
from model_bakery import baker

from thenewboston.tribes.models import Activity, Tournament
from thenewboston.tribes.rules import REACTIONS
from thenewboston.tribes.services import add_participant, assign_participant, create_country

from .test_integrity import action, client_for, snapshot

pytestmark = pytest.mark.django_db(transaction=True)


def send(game, sender, recipient, text):
    """Send a message and return it as the sender gets it back."""
    state = action(game[sender], game['tournament'], 'message', to_tribe_id=game[f'{recipient}_tribe'], text=text)
    return state['messages'][-1]


def message_for(game, reader, message_id):
    return next(m for m in snapshot(game[reader], game['tournament'])['messages'] if m['id'] == message_id)


def activity(game, owner):
    """What the tribe's record holds besides the entry for its founding."""
    return list(
        Activity.objects.filter(tournament=game['tournament'], tribe_id=game[f'{owner}_tribe'])
        .order_by('id')
        .values_list('text', flat=True)
    )[1:]


@pytest.fixture
def outsider(tribes_game):
    """The captain of a third tribe, which takes no part in the letters between the other two."""
    user = baker.make('users.User', username='carol')
    add_participant(tribes_game['tournament'].pk, user.pk, actor=tribes_game['admin'])
    third = create_country(tribes_game['tournament'].pk, country_code='DE', actor=tribes_game['admin'])
    assign_participant(third.pk, user.pk, third.state['tribes'][-1]['id'], actor=tribes_game['admin'])
    return client_for(user)


def test_a_new_message_starts_unedited_and_without_reactions(tribes_game):
    message = send(tribes_game, 'alice', 'bob', 'Shall we be allies?')

    assert (message['edited_at'], message['deleted_at'], message['reactions']) == (None, None, [])
    assert snapshot(tribes_game['alice'], tribes_game['tournament'])['catalog']['reactions'] == REACTIONS


def test_the_author_can_reword_a_letter_and_both_tribes_see_that_it_was_edited(tribes_game):
    game = tribes_game
    message = send(game, 'alice', 'bob', 'We will never attack you.')

    state = action(game['alice'], game['tournament'], 'edit_message', message_id=message['id'], text=' We may. ')

    edited = state['messages'][-1]
    assert edited['text'] == 'We may.'
    assert edited['edited_at'] is not None
    assert edited['created_at'] == message['created_at']
    received = message_for(game, 'bob', message['id'])
    assert (received['text'], received['edited_at']) == ('We may.', edited['edited_at'])
    assert activity(game, 'alice')[-1] == 'Edited a message to India.'
    assert activity(game, 'bob') == []


def test_an_edit_that_changes_nothing_is_not_stamped(tribes_game):
    game = tribes_game
    message = send(game, 'alice', 'alice', 'Gather timber first.')

    state = action(game['alice'], game['tournament'], 'edit_message', message_id=message['id'], text=message['text'])

    assert state['messages'][-1]['edited_at'] is None
    assert activity(game, 'alice')[-1] == 'Sent a message to United States.'


@pytest.mark.parametrize('text', ['', '   ', 'x' * 2001, None, 5])
def test_an_edit_needs_real_text(tribes_game, text):
    game = tribes_game
    message = send(game, 'alice', 'bob', 'Our word stands.')

    action(game['alice'], game['tournament'], 'edit_message', message_id=message['id'], text=text, expected=400)

    assert message_for(game, 'bob', message['id'])['text'] == 'Our word stands.'


def test_a_deleted_message_leaves_an_empty_entry_and_its_words_are_gone_for_good(tribes_game):
    game = tribes_game
    message = send(game, 'alice', 'bob', 'We promise you 500 TNB.')
    action(game['bob'], game['tournament'], 'react_message', message_id=message['id'], emoji='🤝')

    state = action(game['alice'], game['tournament'], 'delete_message', message_id=message['id'])

    deleted = state['messages'][-1]
    assert (deleted['id'], deleted['text'], deleted['reactions']) == (message['id'], '', [])
    assert deleted['deleted_at'] is not None
    assert (deleted['user_id'], deleted['created_at']) == (message['user_id'], message['created_at'])
    received = message_for(game, 'bob', message['id'])
    assert (received['text'], received['deleted_at']) == ('', deleted['deleted_at'])
    page = game['bob'].get('/api/tribes/messages', {'tournament_id': game['tournament'].pk}).data['results']
    assert (page[0]['text'], page[0]['deleted_at']) == ('', deleted['deleted_at'])
    assert '500 TNB' not in str(Tournament.objects.get(pk=game['tournament'].pk).state['messages'])
    assert activity(game, 'alice')[-1] == 'Deleted a message to India.'
    # Nothing more can be done with it
    for name, fields in (
        ('edit_message', {'text': 'Again'}),
        ('delete_message', {}),
        ('react_message', {'emoji': '👍'}),
    ):
        error = action(game['alice'], game['tournament'], name, message_id=message['id'], expected=400, **fields)
        assert error[0]['message'] == 'This message was deleted.'


def test_only_the_author_can_edit_or_delete_a_message(tribes_game):
    game = tribes_game
    message = send(game, 'alice', 'bob', 'Signed: the United States.')

    for name, fields in (('edit_message', {'text': 'Forged'}), ('delete_message', {})):
        response = game['bob'].post(
            '/api/tribes/actions',
            {
                'tournament_id': game['tournament'].pk,
                'request_id': str(baker.random_gen.gen_uuid()),
                'action': name,
                'message_id': message['id'],
                **fields,
            },
            format='json',
        )
        assert response.status_code == 403
        assert response.data == {'detail': 'Only the author can change a message.', 'code': 'tribes_action_forbidden'}

    unchanged = message_for(game, 'bob', message['id'])
    assert (unchanged['text'], unchanged['edited_at'], unchanged['deleted_at']) == (message['text'], None, None)


def test_reactions_are_counted_per_player_and_the_same_emoji_again_takes_one_back(tribes_game):
    game = tribes_game
    alice_id, bob_id = game['alice_wallet'].owner_id, game['bob_wallet'].owner_id
    message = send(game, 'alice', 'bob', 'Peace?')

    action(game['bob'], game['tournament'], 'react_message', message_id=message['id'], emoji='🤝')
    action(game['alice'], game['tournament'], 'react_message', message_id=message['id'], emoji='🔥')
    state = action(game['alice'], game['tournament'], 'react_message', message_id=message['id'], emoji='🤝')
    assert state['messages'][-1]['reactions'] == [
        {'emoji': '🤝', 'user_ids': [bob_id, alice_id]},
        {'emoji': '🔥', 'user_ids': [alice_id]},
    ]

    action(game['bob'], game['tournament'], 'react_message', message_id=message['id'], emoji='🤝')
    state = action(game['alice'], game['tournament'], 'react_message', message_id=message['id'], emoji='🔥')
    assert state['messages'][-1]['reactions'] == [{'emoji': '🤝', 'user_ids': [alice_id]}]
    # Reactions are not part of the tribe's activity record
    assert activity(game, 'alice') == ['Sent a message to India.']
    assert activity(game, 'bob') == []


@pytest.mark.parametrize('emoji', ['💩', '👍👍', 'thumbs up', '', None, 7])
def test_a_reaction_must_be_one_of_the_offered_emoji(tribes_game, emoji):
    game = tribes_game
    message = send(game, 'alice', 'bob', 'Peace?')

    error = action(
        game['bob'], game['tournament'], 'react_message', message_id=message['id'], emoji=emoji, expected=400
    )

    assert error[0]['message'] == 'Choose a valid emoji.'
    assert message_for(game, 'alice', message['id'])['reactions'] == []


def test_messages_of_other_conversations_cannot_be_touched_or_detected(tribes_game, outsider):
    game = tribes_game
    private = send(game, 'alice', 'alice', 'Our secret plan.')
    letter = send(game, 'alice', 'bob', 'A letter between two tribes.')

    for reader, message in ((game['bob'], private), (outsider, private), (outsider, letter)):
        for name, fields in (
            ('react_message', {'emoji': '👀'}),
            ('edit_message', {'text': 'Changed'}),
            ('delete_message', {}),
        ):
            error = action(reader, game['tournament'], name, message_id=message['id'], expected=404, **fields)
            assert 'Message not found.' in str(error)
    missing = action(game['alice'], game['tournament'], 'react_message', message_id=999999, emoji='👀', expected=404)
    assert 'Message not found.' in str(missing)
    action(game['alice'], game['tournament'], 'react_message', message_id='1', emoji='👀', expected=400)

    for message in (private, letter):
        untouched = message_for(game, 'alice', message['id'])
        assert (untouched['text'], untouched['reactions'], untouched['deleted_at']) == (message['text'], [], None)


def test_teammates_and_the_other_tribe_can_react_but_a_spectator_cannot(tribes_game):
    game = tribes_game
    message = send(game, 'alice', 'bob', 'Peace?')
    spectator = baker.make('users.User')
    add_participant(game['tournament'].pk, spectator.pk, actor=game['admin'])

    action(
        client_for(spectator), game['tournament'], 'react_message', message_id=message['id'], emoji='👍', expected=403
    )
    stranger = client_for(baker.make('users.User')).post(
        '/api/tribes/actions',
        {
            'tournament_id': game['tournament'].pk,
            'request_id': str(baker.random_gen.gen_uuid()),
            'action': 'react_message',
            'message_id': message['id'],
            'emoji': '👍',
        },
        format='json',
    )

    assert stranger.status_code == 403
    assert message_for(game, 'alice', message['id'])['reactions'] == []


def test_the_record_is_frozen_when_the_tournament_ends(active_game):
    game = active_game
    message = send(game, 'alice', 'bob', 'We will stand with you to the end.')
    tournament = game['tournament']
    tournament.refresh_from_db()
    tournament.starts_at = timezone.now() - timedelta(days=8)
    tournament.ends_at = timezone.now() - timedelta(seconds=1)
    tournament.save(update_fields=['starts_at', 'ends_at'])

    for name, fields in (
        ('edit_message', {'text': 'We never said that.'}),
        ('delete_message', {}),
        ('react_message', {'emoji': '👍'}),
    ):
        error = action(game['alice'], tournament, name, message_id=message['id'], expected=400, **fields)
        assert error[0]['message'] == 'This tournament has ended.'

    kept = message_for(game, 'bob', message['id'])
    assert (kept['text'], kept['edited_at'], kept['deleted_at']) == (message['text'], None, None)


def test_messages_sent_before_these_features_read_as_unedited(tribes_game):
    game = tribes_game
    tournament = game['tournament']
    tournament.refresh_from_db()
    tournament.state['messages'].append(
        {
            'id': tournament.state['next_id'],
            'from_tribe_id': game['alice_tribe'],
            'to_tribe_id': game['bob_tribe'],
            'user_id': game['alice_wallet'].owner_id,
            'username': 'bucky',
            'text': 'An older letter',
            'created_at': timezone.now().isoformat(),
        }
    )
    tournament.state['next_id'] += 1
    tournament.save(update_fields=['state'])

    old = snapshot(game['bob'], tournament)['messages'][-1]
    assert (old['edited_at'], old['deleted_at'], old['reactions']) == (None, None, [])
    page = game['bob'].get('/api/tribes/messages', {'tournament_id': tournament.pk}).data['results']
    assert (page[0]['edited_at'], page[0]['deleted_at'], page[0]['reactions']) == (None, None, [])

    state = action(game['bob'], tournament, 'react_message', message_id=old['id'], emoji='👍')
    assert state['messages'][-1]['reactions'] == [{'emoji': '👍', 'user_ids': [game['bob_wallet'].owner_id]}]
