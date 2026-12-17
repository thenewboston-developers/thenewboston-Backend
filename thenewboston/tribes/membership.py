"""Elections and citizenship. Called with the tournament locked and production caught up."""

import copy
import random
from datetime import timedelta

from django.db.models.functions import Lower
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from thenewboston.users.models import User
from thenewboston.wallets.models import Wallet

from .balance import balance_for
from .models import Tournament, TournamentParticipant
from .rules import IMMIGRATION_PER_MEMBER

MEMBERSHIP_ACTIONS = {
    'vote',
    'join_country',
    'grant_asset_access',
    'apply_join',
    'invite',
    'accept_invite',
    'approve_join',
    'reject_join',
    'decline_invite',
    'remove_member',
    'cancel_application',
    'withdraw_invite',
    'confirm_fee',
}
# How many players a search for someone to invite lists
INVITE_CANDIDATES = 8


def configure_elections(tournament, tribe, now):
    balance = balance_for(tournament)
    count = balance['election_count']
    duration = timedelta(seconds=balance['election_seconds'])
    interval = (tournament.ends_at - tournament.starts_at) / count
    tribe['elections'] = []
    for index in range(count):
        closes_at = tournament.starts_at + interval * index
        opens_at = now if index == 0 else max(now, closes_at - duration)
        if index:
            opens_at = max(opens_at, tournament.starts_at + interval * (index - 1))
        tribe['elections'].append(
            {
                'id': index + 1,
                'opens_at': opens_at.isoformat(),
                'closes_at': closes_at.isoformat(),
                'votes': {},
                'closed': False,
                'winner_id': None,
            }
        )


def open_election(tribe, now):
    return next(
        (
            election
            for election in tribe['elections']
            if not election['closed']
            and parse_datetime(election['opens_at']) <= now < parse_datetime(election['closes_at'])
        ),
        None,
    )


def open_extra_election(tournament, tribe, now):
    """Give active citizens a ballot without replacing or overlapping a scheduled election."""
    if open_election(tribe, now):
        return
    elections = tribe['elections']
    deadline = now + timedelta(seconds=balance_for(tournament)['election_seconds'])
    pending = [
        parse_datetime(election['opens_at'])
        for election in elections
        if not election['closed'] and parse_datetime(election['opens_at']) > now
    ]
    # Never disturb or overlap a scheduled vote. Closed ballots and their IDs stay intact.
    closes_at = min(deadline, tournament.ends_at, *pending)
    elections.append(
        {
            'id': max((election['id'] for election in elections), default=0) + 1,
            'opens_at': now.isoformat(),
            'closes_at': closes_at.isoformat(),
            'open_citizenship': True,
            'votes': {},
            'closed': False,
            'winner_id': None,
        }
    )
    elections.sort(key=lambda election: parse_datetime(election['closes_at']))


def asset_members(tribe):
    """Pre-existing members and founders keep their original rights."""
    return [member for member in tribe['members'] if member.get('has_asset_access', True)]


def elect(tribe, winner_id):
    tribe['leader_id'] = winner_id
    if winner_id is not None:
        winner = next(member for member in tribe['members'] if member['id'] == winner_id)
        winner.pop('has_asset_access', None)


def advance_elections(tournament, until):
    from .overthrow import election_closed
    from .services import _log

    for tribe in tournament.state['tribes']:
        for election in tribe['elections']:
            if election['closed'] or parse_datetime(election['closes_at']) > until:
                continue
            members = {member['id']: member['username'] for member in tribe['members']}
            votes = {
                voter: candidate
                for voter, candidate in election['votes'].items()
                if int(voter) in members and candidate in members
            }
            counts = {member_id: 0 for member_id in members}
            for candidate in votes.values():
                counts[candidate] += 1
            top = max(counts.values(), default=0)
            tied = sorted(member_id for member_id, count in counts.items() if count == top)
            winner = random.SystemRandom().choice(tied) if tied else None
            if winner is None:
                outcome = 'vacant'
            elif not votes and election.get('open_citizenship') and tribe['leader_id'] in members:
                winner = tribe['leader_id']
                outcome = 'incumbent'
            elif not votes:
                outcome = 'no_votes'
            elif len(tied) > 1:
                outcome = 'tie'
            else:
                outcome = 'most_votes'
            election.update(
                votes=votes,
                closed=True,
                winner_id=winner,
                outcome=outcome,
                tied=tied,
                # Names as they were at closing, so the result still reads after members move away.
                usernames={str(member_id): username for member_id, username in members.items()},
            )
            elect(tribe, winner)
            _log(tournament, tribe['id'], None, _closing_text(election['id'], outcome, members.get(winner)))
            election_closed(tournament, tribe, election)


def _closing_text(number, outcome, winner):
    if outcome == 'incumbent':
        return f'Election {number} closed. No ballots counted, so {winner} remains the leader.'
    if outcome == 'vacant':
        return f'Election {number} closed with no citizens to elect.'
    if outcome == 'no_votes':
        return f'Election {number} closed. No ballots counted, so {winner} was picked at random from the citizens.'
    if outcome == 'tie':
        return (
            f'Election {number} closed in a tie. {winner} won the random draw and was elected leader. '
            'Every ballot is now public.'
        )
    return f'Election {number} closed. {winner} was elected leader. Every ballot is now public.'


def withdraw_ballots(tribe, user_id):
    """A member who leaves takes back their ballot in every election that has not closed."""
    for election in tribe['elections']:
        if not election['closed']:
            election['votes'].pop(str(user_id), None)


def public_elections(tribe, user_id):
    """Open ballots reveal only the viewer's own choice, never candidate totals."""
    result = []
    for election in tribe['elections']:
        row = copy.deepcopy(election)
        votes = row.pop('votes')
        row['my_vote'] = votes.get(str(user_id))
        if election['closed']:
            row['votes'] = votes
        result.append(row)
    return result


def _leader(tribe, user_id):
    if tribe is None or tribe['leader_id'] != user_id:
        raise PermissionDenied('Only the elected leader can do that.')


def removable_member(tribe, user, data, now):
    """The member this leader may remove now. Raises with the reason when the removal would be refused."""
    from .overthrow import open_overthrow
    from .services import _find, _integer

    _leader(tribe, user.pk)
    if open_election(tribe, now):
        raise ValidationError('Members cannot be removed while voting is open.')
    if open_overthrow(tribe):
        # A leader could otherwise end the vote by removing whoever is for it
        raise ValidationError('Citizens cannot be removed while a vote to replace the leader is open.')
    member_id = _integer(data, 'user_id')
    member = _find(tribe['members'], member_id, 'Member')
    if member_id == tribe['leader_id']:
        raise ValidationError('The leader must wait for a successor before leaving.')
    return member


def _active_user(user_id):
    user = User.objects.filter(pk=user_id, is_active=True).first()
    if user is None:
        raise ValidationError('Choose an active registered player.')
    return user


def _open_application(state, user_id):
    return next(
        (row for row in state.get('applications', []) if row['user_id'] == user_id and row['status'] == 'pending'),
        None,
    )


def immigration_fee(tribe):
    """Deprecated fee field for older clients. Joining is free at every population."""
    return IMMIGRATION_PER_MEMBER * len(tribe['members'])


def wallet_balances(user_ids):
    """TNB each of these players holds now, read without locking."""
    held = dict(
        Wallet.objects.filter(owner_id__in=list(user_ids), currency__ticker='TNB').values_list('owner_id', 'balance')
    )
    return {user_id: held.get(user_id, 0) for user_id in user_ids}


def fee_account(application):
    """Legacy display field for requests. No account is charged on joining."""
    if application['kind'] == 'invitation' and application['payer'] == 'personal':
        return 'tribe'
    return application['payer']


def fee_payer_id(application, target):
    """The player who answers for the account that pays the fee: only they can agree to a price."""
    payer = fee_account(application)
    if payer == 'inviter':
        return application['inviter_id']
    if payer == 'tribe':
        return target['leader_id']
    return application['user_id']


def _fee_limit(data, fee):
    """The most a player agrees to pay: the fee on their screen. It is refused when the fee is already higher."""
    from .services import _integer

    if data.get('max_fee') is None:
        return None
    limit = _integer(data, 'max_fee', minimum=0)
    if fee > limit:
        raise ValidationError(f'The fee is now {fee} TNB, not {limit} TNB. Check the new fee and try again.')
    return limit


def _invite_blocker(tournament, tribe, applicant, enrolled=None):
    """Why a leader cannot invite this player to their country now, or None when they can."""
    state = tournament.state
    current = next((t for t in state['tribes'] if any(m['id'] == applicant.pk for m in t['members'])), None)
    if current and current['id'] == tribe['id']:
        return f'Already a citizen of {tribe["name"]}.'
    pending = _open_application(state, applicant.pk)
    if pending and pending['tribe_id'] == tribe['id']:
        if pending['kind'] == 'invitation':
            return 'Already invited. Waiting for their answer.'
        return 'Has already applied to join. Answer their application instead.'
    if current:
        return f'Citizen of {current["name"]}. Players can switch countries directly.'
    if enrolled is None:
        enrolled = TournamentParticipant.objects.filter(tournament=tournament, user=applicant).exists()
    if enrolled:
        return 'Already in this tournament. They can join directly.'
    if pending:
        return 'Has an open invitation or application to another country.'
    return None


def invite_candidates(user, tournament_id, query, request=None):
    """Players whose username matches what a leader typed, each marked with whether they can be invited now."""
    from .services import _avatars, _tribe

    tournament = Tournament.objects.filter(pk=tournament_id, gameplay_retired_at__isnull=True).first()
    if tournament is None:
        raise NotFound('Tournament not found.')
    tribe = _tribe(tournament.state, user.pk, required=False)
    _leader(tribe, user.pk)
    query = query.strip().lstrip('@')
    if not query:
        return []
    people = User.objects.filter(is_active=True).exclude(pk=user.pk).order_by(Lower('username'), 'pk')
    # Names that start with what was typed come first, then names that only contain it
    found = list(people.filter(username__istartswith=query)[:INVITE_CANDIDATES])
    if len(found) < INVITE_CANDIDATES:
        rest = people.filter(username__icontains=query).exclude(pk__in=[row.pk for row in found])
        found += list(rest[: INVITE_CANDIDATES - len(found)])
    enrolled = set(
        TournamentParticipant.objects.filter(tournament=tournament, user__in=found).values_list('user_id', flat=True)
    )
    avatars = _avatars([row.pk for row in found], request)
    results = []
    for row in found:
        blocker = _invite_blocker(tournament, tribe, row, row.pk in enrolled)
        results.append(
            {
                'id': row.pk,
                'username': row.username,
                'avatar': avatars.get(row.pk),
                'eligible': blocker is None,
                'reason': blocker,
            }
        )
    return results


def _new_application(tournament, tribe, user, action, data, now):
    from .services import _choice, _find, _id, _integer, _log, _tribe

    state = tournament.state
    if action == 'invite':
        _leader(tribe, user.pk)
        target = tribe
        applicant = _active_user(_integer(data, 'user_id'))
        if applicant.pk == user.pk:
            raise ValidationError('You cannot invite yourself.')
        if TournamentParticipant.objects.filter(tournament=tournament, user=applicant).exists():
            raise ValidationError('Invite a player who is not already in this tournament.')
        if data.get('payer') == 'personal':
            raise ValidationError('An invited player never pays the fee. Pay it yourself or from the treasury.')
        # Joining is free for whoever is invited: the country pays unless the leader takes the fee on themself
        payer = _choice(data, 'payer', ('inviter', 'tribe'), default='tribe')
        inviter_id = user.pk
    else:
        target = _find(state['tribes'], _integer(data, 'tribe_id'), 'Country')
        applicant = user
        # A player who applies always pays the fee from their own wallet. A page sent before this rule can still offer
        # the treasury, so asking for it is refused rather than quietly charging the player.
        if data.get('payer') not in (None, 'personal'):
            raise ValidationError('Whoever applies pays the fee from their own wallet.')
        payer = 'personal'
        inviter_id = None
    if target['leader_id'] is None:
        raise ValidationError('Wait until this country has elected its first leader.')
    current = _tribe(state, applicant.pk, required=False)
    if current and current['id'] == target['id']:
        raise ValidationError('This player already belongs to that country.')
    if current and current['leader_id'] == applicant.pk:
        raise ValidationError('An elected leader must wait for a successor before moving.')
    if _open_application(state, applicant.pk):
        if action == 'invite':
            raise ValidationError(f'{applicant.username} already has an open invitation or application.')
        raise ValidationError('Cancel or finish the existing application first.')
    fee = immigration_fee(target)
    limit = _fee_limit(data, fee)
    if action == 'apply_join':
        # Said now, to the one player who can do something about it, instead of to the leader when they approve
        held = wallet_balances([applicant.pk])[applicant.pk]
        if held < fee:
            raise ValidationError(
                f'Joining {target["name"]} costs {fee} TNB and your wallet holds {held} TNB. Add TNB to your wallet first.'
            )
    row = {
        'id': _id(state),
        'user_id': applicant.pk,
        'username': applicant.username,
        'tribe_id': target['id'],
        'inviter_id': inviter_id,
        'payer': payer,
        'status': 'pending',
        'kind': 'invitation' if action == 'invite' else 'application',
        # The fee when this was sent. It is the most that is charged: an invitation keeps it, and an application
        # keeps it until the payer agrees to more.
        'max_fee': fee if limit is None else limit,
        'created_at': now.isoformat(),
    }
    state['applications'].append(row)
    _log(
        tournament,
        target['id'],
        user.pk,
        f'invited {applicant.username} to join.' if inviter_id else 'applied to join.',
    )


def _join(tournament, target, now, user):
    from .overthrow import member_left
    from .services import _cancel_membership_work, _log, _player, _tribe

    state = tournament.state
    # Only the caller can join. The payload never selects the new citizen or a payer.
    applicant = _active_user(user.pk)
    old = _tribe(state, applicant.pk, required=False)
    if old and old['id'] == target['id']:
        raise ValidationError('This player already belongs to that country.')
    if old and old['leader_id'] == applicant.pk:
        raise ValidationError('An elected leader must wait for a successor before moving.')
    if old and tournament.status == 'active' and len(old['members']) == 1:
        # A country awaiting its first election still needs a citizen at settlement.
        raise ValidationError('The last citizen cannot leave an active country.')
    if old:
        _cancel_membership_work(tournament, old, applicant.pk)
        old['members'] = [member for member in old['members'] if member['id'] != applicant.pk]
        withdraw_ballots(old, applicant.pk)
        _log(tournament, old['id'], applicant.pk, f'moved to {target["name"]}.')
        member_left(tournament, old, applicant.pk, now)
    _player(state, applicant)
    member = {'id': applicant.pk, 'username': applicant.username}
    invitation = _open_application(state, applicant.pk)
    invited = invitation and invitation['kind'] == 'invitation' and invitation['tribe_id'] == target['id']
    if tournament.status == 'active' and not invited:
        member['has_asset_access'] = False
    target['members'].append(member)
    TournamentParticipant.objects.get_or_create(tournament=tournament, user=applicant)
    if tournament.status == 'upcoming':
        if old:
            old['shelter'] = len(old['members'])
        target['shelter'] = len(target['members'])
    if tournament.status == 'active' and target['leader_id'] is None:
        open_extra_election(tournament, target, now)
    for row in state['applications']:
        if row['status'] == 'pending' and row['user_id'] == applicant.pk and row['kind'] == 'invitation':
            row['status'] = 'accepted' if row['tribe_id'] == target['id'] else 'declined'
            row['fee'] = 0
    _log(tournament, target['id'], applicant.pk, f'joined {target["name"]}.')


def membership_action(tournament, tribe, user, action, data, now):
    from .services import _cancel_membership_work, _find, _integer, _log

    if action not in MEMBERSHIP_ACTIONS:
        return False
    state = tournament.state
    state.setdefault('applications', [])
    if action == 'vote':
        if tribe is None:
            raise PermissionDenied('Join a country before voting.')
        election = open_election(tribe, now)
        if election is None:
            raise ValidationError('Voting is not open.')
        candidate_id = _integer(data, 'candidate_id')
        if candidate_id not in {member['id'] for member in tribe['members']}:
            raise ValidationError('Vote for a current member of your country.')
        election['votes'][str(user.pk)] = candidate_id
        # Never write candidate identities to the public activity log while voting.
        return True
    if action == 'join_country':
        target = _find(state['tribes'], _integer(data, 'tribe_id'), 'Country')
        _join(tournament, target, now, user)
        return True
    if action in ('apply_join', 'approve_join', 'reject_join', 'confirm_fee', 'cancel_application'):
        # Sending a request under the old rules never authorized an instant move or cancellation of work.
        raise ValidationError('Applications have ended. Refresh the page to join a country directly for free.')
    if action == 'invite':
        _new_application(tournament, tribe, user, action, data, now)
        return True
    if action == 'grant_asset_access':
        _leader(tribe, user.pk)
        member = _find(tribe['members'], _integer(data, 'user_id'), 'Member')
        if tournament.status != 'active' or member.get('has_asset_access', True):
            raise ValidationError('This citizen already has access to shared assets.')
        member.pop('has_asset_access')
        _log(tournament, tribe['id'], user.pk, f'gave {member["username"]} access to shared assets and payouts.')
        return True
    if action == 'remove_member':
        member = removable_member(tribe, user, data, now)
        _cancel_membership_work(tournament, tribe, member['id'])
        tribe['members'].remove(member)
        _log(tournament, tribe['id'], user.pk, f'removed {member["username"]} from the country.')
        return True
    application = _find(state['applications'], _integer(data, 'application_id'), 'Application')
    if application['status'] != 'pending':
        raise ValidationError('This application has already been resolved.')
    target = _find(state['tribes'], application['tribe_id'], 'Country')
    if action == 'confirm_fee':
        if application['kind'] == 'invitation':
            raise ValidationError('An invitation keeps the fee it was sent at, so there is no new fee to agree to.')
        if user.pk != fee_payer_id(application, target):
            raise PermissionDenied('Only whoever pays the fee can agree to a new one.')
        if data.get('max_fee') is None:
            raise ValidationError('max_fee is required.')
        application['max_fee'] = _fee_limit(data, immigration_fee(target))
        whose = 'their own' if application['user_id'] == user.pk else f'{application["username"]}’s'
        fee = f'{application["max_fee"]:,} TNB'
        _log(tournament, target['id'], user.pk, f'agreed to a fee of up to {fee} for {whose} {application["kind"]}.')
        return True
    if action == 'withdraw_invite':
        if application['kind'] != 'invitation':
            raise ValidationError('Only an invitation can be withdrawn.')
        if user.pk not in (application['inviter_id'], target['leader_id']):
            raise PermissionDenied('Only the inviter or the elected leader can withdraw this invitation.')
        application['status'] = 'withdrawn'
        _log(tournament, target['id'], user.pk, f'withdrew the invitation sent to {application["username"]}.')
        return True
    if action in ('approve_join', 'reject_join'):
        _leader(target, user.pk)
        if application['kind'] != 'application':
            raise ValidationError('The invited player must respond to this invitation.')
    else:
        if application['user_id'] != user.pk:
            raise PermissionDenied('Only the invited player or applicant may respond.')
        if action in ('accept_invite', 'decline_invite') and application['kind'] != 'invitation':
            raise ValidationError('The destination leader must respond to this application.')
        if action == 'cancel_application' and application['kind'] != 'application':
            raise ValidationError('Decline the invitation instead.')
    if action == 'accept_invite':
        _join(tournament, target, now, user)
    else:
        status = {'reject_join': 'rejected', 'decline_invite': 'declined', 'cancel_application': 'cancelled'}[action]
        application['status'] = status
        # The leader turns an application down; the player themself declines an invitation or takes an application back
        outcome = {
            'reject_join': f'turned down {application["username"]}’s application to join.',
            'decline_invite': 'declined the invitation to join.',
            'cancel_application': 'withdrew their application to join.',
        }[action]
        _log(tournament, target['id'], user.pk, outcome)
    return True
