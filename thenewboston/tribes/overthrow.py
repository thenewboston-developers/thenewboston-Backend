"""Votes to replace a country's leader between elections.

Elections choose the leader on the tournament's schedule, and a tournament may hold only the one at kickoff. Only
the leader answers applications, invites players, aims the weapons and removes citizens, so a leader who stops
playing would hold their country up until the next election or the end. Any citizen can therefore call a vote that
proposes another citizen for the leader's place.

A country has one such vote open at a time. Each citizen votes for or against it and may change their vote while it
is open. It ends the moment it is decided: more than half of the citizens for it puts the proposed citizen in the
leader's place, and half or more against it leaves the leader where they are. Otherwise it runs out of time. The
former leader stays a citizen.

Called with the tournament locked, like the rest of membership. Every vote is kept with its country under
`overthrows`, the open one and the ones that ended.
"""

from datetime import timedelta

from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import PermissionDenied, ValidationError

from .balance import balance_for

OVERTHROW_ACTIONS = {'start_overthrow', 'vote_overthrow'}
CHOICES = ('for', 'against')
# How a vote ends. Only the first replaces the leader.
PASSED = 'passed'
# Half or more of the citizens voted against it, so it could no longer pass
REJECTED = 'rejected'
EXPIRED = 'expired'
# A scheduled election closed first. Its result is the newer word on who leads.
SUPERSEDED = 'superseded'
CANDIDATE_LEFT = 'candidate_left'
# The endings that were the citizens' answer to whoever called the vote. That citizen waits before calling another.
TURNED_DOWN = (REJECTED, EXPIRED)
# How many votes a country's citizens are sent: the open one and the latest that ended
SHOWN = 5


def open_overthrow(tribe):
    return next((row for row in tribe.get('overthrows', []) if row['status'] == 'open'), None)


def needed(members):
    """How many citizens in favor replace the leader: more than half of them."""
    return members // 2 + 1


def tally(tribe, row):
    """Citizens for and against, and how many citizens there are. Only current citizens count."""
    members = {member['id'] for member in tribe['members']}
    votes = [choice for voter, choice in row['votes'].items() if int(voter) in members]
    return votes.count('for'), votes.count('against'), len(members)


def wait_until(tournament, tribe, user_id):
    """When this citizen may call a vote again, or None when nothing holds them back.

    A citizen whose vote was turned down waits as long as a vote lasts, so one citizen cannot keep a country voting.
    """
    ended = [
        parse_datetime(row['closed_at'])
        for row in tribe.get('overthrows', [])
        if row['proposer_id'] == user_id and row['status'] in TURNED_DOWN
    ]
    if not ended:
        return None
    return max(ended) + timedelta(seconds=balance_for(tournament)['overthrow_seconds'])


def _wait(seconds):
    """A wait in words: "25 minutes", "3 hours", "1 hour 20 minutes"."""
    hours, minutes = divmod(max(1, -(-int(seconds) // 60)), 60)
    parts = []
    if hours:
        parts.append(f'{hours} hour{"" if hours == 1 else "s"}')
    if minutes:
        parts.append(f'{minutes} minute{"" if minutes == 1 else "s"}')
    return ' '.join(parts)


def _name(row, user_id):
    return row['usernames'][str(user_id)]


def _citizens(count):
    return f'{count} citizen{"" if count == 1 else "s"}'


def _close(tournament, tribe, row, status, at, text):
    """End a vote and write how it ended in the country's record. The count is kept as it stood at that moment."""
    from .services import _log

    in_favor, against, members = tally(tribe, row)
    row.update(
        status=status,
        closed_at=at.isoformat(),
        in_favor=in_favor,
        against=against,
        members=members,
        # Names as they were when it ended, so the result still reads after citizens move away
        usernames={**row['usernames'], **{str(member['id']): member['username'] for member in tribe['members']}},
    )
    _log(tournament, tribe['id'], None, text)


def _settle(tournament, tribe, row, now):
    """End the vote if it is decided: enough citizens for it, or too many against it to ever pass."""
    in_favor, against, members = tally(tribe, row)
    leader, candidate = _name(row, row['leader_id']), _name(row, row['candidate_id'])
    if in_favor * 2 > members:
        from .membership import elect

        elect(tribe, row['candidate_id'])
        _close(
            tournament,
            tribe,
            row,
            PASSED,
            now,
            f'The vote to replace {leader} passed with {in_favor} of {_citizens(members)} in favor. '
            f'{candidate} now leads {tribe["name"]}, and {leader} stays a citizen.',
        )
    elif against * 2 >= members:
        _close(
            tournament,
            tribe,
            row,
            REJECTED,
            now,
            f'The vote to replace {leader} with {candidate} failed: {against} of {_citizens(members)} voted against '
            f'it. {leader} stays leader.',
        )


def _expire(tournament, tribe, row):
    in_favor, _, members = tally(tribe, row)
    leader, candidate = _name(row, row['leader_id']), _name(row, row['candidate_id'])
    _close(
        tournament,
        tribe,
        row,
        EXPIRED,
        parse_datetime(row['closes_at']),
        f'The vote to replace {leader} with {candidate} ran out of time with {in_favor} of {_citizens(members)} in '
        f'favor. It needed {needed(members)}. {leader} stays leader.',
    )


def advance_overthrows(tournament, until):
    """End every vote whose time has run out."""
    for tribe in tournament.state['tribes']:
        row = open_overthrow(tribe)
        if row and parse_datetime(row['closes_at']) <= until:
            _expire(tournament, tribe, row)


def election_closed(tournament, tribe, election):
    """A scheduled election has just chosen the leader, which ends a vote to replace the one before."""
    row = open_overthrow(tribe)
    if row is None:
        return
    closed_at = parse_datetime(election['closes_at'])
    if parse_datetime(row['closes_at']) <= closed_at:
        # It had already run out of time when the election closed
        _expire(tournament, tribe, row)
        return
    leader, candidate = _name(row, row['leader_id']), _name(row, row['candidate_id'])
    _close(
        tournament,
        tribe,
        row,
        SUPERSEDED,
        closed_at,
        f'The vote to replace {leader} with {candidate} ended without a result, because election {election["id"]} '
        'closed first.',
    )


def member_left(tournament, tribe, user_id, now):
    """A citizen who leaves takes their vote with them. Called once they are off the country's list of citizens.

    With one citizen fewer, the votes that are left may decide it. A vote whose proposed leader left has nobody to
    put in the leader's place.
    """
    row = open_overthrow(tribe)
    if row is None:
        return
    row['votes'].pop(str(user_id), None)
    if row['candidate_id'] != user_id:
        _settle(tournament, tribe, row, now)
        return
    leader, candidate = _name(row, row['leader_id']), _name(row, row['candidate_id'])
    _close(
        tournament,
        tribe,
        row,
        CANDIDATE_LEFT,
        now,
        f'The vote to replace {leader} with {candidate} ended, because {candidate} left the country.',
    )


def public_overthrows(tribe, user_id):
    """A country's votes as its own citizens see them.

    While a vote is open they see how many are for and against it and their own vote, never who voted which way.
    Every vote becomes public to them when it ends, as the ballots of an election do.
    """
    result = []
    for row in tribe.get('overthrows', [])[-SHOWN:]:
        view = {
            key: row[key]
            for key in (
                'id',
                'proposer_id',
                'leader_id',
                'candidate_id',
                'opened_at',
                'closes_at',
                'status',
                'closed_at',
                'usernames',
            )
        }
        if row['status'] == 'open':
            view['in_favor'], view['against'], view['members'] = tally(tribe, row)
        else:
            view.update({key: row[key] for key in ('in_favor', 'against', 'members', 'votes')})
        view['needed'] = needed(view['members'])
        view['my_vote'] = row['votes'].get(str(user_id))
        result.append(view)
    return result


def _start(tournament, tribe, user, data, now):
    from .membership import open_election
    from .services import _id, _integer, _log

    if tournament.status != 'active':
        raise ValidationError('A leader can be replaced once the tournament has started.')
    if tribe['leader_id'] is None:
        raise ValidationError('This country has no leader to replace.')
    if open_overthrow(tribe):
        raise ValidationError('A vote to replace the leader is already open.')
    if open_election(tribe, now):
        raise ValidationError('An election is open. Vote for the next leader there.')
    members = {member['id']: member['username'] for member in tribe['members']}
    candidate_id = _integer(data, 'candidate_id')
    if candidate_id not in members:
        raise ValidationError('Propose a current citizen of your country.')
    leader_id = tribe['leader_id']
    if candidate_id == leader_id:
        raise ValidationError(f'{members[candidate_id]} already leads the country.')
    wait = wait_until(tournament, tribe, user.pk)
    if wait and wait > now:
        raise ValidationError(
            'Your last vote to replace the leader did not pass. You can call another in '
            f'{_wait((wait - now).total_seconds())}.'
        )
    closes_at = now + timedelta(seconds=balance_for(tournament)['overthrow_seconds'])
    tribe.setdefault('overthrows', []).append(
        {
            'id': _id(tournament.state),
            'proposer_id': user.pk,
            'leader_id': leader_id,
            'candidate_id': candidate_id,
            'opened_at': now.isoformat(),
            # Voting closes by the tournament deadline
            'closes_at': min(closes_at, tournament.ends_at).isoformat(),
            # Whoever calls the vote is for it
            'votes': {str(user.pk): 'for'},
            'status': 'open',
            'closed_at': None,
            'usernames': {str(user_id): members[user_id] for user_id in {user.pk, leader_id, candidate_id}},
        }
    )
    if user.pk == leader_id:
        text = f'called a vote to hand the leadership to {members[candidate_id]}.'
    elif user.pk == candidate_id:
        text = f'called a vote to take over from {members[leader_id]} as leader.'
    else:
        text = f'called a vote to replace {members[leader_id]} with {members[candidate_id]} as leader.'
    _log(tournament, tribe['id'], user.pk, text)


def _vote(tournament, tribe, user, data, now):
    from .services import _choice, _find, _integer

    row = _find(tribe.get('overthrows', []), _integer(data, 'overthrow_id'), 'Vote')
    if row['status'] != 'open':
        raise ValidationError('This vote has ended.')
    # Who voted which way is not written to the country's record while the vote is open
    row['votes'][str(user.pk)] = _choice(data, 'choice', CHOICES)
    _settle(tournament, tribe, row, now)


def overthrow_action(tournament, tribe, user, action, data, now):
    if action not in OVERTHROW_ACTIONS:
        return False
    if tribe is None:
        raise PermissionDenied('Join a country before voting.')
    if action == 'start_overthrow':
        _start(tournament, tribe, user, data, now)
    else:
        _vote(tournament, tribe, user, data, now)
    return True
