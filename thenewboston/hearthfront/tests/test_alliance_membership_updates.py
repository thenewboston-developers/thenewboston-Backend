"""Admission closes stale offers, withdrawal belongs to applicants, and public previews stay bounded."""

from unittest.mock import patch

import pytest
from django.test import Client

from thenewboston.hearthfront import alliances, services
from thenewboston.hearthfront.alliance_models import Alliance, AllianceEvent, AllianceJoinRequest, AllianceMembership
from thenewboston.hearthfront.models import PlayerImage
from thenewboston.hearthfront.tests.helpers import create_player

pytestmark = pytest.mark.django_db


@pytest.fixture
def applicants():
    return [create_player(name, 'Alliance!Offers!481') for name in ('Applicant', 'HostOne', 'HostTwo')]


@pytest.mark.parametrize('admission', ['create', 'approve', 'accept_invitation', 'rejoin'])
def test_every_admission_closes_other_offers_and_leaving_cannot_restore_them(applicants, admission):
    applicant, first_host, second_host = applicants
    first = alliances.create(first_host, 'First host')['alliance']['id']
    second = alliances.create(second_host, 'Second host')['alliance']['id']
    if admission == 'rejoin':
        target = alliances.create(applicant, 'Returning company')['alliance']['id']
        alliances.leave(applicant, target)
    pending_request = alliances.request_join(applicant, first)['request']
    pending_invitation = alliances.invite(second_host, second, applicant.user.username)['request']
    accepted_id = None
    if admission == 'create':
        target = alliances.create(applicant, 'New company')['alliance']['id']
    elif admission == 'approve':
        target, accepted_id = first, pending_request['id']
        alliances.resolve_request(first_host, first, accepted_id, 'accept')
    elif admission == 'accept_invitation':
        target, accepted_id = second, pending_invitation['id']
        alliances.resolve_request(applicant, second, accepted_id, 'accept')
    else:
        alliances.request_join(applicant, target)
    assert not AllianceJoinRequest.objects.filter(player=applicant, status='pending').exists()
    for pending in (pending_request, pending_invitation):
        expected = 'accepted' if pending['id'] == accepted_id else 'cancelled'
        assert AllianceJoinRequest.objects.get(pk=pending['id']).status == expected
    assert alliances.overview(applicant)['invitations'] == []
    alliances.leave(applicant, target)
    assert alliances.overview(applicant)['invitations'] == []
    with pytest.raises(services.GameError, match='not found'):
        alliances.resolve_request(applicant, second, pending_invitation['id'], 'accept')


def test_failed_creation_preserves_pending_offers(applicants):
    applicant, host, _ = applicants
    target = alliances.create(host, 'Reserved name')['alliance']['id']
    request = alliances.request_join(applicant, target)['request']
    with pytest.raises(services.GameError, match='already has'):
        alliances.create(applicant, 'Reserved name')
    assert AllianceJoinRequest.objects.get(pk=request['id']).status == 'pending'
    assert not AllianceMembership.objects.filter(player=applicant).exists()
    with patch('thenewboston.hearthfront.alliances.event', side_effect=RuntimeError('failed audit write')):
        with pytest.raises(RuntimeError):
            alliances.create(applicant, 'Rolled back company')
    assert AllianceJoinRequest.objects.get(pk=request['id']).status == 'pending'
    assert not AllianceMembership.objects.filter(player=applicant).exists()
    assert not Alliance.objects.filter(name='Rolled back company').exists()


def test_only_applicant_can_withdraw_and_then_submit_a_new_request(applicants):
    applicant, host, outsider = applicants
    target = alliances.create(host, 'Applications welcome')['alliance']['id']
    request = alliances.request_join(applicant, target)['request']
    url = f'/api/hearthfront/alliances/{target}/requests/{request["id"]}'
    client = Client()
    assert client.post(url, {'action': 'withdraw'}, content_type='application/json').status_code == 401
    for unauthorized in (host, outsider):
        client.force_login(unauthorized.user)
        assert client.post(url, {'action': 'withdraw'}, content_type='application/json').status_code == 403
    client.force_login(applicant.user)
    withdrawn = client.post(url, {'action': 'withdraw'}, content_type='application/json')
    assert withdrawn.status_code == 200
    assert withdrawn.json()['request']['status'] == 'withdrawn'
    assert alliances.overview(applicant)['invitations'] == []
    assert AllianceEvent.objects.filter(alliance_id=target, actor=applicant, kind='application_withdrawn').count() == 1
    assert client.post(url, {'action': 'withdraw'}, content_type='application/json').status_code == 404
    with pytest.raises(services.GameError, match='not found'):
        alliances.resolve_request(host, target, request['id'], 'accept')
    replacement = alliances.request_join(applicant, target)['request']
    assert replacement['id'] != request['id'] and replacement['status'] == 'pending'


def test_withdraw_requires_csrf_and_invitations_still_use_decline(applicants):
    applicant, host, _ = applicants
    target = alliances.create(host, 'Invitations welcome')['alliance']['id']
    request = alliances.invite(host, target, applicant.user.username)['request']
    url = f'/api/hearthfront/alliances/{target}/requests/{request["id"]}'
    client = Client(enforce_csrf_checks=True)
    client.force_login(applicant.user)
    assert client.post(url, {'action': 'withdraw'}, content_type='application/json').status_code == 403
    token = client.get('/api/hearthfront/csrf').json()['csrfToken']
    assert (
        client.post(url, {'action': 'withdraw'}, content_type='application/json', HTTP_X_CSRFTOKEN=token).status_code
        == 403
    )
    declined = client.post(url, {'action': 'deny'}, content_type='application/json', HTTP_X_CSRFTOKEN=token)
    assert declined.status_code == 200
    assert AllianceJoinRequest.objects.get(pk=request['id']).status == 'denied'


def test_directory_previews_are_limited_and_activity_includes_former_members(applicants):
    applicant, host, outsider = applicants
    target = alliances.create(host, 'Portrait company')['alliance']['id']
    roster = [host, applicant] + [create_player(f'Preview{i}', 'Preview!People!829') for i in range(4)]
    for member in roster[1:]:
        request = alliances.request_join(member, target)['request']
        alliances.resolve_request(host, target, request['id'], 'accept')
    image = PlayerImage.objects.create(player=applicant, kind='avatar', content=b'public', width=1, height=1)
    expected_url = f'/api/hearthfront/media/{applicant.pk}/avatar/{image.version}'
    directory = alliances.overview(outsider)['alliances'][0]
    assert directory['member_count'] == 6
    assert [m['player_id'] for m in directory['member_preview']] == [m.pk for m in roster[:4]]
    assert directory['member_preview'][1]['avatar_url'] == expected_url
    assert set(directory['member_preview'][1]) == {'player_id', 'username', 'avatar_url'}
    alliances.leave(applicant, target)
    alliance = Alliance.objects.get(pk=target)
    alliances.event(alliance, None, 'peaceful', 'The alliance returned to peace.')
    detail = alliances.detail(outsider, target)['alliance']
    leave_event = next(event for event in detail['events'] if event['kind'] == 'left')
    assert leave_event['actor'] == applicant.user.username
    assert leave_event['actor_id'] == applicant.pk and leave_event['actor_avatar_url'] == expected_url
    assert detail['events'][0]['actor'] is None
    assert detail['events'][0]['actor_id'] is None and detail['events'][0]['actor_avatar_url'] is None


def test_departure_allows_new_applications_without_reviving_old_offers(applicants):
    applicant, host, other_host = applicants
    target = alliances.create(host, 'First company')['alliance']['id']
    other = alliances.create(other_host, 'Second company')['alliance']['id']
    accepted = alliances.request_join(applicant, target)['request']
    old = alliances.request_join(applicant, other)['request']
    alliances.resolve_request(host, target, accepted['id'], 'accept')
    assert AllianceJoinRequest.objects.get(pk=old['id']).status == 'cancelled'
    alliances.leave(applicant, target)
    current = alliances.request_join(applicant, other)['request']
    assert current['id'] != old['id'] and current['status'] == 'pending'
    assert AllianceJoinRequest.objects.get(pk=old['id']).status == 'cancelled'
    assert list(
        AllianceJoinRequest.objects.filter(player=applicant, status='pending').values_list('id', flat=True)
    ) == [
        AllianceJoinRequest.objects.get(pk=current['id']).pk,
    ]
