"""Table operations run with a lock on the table row. Chips exist only for this game."""

import logging
from datetime import timedelta

from django.db.models import Prefetch
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from thenewboston.general.enums import NotificationType
from thenewboston.general.guest_games import lock_match_owner, match_owner
from thenewboston.general.utils.database import apply_on_commit
from thenewboston.notifications.models import Notification
from thenewboston.users.models import User

from . import engine
from .models import PokerMember, PokerTable

logger = logging.getLogger(__name__)
Mode, Status = PokerTable.Mode, PokerTable.Status
STARTING_STACK = 1000
SEATS = 6
TURN = timedelta(seconds=60)
BOT_NAMES = ('Computer', 'River', 'Scout', 'Ace', 'Blaze')


def _notify(host, recipient, table):
    notice = Notification.objects.create(
        owner=recipient,
        payload={
            'notification_type': NotificationType.TEXAS_HOLDEM_INVITE.value,
            'challenger': {
                'id': host.id,
                'username': host.username,
                'avatar': host.avatar.url if host.avatar else None,
            },
            'table_id': str(table.pk),
        },
    )

    def stream():
        try:
            notice.stream()
        except Exception:
            logger.exception('Could not stream poker invitation %s', notice.pk)

    apply_on_commit(stream)


def _avatar(user):
    if not user.avatar:
        return None
    # The small version is made in the background, so it can trail a new upload.
    small = user.avatar_thumbnail and user.avatar_thumbnail_source == user.avatar.name
    return (user.avatar_thumbnail if small else user.avatar).url


def _player(user):
    if not user:
        return {'id': None, 'username': 'Guest', 'avatar': None}
    return {'id': user.pk, 'username': user.username, 'avatar': _avatar(user)}


def with_members(tables):
    members = PokerMember.objects.select_related('user').only(
        'table',
        'position',
        'left',
        'user__id',
        'user__username',
        'user__avatar',
        'user__avatar_thumbnail',
        'user__avatar_thumbnail_source',
    )
    return tables.prefetch_related(Prefetch('members', queryset=members, to_attr='roster'))


def create_table(user, session, *, mode, request_id, opponents):
    if session and mode != Mode.COMPUTER:
        raise PermissionDenied('Sign in to play with other members.')
    owner = match_owner(user, session, 'creator')
    lock_match_owner(user, session)
    existing = PokerTable.objects.filter(**owner, request_id=request_id).first()
    if existing:
        return get_room(existing.pk, user, session)
    table = PokerTable(creator=user, guest_session=session, mode=mode, request_id=request_id)
    if mode == Mode.COMPUTER:
        table.hand = engine.deal([STARTING_STACK] * (opponents + 1))
        table.hand_number = 1
        _advance(table, set())
    table.save()
    if user:
        PokerMember.objects.create(table=table, user=user, position=0)
    return Room(table, user)


def _advance(table, departed):
    """Play through bot and vacated seats, stopping only for a real decision or showdown."""
    hand = table.hand
    while (turn := hand['turn']) is not None:
        if table.mode == Mode.COMPUTER and turn != 0:
            engine.act(hand, turn, *engine.bot_action(hand))
        elif turn in departed:
            engine.act(hand, turn, 'fold')
        else:
            break
    table.status = Status.COMPLETE if hand['turn'] is None else Status.PLAYING
    table.deadline = timezone.now() + TURN if table.status == Status.PLAYING and table.mode != Mode.COMPUTER else None


def get_room(pk, user, session):
    tables = PokerTable.live().select_for_update()
    if session:
        tables = tables.filter(guest_session=session)
    else:
        tables = tables.filter(guest_session=None)
    try:
        table = tables.get(pk=pk)
    except PokerTable.DoesNotExist as exc:
        raise NotFound() from exc
    room = Room(table, user)
    if room.viewer is None and not room.invited and table.mode != Mode.PUBLIC:
        raise NotFound()
    room.advance_deadline()
    return room


class Room:
    def __init__(self, table, user):
        self.table = table
        self.user = user
        members = table.roster if hasattr(table, 'roster') else list(table.members.select_related('user'))
        self.seats = [m for m in members if m.position is not None]
        self.pending = [m for m in members if m.position is None]
        self.departed = {m.position for m in self.seats if m.left}
        self.active = [m for m in self.seats if not m.left]
        self.host = min(self.active, key=lambda member: member.pk).user if self.active else None
        self.invited = next((m for m in self.pending if m.user_id == getattr(user, 'pk', None)), None)
        self.viewer = next((m.position for m in self.active if m.user_id == getattr(user, 'pk', None)), None)
        self.computer = table.mode == Mode.COMPUTER
        if table.guest_session_id:
            self.viewer = 0
        self.count = len(table.hand['seats']) if self.computer else len(self.active)

    @property
    def available(self):
        return SEATS - self.count - len(self.pending)

    @property
    def can_deal(self):
        return (
            self.viewer is not None
            and self.count >= 2
            and (
                self.table.status == Status.COMPLETE or (self.table.status == Status.WAITING and self.host == self.user)
            )
        )

    @property
    def restart(self):
        if self.table.hand.get('street') != 'complete':
            return False
        stacks = [s['stack'] for i, s in enumerate(self.table.hand['seats']) if i not in self.departed]
        return sum(stack > 0 for stack in stacks) < 2 or (self.computer and not stacks[0])

    @property
    def stack(self):
        seats = self.table.hand.get('seats', [])
        return seats[self.viewer]['stack'] if self.viewer is not None and self.viewer < len(seats) else None

    def summary(self):
        return {
            'id': str(self.table.pk),
            'mode': self.table.mode,
            'host': _player(self.host),
            'status': self.table.status,
            'count': self.count,
            'invited': bool(self.invited),
            'your_turn': self.viewer is not None and self.viewer == self.table.hand.get('turn'),
            'hand_number': self.table.hand_number,
            'stack': self.stack,
        }

    def detail(self):
        table = self.table
        seated = self.viewer is not None
        players = [{**_player(m.user), 'left': m.left} for m in self.seats]
        if self.computer:
            players = [{**_player(self.user), 'left': False}]
            players.extend(
                {'id': None, 'username': name, 'avatar': None, 'left': False} for name in BOT_NAMES[: self.count - 1]
            )
        host = seated and self.host == self.user
        return {
            **self.summary(),
            'players': players if seated else [],
            'invitations': [_player(m.user) for m in self.pending] if host else [],
            'is_host': host,
            'hand': engine.public_state(table.hand, self.viewer) if seated and table.status != Status.WAITING else None,
            'version': table.version,
            'viewer': self.viewer,
            'deadline': table.deadline,
            'turn_seconds': int(TURN.total_seconds()),
            'can_deal': self.can_deal,
            'restart': self.restart,
            'available': self.available,
        }

    def advance_deadline(self):
        if self.table.deadline and self.table.deadline <= timezone.now():
            hand = self.table.hand
            legal = engine.public_state(hand, hand['turn'])['legal']
            self.move(hand['turn'], 'check' if legal['check'] else 'fold')
            self.save()

    def save(self):
        self.table.version += 1
        self.table.save()

    def invite(self, user_id, revoke):
        if self.computer or self.host != self.user:
            raise PermissionDenied('Only the host can invite members.')
        if revoke:
            invitation = next((m for m in self.pending if m.user_id == user_id), None)
            if not invitation:
                raise ValidationError('Invitation not found.')
            invitation.delete()
            return
        if not self.available or self.table.status == Status.PLAYING:
            raise ValidationError('Invitations need an open seat between hands.')
        if any(m.user_id == user_id for m in self.pending + self.seats):
            raise ValidationError('This member already has a seat or an invitation.')
        recipient = User.objects.filter(pk=user_id, is_active=True).first()
        if not recipient:
            raise ValidationError('Member not found.')
        PokerMember.objects.create(table=self.table, user=recipient)
        _notify(self.user, recipient, self.table)

    def join(self):
        if self.viewer is not None or self.computer or not (self.invited or self.table.mode == Mode.PUBLIC):
            raise PermissionDenied('You cannot join this table.')
        if self.table.status == Status.PLAYING or (not self.invited and not self.available):
            raise ValidationError('Wait for an open seat between hands.')
        if any(m.user == self.user for m in self.seats):
            raise ValidationError('You already left this game.')
        member = self.invited or PokerMember(table=self.table, user=self.user)
        position = min(self.departed, default=len(self.seats))
        if position in self.departed:
            self.seats[position].delete()
        member.position = position
        member.save()
        # Never give a new occupant access to the previous occupant's cards.
        if self.table.hand:
            seats = self.table.hand['seats']
            if position == len(seats):
                seats.append({'stack': STARTING_STACK})
            else:
                seats[position] = {'stack': STARTING_STACK}
            self.table.status = Status.WAITING

    def leave(self):
        if self.computer or self.count == 1:
            self.table.status = Status.CLOSED
            self.table.deadline = None
            return
        member = self.seats[self.viewer]
        member.left = True
        member.save(update_fields=['left'])
        self.departed.add(self.viewer)
        if self.table.hand.get('turn') == self.viewer:
            _advance(self.table, self.departed)

    def deal(self):
        if not self.can_deal:
            raise ValidationError('The table is not ready for a deal.')
        table = self.table
        if not table.hand or self.restart:
            stacks = [STARTING_STACK if i not in self.departed else 0 for i in range(self.count + len(self.departed))]
            dealer = table.hand.get('dealer', -1) + 1
            table.hand = engine.deal(stacks, dealer)
        else:
            for i in self.departed:
                table.hand['seats'][i]['stack'] = 0
            table.hand = engine.next_hand(table.hand)
        table.hand_number += 1
        _advance(table, self.departed)

    def move(self, position, action, amount=None):
        if self.table.status != Status.PLAYING:
            raise ValidationError('No hand is in progress.')
        try:
            engine.act(self.table.hand, position, action, amount)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        _advance(self.table, self.departed)

    def perform(self, action, user_id=None, amount=None):
        if action == 'join':
            self.join()
        elif action == 'decline' and self.invited:
            self.invited.delete()
        elif self.viewer is None:
            raise PermissionDenied('Take a seat first.')
        elif action == 'leave':
            self.leave()
        elif action in ('invite', 'revoke'):
            self.invite(user_id, action == 'revoke')
        elif action == 'deal':
            self.deal()
        else:
            self.move(self.viewer, action, amount)
        self.save()
