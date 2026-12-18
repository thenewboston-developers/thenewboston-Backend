import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from thenewboston.marketplace import services
from thenewboston.marketplace.models import Bounty, BountyApplication, BountyStatus

from .factories import (
    api_draft,
    client_for,
    make_application,
    make_assigned,
    make_draft,
    make_open,
    make_submitted,
    make_user,
    submission_data,
)

BOUNTIES = '/api/marketplace/bounties'


def action(**extra):
    return {'request_id': str(uuid.uuid4()), **extra}


# Drafts


def test_creating_a_draft(creator):
    data = api_draft(skills=['  React ', 'react', 'Type Script'])

    response = client_for(creator).post(BOUNTIES, data, format='json')

    assert response.status_code == 201, response.data
    assert response.data['status'] == BountyStatus.DRAFT
    assert response.data['skills'] == ['react', 'type script']
    assert response.data['escrow'] is None
    assert response.data['permitted_actions'] == ['edit', 'publish', 'cancel']
    # Retrying the same creation returns the same draft
    retry = client_for(creator).post(BOUNTIES, data, format='json')
    assert retry.status_code == 201
    assert retry.data['id'] == response.data['id']
    conflicting = client_for(creator).post(BOUNTIES, {**data, 'reward': 1}, format='json')
    assert conflicting.status_code == 409
    assert Bounty.objects.count() == 1


@pytest.mark.parametrize(
    'field, value',
    [
        ('reward', 0),
        ('reward', -5),
        ('reward', 1_000_000_001),
        ('reward', 2**63),
        ('reward', 12.5),
        ('reward', True),
        ('reward', '1e3'),
        ('work_duration_days', 0),
        ('work_duration_days', 181),
        ('title', 'x' * 121),
        ('description', 'x' * 20_001),
        ('category', 'gambling'),
        ('difficulty', 'impossible'),
        ('skills', ['ok'] * 11),
        ('skills', ['<script>']),
        ('repository_url', 'http://github.com/a/b'),
        ('repository_url', 'https://gitlab.com/a/b'),
        ('repository_url', 'javascript:alert(1)'),
        ('repository_url', 'https://user:pass@github.com/a/b'),
        ('issue_url', 'https://github.com/a/b/pull/1'),
    ],
)
def test_invalid_drafts_are_rejected(creator, field, value):
    response = client_for(creator).post(BOUNTIES, api_draft(**{field: value}), format='json')

    assert response.status_code == 400, response.data
    assert field in response.data
    assert not Bounty.objects.exists()


@pytest.mark.parametrize('delta', [timedelta(minutes=30), timedelta(days=-1), timedelta(days=91)])
def test_application_deadline_must_be_reasonable(creator, delta):
    response = client_for(creator).post(BOUNTIES, api_draft(application_deadline=timezone.now() + delta), format='json')

    assert response.status_code == 400
    assert 'application_deadline' in response.data


def test_protected_fields_cannot_be_written(creator):
    for field, value in [('status', 'completed'), ('version', 9), ('developer', 2), ('creator', 2), ('escrow', 1)]:
        response = client_for(creator).post(BOUNTIES, {**api_draft(), field: value}, format='json')
        assert response.status_code == 400, field
    bounty = make_draft(creator)
    response = client_for(creator).patch(f'{BOUNTIES}/{bounty.pk}', {'status': 'open'}, format='json')
    assert response.status_code == 400
    bounty.refresh_from_db()
    assert bounty.status == BountyStatus.DRAFT


def test_only_the_creator_edits_and_only_drafts(creator, creator_wallet, outsider):
    bounty = make_draft(creator)

    assert client_for(outsider).patch(f'{BOUNTIES}/{bounty.pk}', {'title': 'Mine'}, format='json').status_code == 404
    response = client_for(creator).patch(f'{BOUNTIES}/{bounty.pk}', {'title': 'Better title'}, format='json')
    assert response.status_code == 200
    assert response.data['title'] == 'Better title'

    services.publish(bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=1)
    response = client_for(creator).patch(f'{BOUNTIES}/{bounty.pk}', {'reward': 1}, format='json')
    assert response.status_code == 409
    bounty.refresh_from_db()
    assert bounty.reward == 250


@pytest.mark.parametrize(
    'method, path',
    [
        ('post', ''),
        ('patch', '/{id}'),
        ('post', '/{id}/publish'),
        ('post', '/{id}/cancel'),
        ('post', '/{id}/apply'),
        ('post', '/{id}/submit'),
        ('post', '/{id}/approve'),
        ('post', '/{id}/dispute'),
        ('get', '/{id}/applications'),
        ('get', '/{id}/events'),
    ],
)
def test_guests_cannot_act(creator, creator_wallet, method, path):
    bounty = make_open(creator)

    response = getattr(client_for(), method)(BOUNTIES + path.format(id=bounty.pk), {}, format='json')

    assert response.status_code == 401


@pytest.mark.parametrize('path', ['/api/marketplace/my-bounties', '/api/marketplace/my-summary'])
def test_dashboards_require_authentication(db, path):
    assert client_for().get(path).status_code == 401


# Visibility and privacy


def test_guests_browse_published_bounties_but_not_drafts(creator, creator_wallet):
    published = make_open(creator)
    draft = make_draft(creator, title='Secret draft')

    listing = client_for().get(BOUNTIES)
    assert [item['id'] for item in listing.data['results']] == [published.pk]
    assert client_for().get(f'{BOUNTIES}/{draft.pk}').status_code == 404
    detail = client_for().get(f'{BOUNTIES}/{published.pk}')
    assert detail.status_code == 200
    assert detail.data['permitted_actions'] == ['apply']
    assert detail.data['submissions'] == []
    assert detail.data['dispute'] is None
    assert 'request_id' not in detail.data
    assert client_for(creator).get(f'{BOUNTIES}/{draft.pk}').status_code == 200


def test_applications_are_private_to_the_applicant_creator_and_staff(creator, creator_wallet, developer, outsider):
    bounty = make_open(creator)
    application = make_application(bounty, developer, proposal='My private plan')
    url = f'{BOUNTIES}/{bounty.pk}/applications'

    assert [item['id'] for item in client_for(creator).get(url).data['results']] == [application.pk]
    assert [item['id'] for item in client_for(developer).get(url).data['results']] == [application.pk]
    assert client_for(outsider).get(url).data['results'] == []
    assert client_for(make_user('admin', is_staff=True)).get(url).data['count'] == 1
    detail = client_for(outsider).get(f'{BOUNTIES}/{bounty.pk}')
    assert 'My private plan' not in str(detail.data)
    assert detail.data['application_count'] == 1


def test_outsiders_cannot_decide_or_withdraw_applications(creator, creator_wallet, developer, outsider):
    bounty = make_open(creator)
    application = make_application(bounty, developer)
    url = f'{BOUNTIES}/{bounty.pk}/applications/{application.pk}'

    assert client_for(outsider).post(f'{url}/accept', action(expected_version=bounty.version)).status_code == 404
    assert client_for(outsider).post(f'{url}/withdraw').status_code == 404
    assert client_for(developer).post(f'{url}/accept', action(expected_version=bounty.version)).status_code == 403
    assert client_for(developer).post(f'{url}/reject').status_code == 403
    application.refresh_from_db()
    assert application.status == 'pending'


def test_submissions_and_history_are_private(creator, creator_wallet, developer, outsider):
    bounty = make_submitted(creator, developer)

    for user in (creator, developer):
        detail = client_for(user).get(f'{BOUNTIES}/{bounty.pk}').data
        assert len(detail['submissions']) == 1
        assert client_for(user).get(f'{BOUNTIES}/{bounty.pk}/events').status_code == 200
    assert client_for(outsider).get(f'{BOUNTIES}/{bounty.pk}').data['submissions'] == []
    assert client_for(outsider).get(f'{BOUNTIES}/{bounty.pk}/events').status_code == 403


# Applications


def test_applying(creator, creator_wallet, developer):
    bounty = make_open(creator)
    data = action(proposal='Plan', experience='Years', links=['https://github.com/dmitry'], estimated_days=4)

    response = client_for(developer).post(f'{BOUNTIES}/{bounty.pk}/apply', data, format='json')
    retry = client_for(developer).post(f'{BOUNTIES}/{bounty.pk}/apply', data, format='json')
    duplicate = client_for(developer).post(f'{BOUNTIES}/{bounty.pk}/apply', {**data, 'request_id': str(uuid.uuid4())})

    assert response.status_code == 201, response.data
    assert retry.data['id'] == response.data['id']
    assert duplicate.status_code == 400
    assert duplicate.data[0]['code'] == 'duplicate_application'
    assert BountyApplication.objects.count() == 1
    detail = client_for(developer).get(f'{BOUNTIES}/{bounty.pk}').data
    assert detail['viewer_application']['id'] == response.data['id']
    assert detail['permitted_actions'] == ['withdraw_application']


def test_creators_cannot_apply_to_their_own_bounty(creator, creator_wallet):
    bounty = make_open(creator)

    response = client_for(creator).post(
        f'{BOUNTIES}/{bounty.pk}/apply', action(proposal='Me', estimated_days=1), format='json'
    )

    assert response.status_code == 403
    assert not BountyApplication.objects.exists()


@pytest.mark.parametrize('stage', ['draft', 'assigned', 'past_deadline'])
def test_only_open_bounties_take_applications(creator, creator_wallet, developer, outsider, stage):
    if stage == 'draft':
        bounty = make_draft(creator)
        expected = 404  # drafts are invisible to others
    elif stage == 'assigned':
        bounty = make_assigned(creator, developer)
        expected = 409
    else:
        bounty = make_open(creator)
        Bounty.objects.filter(pk=bounty.pk).update(application_deadline=timezone.now() - timedelta(minutes=1))
        expected = 409

    response = client_for(outsider).post(
        f'{BOUNTIES}/{bounty.pk}/apply', action(proposal='Me', estimated_days=1), format='json'
    )

    assert response.status_code == expected


def test_application_links_must_be_https(creator, creator_wallet, developer):
    bounty = make_open(creator)
    for links in (['javascript:alert(1)'], ['http://example.com'], ['https://a.example'] * 4):
        response = client_for(developer).post(
            f'{BOUNTIES}/{bounty.pk}/apply', action(proposal='Me', estimated_days=1, links=links), format='json'
        )
        assert response.status_code == 400, links


def test_unauthorized_submission_attempts(creator, creator_wallet, developer, outsider):
    bounty = make_assigned(creator, developer)
    data = action(expected_version=bounty.version, **submission_data())

    for user in (creator, outsider):
        assert client_for(user).post(f'{BOUNTIES}/{bounty.pk}/submit', data, format='json').status_code == 403
    # The developer cannot be forged through the payload
    forged = client_for(outsider).post(f'{BOUNTIES}/{bounty.pk}/submit', {**data, 'developer': developer.pk})
    assert forged.status_code == 400
    response = client_for(developer).post(
        f'{BOUNTIES}/{bounty.pk}/submit', {**data, 'pull_request_url': 'https://github.com/a/b/issues/1'}, format='json'
    )
    assert response.status_code == 400
    assert 'pull_request_url' in response.data


def test_stale_versions_are_conflicts(creator, creator_wallet, developer):
    bounty = make_submitted(creator, developer)

    response = client_for(creator).post(
        f'{BOUNTIES}/{bounty.pk}/approve', action(expected_version=bounty.version - 1), format='json'
    )

    assert response.status_code == 409
    assert response.data['code'] == 'stale_version'


# Listing


def test_filtering_and_sorting(creator, creator_wallet, developer):
    react = make_open(creator, title='React task', reward=100, category='frontend', skills=['react'])
    django = make_open(
        creator, title='Django task', reward=300, category='backend', skills=['django', 'python'], difficulty='expert'
    )
    make_assigned(creator, developer, title='Taken', reward=50)
    make_draft(creator, title='Draft task')

    def ids(**params):
        response = client_for().get(BOUNTIES, params)
        assert response.status_code == 200, response.data
        return [item['id'] for item in response.data['results']]

    assert set(ids()) == {react.pk, django.pk}
    assert ids(category='backend') == [django.pk]
    assert ids(category='backend,frontend,bogus', ordering='reward') == [react.pk, django.pk]
    assert ids(skill='Python,django') == [django.pk]
    assert ids(skill='python,react') == []
    assert ids(search='react') == [react.pk]
    assert ids(reward_min=150) == [django.pk]
    assert ids(reward_max=150) == [react.pk]
    assert ids(difficulty='expert') == [django.pk]
    assert ids(ordering='-reward') == [django.pk, react.pk]
    assert ids(status='in_progress') != []
    assert ids(status='draft') == []
    assert ids(creator=creator.pk, ordering='application_deadline') != []
    assert client_for().get(BOUNTIES, {'reward_min': 'lots'}).status_code == 400


def test_pagination_is_bounded(creator, creator_wallet):
    for index in range(3):
        make_open(creator, reward=10 + index)

    response = client_for().get(BOUNTIES, {'page_size': 2})
    assert response.data['count'] == 3
    assert len(response.data['results']) == 2
    assert response.data['next']
    huge = client_for(creator).get(BOUNTIES, {'page_size': 10_000})
    assert len(huge.data['results']) == 3  # capped at 50 by the paginator


def test_list_query_count_does_not_grow_with_results(creator, creator_wallet, developer, django_assert_max_num_queries):
    for index in range(5):
        bounty = make_open(creator, reward=10 + index)
        make_application(bounty, developer)
    client = client_for()

    # The count, the page, and the savepoint pair of the request transaction
    with django_assert_max_num_queries(4):
        response = client.get(BOUNTIES)
    assert len(response.data['results']) == 5


def test_detail_query_count_is_bounded(creator, creator_wallet, developer, django_assert_max_num_queries):
    bounty = make_submitted(creator, developer)
    for _ in range(3):
        services.request_revision(
            bounty_id=bounty.pk, actor=creator, request_id=uuid.uuid4(), expected_version=bounty.version, feedback='x'
        )
        bounty = services.submit_work(
            bounty_id=bounty.pk,
            actor=developer,
            request_id=uuid.uuid4(),
            expected_version=bounty.version + 1,
            data=submission_data(),
        )
    client = client_for(creator)

    with django_assert_max_num_queries(6):
        response = client.get(f'{BOUNTIES}/{bounty.pk}')
    assert len(response.data['submissions']) == 4


# Dashboards and reputation


def test_dashboards(creator, creator_wallet, developer, developer_wallet):
    completed = make_submitted(creator, developer, reward=200)
    services.approve(bounty_id=completed.pk, actor=creator, request_id=uuid.uuid4(), expected_version=completed.version)
    open_bounty = make_open(creator, reward=300)
    make_draft(creator)
    make_application(open_bounty, developer)

    summary = client_for(creator).get('/api/marketplace/my-summary').data
    assert summary['created']['counts'] == {'completed': 1, 'open': 1, 'draft': 1}
    assert summary['created']['outstanding_escrow'] == 300
    assert summary['created']['total_funded'] == 500

    developer_summary = client_for(developer).get('/api/marketplace/my-summary').data
    assert developer_summary['work'] == {'completed': 1, 'counts': {'completed': 1}, 'total_earned': 200}
    assert developer_summary['applications'] == {'accepted': 1, 'pending': 1}

    assert client_for(creator).get('/api/marketplace/my-bounties', {'status': 'draft'}).data['count'] == 1
    assert client_for(developer).get('/api/marketplace/my-work').data['count'] == 1
    applications = client_for(developer).get('/api/marketplace/my-applications', {'status': 'pending'}).data
    assert applications['results'][0]['bounty']['id'] == open_bounty.pk
    earnings = client_for(developer).get('/api/marketplace/my-earnings').data
    assert earnings['results'][0]['amount'] == 200
    assert earnings['results'][0]['bounty'] == {'id': completed.pk, 'title': completed.title}

    record = client_for().get(f'/api/marketplace/contributors/{developer.pk}').data
    assert record['bounties_completed'] == 1
    assert record['total_earned'] == 200
    assert record['recent_contributions'][0]['bounty']['id'] == completed.pk
    creator_record = client_for().get(f'/api/marketplace/contributors/{creator.pk}').data
    assert (creator_record['bounties_funded'], creator_record['bounties_paid_out']) == (2, 1)
    assert client_for().get('/api/marketplace/contributors/999999').status_code == 404
