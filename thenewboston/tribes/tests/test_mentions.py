"""Tagging people in tribe chat and in letters between tribes."""

import pytest
from model_bakery import baker

from thenewboston.notifications.models import Notification
from thenewboston.tribes.mentions import find_mentions
from thenewboston.tribes.services import add_participant, assign_participant, create_country, remove_country

from .test_integrity import action, client_for, snapshot
from .test_messages import message_for, send

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def streamed(monkeypatch):
    """The mention notifications pushed to open browser tabs. What else the game tells its players has its own tests."""
    sent = []

    def stream(notification):
        if notification.payload['notification_type'] == 'TRIBES_MENTION':
            sent.append(notification.pk)

    monkeypatch.setattr(Notification, 'stream', stream)
    return sent


@pytest.fixture
def game(tribes_game, streamed):
    """Alice has a teammate, Ada. Bob leads the other tribe, and Carol leads a third that is never written to."""
    tournament, admin = tribes_game['tournament'], tribes_game['admin']
    ada = baker.make('users.User', username='ada_99')
    carol = baker.make('users.User', username='carol')
    for user in (ada, carol):
        add_participant(tournament.pk, user.pk, actor=admin)
    assign_participant(tournament.pk, ada.pk, tribes_game['alice_tribe'], actor=admin)
    third = create_country(tournament.pk, country_code='DE', actor=admin)
    assign_participant(third.pk, carol.pk, third.state['tribes'][-1]['id'], actor=admin)
    return {
        **tribes_game,
        'ada': client_for(ada),
        'ada_tribe': tribes_game['alice_tribe'],
        'ada_user': ada,
        'alice_user': tribes_game['alice_wallet'].owner,
        'bob_user': tribes_game['bob_wallet'].owner,
        'carol_user': carol,
    }


def mentions():
    return Notification.objects.filter(payload__notification_type='TRIBES_MENTION')


def notifications(user):
    return list(mentions().filter(owner=user).order_by('pk'))


def test_a_tagged_teammate_is_named_on_the_message_and_notified(game, streamed):
    message = send(game, 'alice', 'alice', 'Can you build the furnace, @ada_99?')

    assert message['mentions'] == [{'id': game['ada_user'].pk, 'username': 'ada_99'}]
    assert message_for(game, 'ada', message['id'])['mentions'] == message['mentions']
    [notification] = notifications(game['ada_user'])
    assert notification.payload == {
        'notification_type': 'TRIBES_MENTION',
        'mentioner': {'id': game['alice_user'].pk, 'username': 'bucky', 'avatar': None},
        'tournament_id': game['tournament'].pk,
        'tournament_title': 'Test tournament',
        'message_id': message['id'],
        'message_preview': 'Can you build the furnace, @ada_99?',
        'from_tribe': {'id': game['alice_tribe'], 'name': 'United States'},
        'to_tribe': {'id': game['alice_tribe'], 'name': 'United States'},
    }
    assert not notification.is_read
    assert streamed == [notification.pk]
    assert mentions().count() == 1


def test_a_message_without_a_tag_notifies_nobody(game, streamed):
    message = send(game, 'alice', 'alice', 'Write to ada_99@example.com or ada_99@ada_99, never to @nobody.')

    assert message['mentions'] == []
    assert mentions().count() == 0
    assert streamed == []


def test_tags_ignore_case_and_each_person_is_told_once(game):
    message = send(game, 'alice', 'alice', '@ADA_99 and again @ada_99. Also me, @Bucky!')

    assert message['mentions'] == [
        {'id': game['ada_user'].pk, 'username': 'ada_99'},
        {'id': game['alice_user'].pk, 'username': 'bucky'},
    ]
    assert len(notifications(game['ada_user'])) == 1
    # Nobody is told that they tagged themselves
    assert notifications(game['alice_user']) == []


def test_tribe_chat_can_only_tag_teammates(game):
    message = send(game, 'alice', 'alice', 'Keep this from @dmitry and @carol.')

    assert message['mentions'] == []
    assert mentions().count() == 0


def test_a_letter_can_tag_members_of_both_tribes_but_nobody_else(game):
    message = send(game, 'alice', 'bob', '@dmitry, meet @ada_99. Not you, @carol.')

    assert [mention['username'] for mention in message['mentions']] == ['dmitry', 'ada_99']
    assert message_for(game, 'bob', message['id'])['mentions'] == message['mentions']
    [to_bob] = notifications(game['bob_user'])
    assert to_bob.payload['from_tribe'] == {'id': game['alice_tribe'], 'name': 'United States'}
    assert to_bob.payload['to_tribe'] == {'id': game['bob_tribe'], 'name': 'India'}
    assert len(notifications(game['ada_user'])) == 1
    assert notifications(game['carol_user']) == []


def test_a_long_message_is_cut_short_in_the_notification(game):
    send(game, 'alice', 'alice', '@ada_99 ' + 'x' * 400)

    [notification] = notifications(game['ada_user'])
    assert notification.payload['message_preview'] == '@ada_99 ' + 'x' * 272 + '...'


def test_an_edit_tells_the_newly_tagged_and_rewrites_what_the_others_were_told(game, streamed):
    message = send(game, 'alice', 'bob', '@ada_99 will bring the timber.')
    [first] = notifications(game['ada_user'])
    Notification.objects.filter(pk=first.pk).update(is_read=True)

    state = action(
        game['alice'],
        game['tournament'],
        'edit_message',
        message_id=message['id'],
        text='@ada_99 and @dmitry will bring the stone.',
    )

    assert [mention['username'] for mention in state['messages'][-1]['mentions']] == ['ada_99', 'dmitry']
    [kept] = notifications(game['ada_user'])
    assert (kept.pk, kept.is_read) == (first.pk, True)
    assert kept.payload['message_preview'] == '@ada_99 and @dmitry will bring the stone.'
    [added] = notifications(game['bob_user'])
    assert added.payload['message_preview'] == '@ada_99 and @dmitry will bring the stone.'
    # Only the person tagged by the edit hears about it
    assert streamed == [first.pk, added.pk]


def test_editing_a_tag_out_takes_its_notification_back(game):
    message = send(game, 'alice', 'alice', '@ada_99 is slacking.')

    state = action(
        game['alice'], game['tournament'], 'edit_message', message_id=message['id'], text='Someone is slacking.'
    )

    assert state['messages'][-1]['mentions'] == []
    assert mentions().count() == 0


def test_deleting_a_message_removes_its_notifications_and_their_copy_of_its_words(game):
    kept = send(game, 'ada', 'ada', 'Thanks @bucky.')
    message = send(game, 'alice', 'bob', '@dmitry we promise @ada_99 will pay you 500 TNB.')
    assert mentions().count() == 3

    state = action(game['alice'], game['tournament'], 'delete_message', message_id=message['id'])

    assert state['messages'][-1]['mentions'] == []
    assert notifications(game['bob_user']) == []
    assert notifications(game['ada_user']) == []
    # A notification about another message is left alone
    [other] = notifications(game['alice_user'])
    assert other.payload['message_id'] == kept['id']
    assert '500 TNB' not in str(list(Notification.objects.values_list('payload', flat=True)))


def test_a_reaction_leaves_tags_and_notifications_alone(game, streamed):
    message = send(game, 'alice', 'alice', 'Well done @ada_99!')

    state = action(game['ada'], game['tournament'], 'react_message', message_id=message['id'], emoji='🎉')

    assert state['messages'][-1]['mentions'] == message['mentions']
    assert len(notifications(game['ada_user'])) == 1
    assert len(streamed) == 1


def test_a_rejected_message_notifies_nobody(game, streamed):
    send(game, 'alice', 'alice', 'First, @ada_99.')

    # Sent within the same moment as the one before, which the game refuses
    action(game['alice'], game['tournament'], 'message', to_tribe_id=game['alice_tribe'], text='@ada_99!', expected=400)

    assert len(notifications(game['ada_user'])) == 1
    assert len(streamed) == 1


def test_a_failed_push_does_not_lose_the_message(game, monkeypatch):
    def fail(self):
        raise ConnectionError('The channel layer is down')

    monkeypatch.setattr(Notification, 'stream', fail)

    message = send(game, 'alice', 'alice', 'Are you there, @ada_99?')

    assert message_for(game, 'ada', message['id'])['text'] == 'Are you there, @ada_99?'
    assert len(notifications(game['ada_user'])) == 1


def test_messages_sent_before_tags_existed_read_as_tagging_nobody(game):
    tournament = game['tournament']
    tournament.refresh_from_db()
    tournament.state['messages'].append(
        {
            'id': tournament.state['next_id'],
            'from_tribe_id': game['alice_tribe'],
            'to_tribe_id': game['alice_tribe'],
            'user_id': game['alice_user'].pk,
            'username': 'bucky',
            'text': 'An older note for @ada_99',
            'created_at': '2026-11-01T00:00:00+00:00',
        }
    )
    tournament.state['next_id'] += 1
    tournament.save(update_fields=['state'])

    old = snapshot(game['ada'], tournament)['messages'][-1]
    assert old['mentions'] == []
    page = game['ada'].get('/api/tribes/messages', {'tournament_id': tournament.pk}).data['results']
    assert page[0]['mentions'] == []

    # Rewording it tags the people it names, as for any other message
    state = action(game['alice'], tournament, 'edit_message', message_id=old['id'], text='A note for @ada_99')
    assert [mention['username'] for mention in state['messages'][-1]['mentions']] == ['ada_99']
    assert len(notifications(game['ada_user'])) == 1


def test_a_letter_to_a_tribe_that_was_removed_can_still_be_taken_back(game):
    message = send(game, 'alice', 'bob', '@dmitry and @ada_99, a deal?')
    remove_country(game['tournament'].pk, game['bob_tribe'], actor=game['admin'])

    state = action(
        game['alice'], game['tournament'], 'edit_message', message_id=message['id'], text='@dmitry @ada_99 no deal.'
    )

    # The tribe written to is gone, so only the sender's own teammate can still be tagged
    assert [mention['username'] for mention in state['messages'][-1]['mentions']] == ['ada_99']
    assert notifications(game['bob_user']) == []
    [notification] = notifications(game['ada_user'])
    assert notification.payload['to_tribe'] == {'id': None, 'name': 'a tribe that has left'}

    action(game['alice'], game['tournament'], 'delete_message', message_id=message['id'])
    assert mentions().count() == 0


@pytest.mark.parametrize(
    'text, usernames',
    (
        ('@ada_99', ['ada_99']),
        ('(@ada_99)', ['ada_99']),
        ("@ada_99's turn", ['ada_99']),
        ('@ada_99, @bucky.', ['ada_99', 'bucky']),
        ('line one\n@bucky', ['bucky']),
        ('@ada', []),
        ('@ada_990', []),
        ('mail@bucky', []),
        ('@@bucky', ['bucky']),
        ('', []),
    ),
)
def test_finding_tags_in_a_text(text, usernames):
    tribe = {'members': [{'id': 1, 'username': 'bucky'}, {'id': 2, 'username': 'ada_99'}]}

    assert [mention['username'] for mention in find_mentions(text, [tribe])] == usernames
