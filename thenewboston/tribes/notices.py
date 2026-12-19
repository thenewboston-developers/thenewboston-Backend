"""What a player is told about a tournament while they are away from it.

A country tournament lasts days and is played in short visits, so the game says when something needs a player or
has changed for them: a request to join and its answer, a removal, a work queue that ran empty, a gather that
stopped because the pack was full, an election opening and its result, a vote to replace the leader and how it
ended, food running low or out, incoming attacks and their results, the last day, and the standings.

No part of the game announces its own events. A `Watch` notes how a tournament stands before it changes, and its
`report` compares that with how the tournament stands afterwards. Every way the same thing can happen is covered
once: an election closes the same way whether a player's request or the periodic sweep got to it first.

Both run with the tournament locked and inside the transaction of the change, so a change that is rolled back takes
its notifications with it. A notification that asks for something is settled when the player does it, and one that
can no longer be acted on is removed, so the list never asks for what is already done.
"""

import logging
from datetime import timedelta

from django.db import transaction
from django.utils.dateparse import parse_datetime

from thenewboston.general.enums import NotificationType
from thenewboston.general.utils.database import apply_on_commit
from thenewboston.notifications.consumers import NotificationConsumer
from thenewboston.notifications.models import Notification
from thenewboston.users.models import User

from . import career, unread
from .awards import winners
from .contracts import COMPLETED, OPEN
from .membership import asset_members, fee_account
from .models import CareerEntry
from .overthrow import PASSED, SUPERSEDED
from .rules import FOOD_PER_MEMBER_DAY, MEALS

logger = logging.getLogger(__name__)

# The tournament ending is announced this far ahead. A shorter tournament has no such warning.
END_WARNING = timedelta(hours=24)
# A country whose food comes and goes is not announced as short of food, or as hungry, more often than this
FOOD_NOTICE_GAP = timedelta(hours=6)
# How a request ends when the one who was asked answers it. Any other ending is the sender taking it back.
ANSWERS = {'application': ('accepted', 'rejected'), 'invitation': ('accepted', 'declined')}
RECEIVED = {
    'application': NotificationType.TRIBES_APPLICATION_RECEIVED,
    'invitation': NotificationType.TRIBES_INVITATION_RECEIVED,
}
# What asks a player to do something in a tournament. None of it can be done once the tournament is over.
CALLS_TO_ACT = (
    NotificationType.TRIBES_BATTLE_SOON,
    NotificationType.TRIBES_TOURNAMENT_ENDING,
    NotificationType.TRIBES_ATTACK_INCOMING,
    NotificationType.TRIBES_COUNTRY_HUNGRY,
    NotificationType.TRIBES_ELECTION_OPENED,
    NotificationType.TRIBES_FOOD_LOW,
    NotificationType.TRIBES_GATHER_STOPPED,
    NotificationType.TRIBES_OVERTHROW_OPENED,
    NotificationType.TRIBES_QUEUE_EMPTY,
)


def _active(job):
    return job['status'] in ('queued', 'working')


def _marks(state, name):
    """What was announced already, kept with the tournament so nothing is announced twice. For writing to."""
    return state.setdefault('notified', {}).setdefault(name, {})


def _noted(state, name):
    """What was announced already, for reading. A tournament nothing was announced in has no such record."""
    return state.get('notified', {}).get(name, {})


def _meals(tribe):
    return sum(tribe['inventory'].get(item, 0) for item in MEALS)


def _person(user, request=None):
    from .services import _media_url

    return {'id': user.pk, 'username': user.username, 'avatar': _media_url(user.avatar.name, request)}


def _stream(notification):
    def stream():
        try:
            notification.stream()
        except Exception:
            logger.exception('Could not stream Tribes notification %s', notification.pk)

    apply_on_commit(stream)


def _stream_removal(owner_id, notification_id):
    def stream():
        try:
            NotificationConsumer.stream_removal(owner_id=owner_id, notification_id=notification_id)
        except Exception:
            logger.exception('Could not stream the removal of Tribes notification %s', notification_id)

    apply_on_commit(stream)


class Watch:
    """How a tournament stood before a change, to tell its players what the change means for them."""

    def __init__(self, tournament):
        self.tournament = tournament
        self.before = None
        try:
            self.before = self._note()
        except Exception:
            logger.exception('Could not note Tribes tournament %s for its notifications', tournament.pk)

    def _note(self):
        state = self.tournament.state
        working = {}
        for job in state.get('jobs', []):
            if _active(job):
                working.setdefault(job['user_id'], []).append(job['id'])
        return {
            'attacks': {row['id']: row['status'] for row in state.get('attacks', [])},
            'applications': {row['id']: row['status'] for row in state.get('applications', [])},
            'contracts': {row['id']: row['status'] for row in state.get('contracts', [])},
            'countries': {
                tribe['id']: {
                    'closed': {election['id'] for election in tribe.get('elections', []) if election['closed']},
                    'hungry': tribe.get('hungry', False),
                    'leader_id': tribe.get('leader_id'),
                    'overthrows': {row['id']: row['status'] for row in tribe.get('overthrows', [])},
                }
                for tribe in state.get('tribes', [])
            },
            'homes': {member['id']: tribe for tribe in state.get('tribes', []) for member in tribe['members']},
            'status': self.tournament.status,
            'stopped': {job['id'] for job in state.get('jobs', []) if job.get('stopped')},
            'working': working,
        }

    def report(self, now, *, actor=None, action=None, request=None):
        """Tell players what changed since the watch began. `actor` is the player whose action changed it.

        A failure here is logged and nothing more: telling players about the game never stops the game.
        """
        if self.before is None:
            return
        try:
            with transaction.atomic():
                self._report(now, actor, action, request)
        except Exception:
            logger.exception('Could not send the notifications of Tribes tournament %s', self.tournament.pk)

    def _report(self, now, actor, action, request):
        self.now, self.actor, self.action, self.request = now, actor, action, request
        self.state = self.tournament.state
        self.tribes = {tribe['id']: tribe for tribe in self.state.get('tribes', [])}
        self.homes = {member['id']: tribe for tribe in self.tribes.values() for member in tribe['members']}
        self._requests()
        self._members()
        self._elections()
        self._overthrows()
        self._attacks()
        self._contracts()
        if self.tournament.status == 'active' and now < self.tournament.ends_at:
            self._food()
            self._queues()
            self._ending_soon()
        if self.tournament.status == 'finished' and self.before['status'] != 'finished':
            self._finished()

    # What every notification of a tournament says, and how they are found again

    def _payload(self, kind, tribe, **details):
        return {
            'notification_type': kind.value,
            'tournament_id': self.tournament.pk,
            'tournament_title': self.tournament.title,
            'tribe': {'id': tribe['id'], 'name': tribe['name'], 'country_code': tribe['country_code']},
            **details,
        }

    def _sent(self, *kinds, **details):
        return Notification.objects.filter(
            payload__notification_type__in=[kind.value for kind in kinds],
            payload__tournament_id=self.tournament.pk,
            **{f'payload__{key}': value for key, value in details.items()},
        )

    def _send(self, user_ids, payload):
        for user_id in user_ids:
            _stream(Notification.objects.create(owner_id=user_id, payload=payload))

    def _remove(self, notifications):
        """Take back what can no longer be acted on, from the pages its players have open too."""
        removed = list(notifications.values_list('pk', 'owner_id'))
        if not removed:
            return
        Notification.objects.filter(pk__in=[pk for pk, _ in removed]).delete()
        for pk, owner_id in removed:
            _stream_removal(owner_id, pk)

    def _settle(self, notifications, **details):
        """Mark as read what a player has dealt with, on their open pages too. `details` are added to what it says."""
        for notification in notifications:
            payload = {**notification.payload, **details}
            if notification.is_read and payload == notification.payload:
                continue
            notification.payload = payload
            notification.is_read = True
            notification.save(update_fields=['payload', 'is_read', 'modified_date'])
            _stream(notification)

    def _citizens(self, tribe):
        """The members of a country, without the player whose own action is being reported."""
        skipped = self.actor.pk if self.actor else None
        return [member['id'] for member in tribe['members'] if member['id'] != skipped]

    # Requests to join: applications a leader answers and invitations a player answers

    def _requests(self):
        for row in self.state.get('applications', []):
            before = self.before['applications'].get(row['id'])
            if before is None and row['status'] == 'pending':
                self._request_received(row)
            elif before == 'pending' and row['status'] != 'pending':
                self._request_answered(row)

    def _request_received(self, row):
        tribe = self.tribes.get(row['tribe_id'])
        if tribe is None or self.actor is None:
            return
        details = {'application_id': row['id'], 'status': 'pending'}
        if row['kind'] == 'invitation':
            payload = self._payload(
                RECEIVED['invitation'],
                tribe,
                inviter=_person(self.actor, self.request),
                payer=fee_account(row),
                **details,
            )
            self._send([row['user_id']], payload)
        elif tribe['leader_id'] is not None:
            payload = self._payload(
                RECEIVED['application'], tribe, applicant=_person(self.actor, self.request), **details
            )
            self._send([tribe['leader_id']], payload)

    def _request_answered(self, row):
        # Whoever was asked sees how the request ended, and it no longer waits for them
        self._settle(self._sent(RECEIVED[row['kind']], application_id=row['id']), status=row['status'])
        tribe = self.tribes.get(row['tribe_id'])
        if tribe is None or self.actor is None or row['status'] not in ANSWERS[row['kind']]:
            return
        details = {'application_id': row['id'], 'status': row['status']}
        if row['kind'] == 'invitation':
            if row.get('inviter_id') is None:
                return
            payload = self._payload(
                NotificationType.TRIBES_INVITATION_ANSWERED,
                tribe,
                invitee=_person(self.actor, self.request),
                **details,
            )
            self._send([row['inviter_id']], payload)
        else:
            payload = self._payload(
                NotificationType.TRIBES_APPLICATION_ANSWERED,
                tribe,
                leader=_person(self.actor, self.request),
                **details,
            )
            self._send([row['user_id']], payload)

    # Citizens who left a country or were placed in one

    def _members(self):
        for user_id, old in self.before['homes'].items():
            new = self.homes.get(user_id)
            if new is not None and new['id'] == old['id']:
                continue
            # A call to vote belongs to the citizens of a country, and so does what they have not read in its
            # conversations
            calls = (NotificationType.TRIBES_ELECTION_OPENED, NotificationType.TRIBES_OVERTHROW_OPENED)
            self._remove(self._sent(*calls, tribe__id=old['id']).filter(owner_id=user_id))
            self._remove(unread.sent(self.tournament, old['id']).filter(owner_id=user_id))
            if self.action == 'remove_member' and self.actor is not None and user_id != self.actor.pk:
                payload = self._payload(
                    NotificationType.TRIBES_MEMBER_REMOVED, old, leader=_person(self.actor, self.request)
                )
                self._send([user_id], payload)
        for user_id, new in self.homes.items():
            old = self.before['homes'].get(user_id)
            if old is None or old['id'] != new['id']:
                unread.start_reading(self.tournament, user_id, new['id'])
        if self.action not in ('assign', 'join_country', 'accept_invite'):
            return
        announced = _noted(self.state, 'elections')
        for user_id, new in self.homes.items():
            old = self.before['homes'].get(user_id)
            if old is not None and old['id'] == new['id']:
                continue
            for election in new.get('elections', []):
                # A vote that is not announced yet is announced to every citizen at once, this one included
                if self._is_open(election) and f'{new["id"]}:{election["id"]}' in announced:
                    self._send([user_id], self._election_opened_payload(new, election))

    # Elections

    def _is_open(self, election):
        if election['closed']:
            return False
        return parse_datetime(election['opens_at']) <= self.now < parse_datetime(election['closes_at'])

    def _election_opened_payload(self, tribe, election):
        return self._payload(
            NotificationType.TRIBES_ELECTION_OPENED,
            tribe,
            election_id=election['id'],
            closes_at=election['closes_at'],
        )

    def _elections(self):
        if self.action == 'vote' and self.actor is not None:
            # The player has voted, which is all the call to vote asked for
            self._settle(self._sent(NotificationType.TRIBES_ELECTION_OPENED).filter(owner_id=self.actor.pk), done=True)
        for tribe in self.tribes.values():
            before = self.before['countries'].get(tribe['id'], {'closed': set(), 'leader_id': None})
            for election in tribe.get('elections', []):
                if election['closed'] and election['id'] not in before['closed']:
                    self._election_closed(tribe, election, before['leader_id'])
                elif self.tournament.status != 'finished' and self._is_open(election):
                    self._election_opened(tribe, election)

    def _election_opened(self, tribe, election):
        key = f'{tribe["id"]}:{election["id"]}'
        # The closing time is noted, so a tournament that is rescheduled corrects what was said about the vote
        if _noted(self.state, 'elections').get(key) == election['closes_at']:
            return
        payload = self._election_opened_payload(tribe, election)
        told = {
            notification.owner_id: notification
            for notification in self._sent(
                NotificationType.TRIBES_ELECTION_OPENED, election_id=election['id'], tribe__id=tribe['id']
            )
        }
        for member in tribe['members']:
            notification = told.get(member['id'])
            if notification is None:
                self._send([member['id']], payload)
            elif notification.payload != payload:
                # Only a vote nobody has cast in can be moved, so there is no vote to remember here
                notification.payload = payload
                notification.save(update_fields=['payload', 'modified_date'])
                _stream(notification)
        _marks(self.state, 'elections')[key] = election['closes_at']

    def _election_closed(self, tribe, election, previous_leader_id):
        # The result takes the place of the call to vote
        self._remove(
            self._sent(NotificationType.TRIBES_ELECTION_OPENED, election_id=election['id'], tribe__id=tribe['id'])
        )
        winner_id = election.get('winner_id')
        if winner_id is None:
            return
        username = election.get('usernames', {}).get(str(winner_id))
        payload = self._payload(
            NotificationType.TRIBES_ELECTION_CLOSED,
            tribe,
            election_id=election['id'],
            outcome=election.get('outcome'),
            winner={'id': winner_id, 'username': username},
        )
        self._send([member['id'] for member in tribe['members']], payload)
        if winner_id != previous_leader_id:
            self._hand_over_applications(tribe, winner_id)

    def _hand_over_applications(self, tribe, leader_id):
        """Applications that still wait for an answer now wait for the new leader."""
        waiting = [
            row
            for row in self.state.get('applications', [])
            if row['tribe_id'] == tribe['id'] and row['kind'] == 'application' and row['status'] == 'pending'
        ]
        applicants = {user.pk: user for user in User.objects.filter(pk__in=[row['user_id'] for row in waiting])}
        for row in waiting:
            sent = self._sent(RECEIVED['application'], application_id=row['id'])
            self._remove(sent.exclude(owner_id=leader_id))
            applicant = applicants.get(row['user_id'])
            if applicant is None or sent.filter(owner_id=leader_id).exists():
                continue
            payload = self._payload(
                RECEIVED['application'],
                tribe,
                applicant=_person(applicant, self.request),
                application_id=row['id'],
                status='pending',
            )
            self._send([leader_id], payload)

    # Votes to replace a leader between elections

    def _overthrows(self):
        for tribe in self.tribes.values():
            before = self.before['countries'].get(tribe['id'], {}).get('overthrows', {})
            for row in tribe.get('overthrows', []):
                was = before.get(row['id'])
                if row['status'] != 'open':
                    if was in (None, 'open'):
                        self._overthrow_closed(tribe, row)
                elif was is None:
                    self._overthrow_opened(tribe, row)
                elif self.action == 'vote_overthrow' and self.actor is not None:
                    # The player has voted, which is all the call to vote asked for
                    sent = self._sent(NotificationType.TRIBES_OVERTHROW_OPENED, overthrow_id=row['id'])
                    self._settle(sent.filter(owner_id=self.actor.pk), done=True)

    def _overthrow_people(self, row):
        """The leader a vote would replace and the citizen it would put in their place."""
        return {
            key: {'id': row[f'{key}_id'], 'username': row['usernames'][str(row[f'{key}_id'])]}
            for key in ('leader', 'candidate')
        }

    def _overthrow_opened(self, tribe, row):
        if self.actor is None:
            return
        payload = self._payload(
            NotificationType.TRIBES_OVERTHROW_OPENED,
            tribe,
            overthrow_id=row['id'],
            closes_at=row['closes_at'],
            proposer=_person(self.actor, self.request),
            **self._overthrow_people(row),
        )
        # Whoever called the vote is for it already
        self._send(self._citizens(tribe), payload)

    def _overthrow_closed(self, tribe, row):
        # How it ended takes the place of the call to vote
        self._remove(
            self._sent(NotificationType.TRIBES_OVERTHROW_OPENED, overthrow_id=row['id'], tribe__id=tribe['id'])
        )
        if row['status'] == PASSED:
            self._hand_over_applications(tribe, row['candidate_id'])
        # An election that closed first is announced with its own result, and so is the end of a tournament
        if row['status'] == SUPERSEDED or self.tournament.status == 'finished':
            return
        payload = self._payload(
            NotificationType.TRIBES_OVERTHROW_CLOSED,
            tribe,
            overthrow_id=row['id'],
            status=row['status'],
            in_favor=row['in_favor'],
            against=row['against'],
            members=row['members'],
            **self._overthrow_people(row),
        )
        self._send(self._citizens(tribe), payload)

    # Food

    def _cooled(self, since):
        return since is None or self.now - parse_datetime(since) >= FOOD_NOTICE_GAP

    def _food(self):
        for tribe in self.tribes.values():
            supported = asset_members(tribe)
            if not supported:
                continue
            key = str(tribe['id'])
            was_hungry = self.before['countries'].get(tribe['id'], {}).get('hungry', False)
            meals = _meals(tribe)
            daily = len(supported) * FOOD_PER_MEMBER_DAY
            low = _noted(self.state, 'food_low').get(key)
            if tribe['hungry']:
                if not was_hungry and self._cooled(_noted(self.state, 'hungry').get(key)):
                    self._send(self._citizens(tribe), self._payload(NotificationType.TRIBES_COUNTRY_HUNGRY, tribe))
                    _marks(self.state, 'hungry')[key] = self.now.isoformat()
                    # Getting a few meals back is no news to a country that was just told it has none
                    _marks(self.state, 'food_low')[key] = {'at': self.now.isoformat(), 'recovered': False}
            elif meals < daily:
                # Said once each time the stock falls under a day, not every hour it stays there
                if low is None or (low['recovered'] and self._cooled(low['at'])):
                    payload = self._payload(
                        NotificationType.TRIBES_FOOD_LOW, tribe, meals=meals, hours=meals * 24 // daily
                    )
                    self._send(self._citizens(tribe), payload)
                    _marks(self.state, 'food_low')[key] = {'at': self.now.isoformat(), 'recovered': False}
            elif low is not None and not low['recovered']:
                low['recovered'] = True

    # Work queues

    def _stopped_gathers(self, jobs, busy):
        """Tell every gatherer whose pack filled up what their gather brought in before it stopped. Answers who was
        told.

        A gather ends early when its gatherer's pack has no room left, and does not come back. Several can end in one
        stretch of time: with the pack full, each gather waiting in the queue ends as its turn comes.
        """
        actor_id = self.actor.pk if self.actor else None
        stopped = {}
        for job in jobs.values():
            if job.get('stopped') == 'pack_full' and job['id'] not in self.before['stopped']:
                stopped.setdefault(job['user_id'], []).append(job)
        for user_id, gathers in stopped.items():
            tribe = self.homes.get(user_id)
            # A player whose own action filled their pack, or queued a gather with no room for it, is shown so at once
            if tribe is None or user_id == actor_id:
                continue
            gathers.sort(key=lambda job: (job['end_at'], job['id']))
            payload = self._payload(
                NotificationType.TRIBES_GATHER_STOPPED,
                tribe,
                gathers=[
                    {
                        'item': job['item'],
                        'gathered': job['completed'],
                        'expected': job.get('expected_amount', job['quantity']),
                    }
                    for job in gathers
                ],
                # The stop is the news. A queue it left empty is said here rather than in a second notification.
                queue_empty=user_id not in busy,
            )
            self._send([user_id], payload)
        return {user_id for user_id in stopped if user_id != actor_id and user_id in self.homes}

    def _queues(self):
        jobs = {job['id']: job for job in self.state.get('jobs', [])}
        busy = {job['user_id'] for job in jobs.values() if _active(job)}
        actor_id = self.actor.pk if self.actor else None
        told = self._stopped_gathers(jobs, busy)
        for user_id, job_ids in self.before['working'].items():
            tribe = self.homes.get(user_id)
            # Work the player stopped themselves, or lost with their place in a country, is no surprise to them
            done = [jobs[job_id] for job_id in job_ids if job_id in jobs and jobs[job_id]['status'] == 'completed']
            if user_id in busy or user_id == actor_id or user_id in told or tribe is None or not done:
                continue
            last = max(done, key=lambda job: (job['end_at'], job['id']))
            payload = self._payload(
                NotificationType.TRIBES_QUEUE_EMPTY,
                tribe,
                last_job={'kind': last['kind'], 'item': last['item'], 'quantity': last['quantity']},
                # Another citizen paid to finish the last of this player's building work
                finished_by=_person(self.actor, self.request) if self.actor else None,
            )
            # One standing reminder for a tournament, however often the queue runs dry
            self._remove(self._sent(NotificationType.TRIBES_QUEUE_EMPTY).filter(owner_id=user_id))
            self._send([user_id], payload)
        if actor_id in busy and actor_id not in self.before['working']:
            # The player has put work in an empty queue, which is all the reminder asked for
            self._settle(self._sent(NotificationType.TRIBES_QUEUE_EMPTY).filter(owner_id=actor_id), done=True)

    # Attacks and the end of the tournament

    def _attack_payload(self, kind, tribe, attack):
        attacker = self.tribes[attack['attacker_id']]
        defender = self.tribes[attack['target_tribe_id']]
        return self._payload(
            kind,
            tribe,
            attack_id=attack['id'],
            attacker={key: attacker[key] for key in ('id', 'name', 'country_code')},
            defender={key: defender[key] for key in ('id', 'name', 'country_code')},
            target_id=attack['target_id'],
            target_item=attack['target_item'],
            target_plot_id=attack['target_plot_id'],
            lands_at=attack['lands_at'],
            sent=attack['sent'],
            weapons=attack['weapons'],
            **({'result': attack['result']} if kind == NotificationType.TRIBES_ATTACK_LANDED else {}),
        )

    def _attacks(self):
        for attack in self.state.get('attacks', []):
            before = self.before['attacks'].get(attack['id'])
            if before == attack['status']:
                continue
            defender = self.tribes.get(attack['target_tribe_id'])
            attacker = self.tribes.get(attack['attacker_id'])
            if defender is None or attacker is None:
                continue
            if attack['status'] == 'in_flight' and before is None:
                payload = self._attack_payload(NotificationType.TRIBES_ATTACK_INCOMING, defender, attack)
                self._send([member['id'] for member in defender['members']], payload)
            elif attack['status'] == 'landed':
                self._remove(self._sent(NotificationType.TRIBES_ATTACK_INCOMING, attack_id=attack['id']))
                for tribe in (attacker, defender):
                    payload = self._attack_payload(NotificationType.TRIBES_ATTACK_LANDED, tribe, attack)
                    self._send([member['id'] for member in tribe['members']], payload)

    # The job board

    def _contracts(self):
        """Tell whoever posted a job that it is complete. They may be anywhere when the last delivery arrives."""
        for row in self.state.get('contracts', []):
            if row['status'] != COMPLETED or self.before['contracts'].get(row['id']) != OPEN:
                continue
            owner = self.tribes.get(row['tribe_id'])
            if row['account'] == 'tribe':
                # A country's job is answered for by the citizen who posted it, or by its leader once they have left
                tribe = owner
                citizens = {member['id'] for member in owner['members']} if owner else set()
                recipient = row['user_id'] if row['user_id'] in citizens else (owner or {}).get('leader_id')
            else:
                tribe, recipient = self.homes.get(row['user_id'], owner), row['user_id']
            if tribe is None or recipient is None or (self.actor and recipient == self.actor.pk):
                continue
            payload = self._payload(
                NotificationType.TRIBES_CONTRACT_COMPLETED,
                tribe,
                contract_id=row['id'],
                title=row['title'],
                account=row['account'],
                reward=sum(line['reward'] for line in row['lines']),
                # Whoever made the delivery that completed it
                finished_by=_person(self.actor, self.request) if self.actor else None,
            )
            self._send([recipient], payload)

    def _ending_soon(self):
        tournament = self.tournament
        if (
            self.state.get('notified', {}).get('tournament_ending')
            or self.state.get('notified', {}).get('battle_soon')
            or tournament.ends_at - tournament.starts_at <= END_WARNING
            or tournament.ends_at - self.now > END_WARNING
        ):
            return
        for tribe in self.tribes.values():
            payload = self._payload(
                NotificationType.TRIBES_TOURNAMENT_ENDING, tribe, ends_at=tournament.ends_at.isoformat()
            )
            self._send([member['id'] for member in tribe['members']], payload)
        self.state.setdefault('notified', {})['tournament_ending'] = True

    def _finished(self):
        self._remove(self._sent(*CALLS_TO_ACT))
        standings = self.state.get('standings', (self.state.get('battle') or {}).get('standings', []))
        awarded = winners(self.state)
        # What the tournament added to each citizen's career, written down when it finished
        careers = {
            entry.user_id: career.gain(entry) for entry in CareerEntry.objects.filter(tournament=self.tournament)
        }
        for standing in standings:
            tribe = self.tribes.get(standing['tribe_id'])
            if tribe is None:
                continue
            payload = self._payload(
                NotificationType.TRIBES_TOURNAMENT_FINISHED,
                tribe,
                rank=standing['rank'],
                score=standing['score'],
                countries=len(standings),
                # How many countries finished level on this place, this one included
                level=sum(1 for other in standings if other['rank'] == standing['rank']),
                # What placed it among countries with the same score: `new_plots`, `production`, or `tied` when
                # they share the place. None when no other country had its score.
                decided_by=standing.get('decided_by'),
            )
            for member in tribe['members']:
                # A citizen who won an award, or shares one, hears of it with the result
                won = awarded.get(member['id'])
                gained = careers.get(member['id'])
                self._send(
                    [member['id']],
                    {**payload, **({'awards': won} if won else {}), **({'career': gained} if gained else {})},
                )
