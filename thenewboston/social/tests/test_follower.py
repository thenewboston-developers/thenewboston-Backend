from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from model_bakery import baker
from rest_framework import status

from thenewboston.notifications.models import Notification
from thenewboston.social.models import Follower

User = get_user_model()


@pytest.mark.django_db
class TestFollowerViewSet:
    def test_unauthenticated_user_cannot_create_follower(self, api_client):
        """Test that unauthenticated users cannot follow others."""
        user_to_follow = baker.make(User)

        response = api_client.post('/api/followers', {'following': user_to_follow.id})
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_authenticated_user_can_follow_another_user(self, authenticated_api_client):
        """Test successful follow and notification creation."""
        user_to_follow = baker.make(User)

        initial_notification_count = Notification.objects.count()

        response = authenticated_api_client.post('/api/followers', {'following': user_to_follow.id})

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data['follower']['id'] == authenticated_api_client.forced_user.id
        assert response.data['following']['id'] == user_to_follow.id

        # Verify follower relationship was created
        assert Follower.objects.filter(follower=authenticated_api_client.forced_user, following=user_to_follow).exists()

        # Verify notification was created for the followed user
        assert Notification.objects.count() == initial_notification_count + 1
        notification = Notification.objects.latest('created_date')
        assert notification.owner == user_to_follow
        assert notification.payload['notification_type'] == 'PROFILE_FOLLOW'
        assert notification.payload['follower']['id'] == authenticated_api_client.forced_user.id

    def test_user_cannot_follow_themselves(self, authenticated_api_client):
        """Test that users cannot follow themselves."""
        user = authenticated_api_client.forced_user

        response = authenticated_api_client.post('/api/followers', {'following': user.id})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert 'You cannot follow yourself' in str(response.data)

        # Verify no follower relationship was created
        assert not Follower.objects.filter(follower=user, following=user).exists()

        # Verify no notification was created
        assert Notification.objects.filter(owner=user).count() == 0

    def test_user_cannot_follow_same_user_twice(self, authenticated_api_client):
        """Test that duplicate follow relationships are prevented."""
        user_to_follow = baker.make(User)

        # First follow - should succeed
        response1 = authenticated_api_client.post('/api/followers', {'following': user_to_follow.id})
        assert response1.status_code == status.HTTP_201_CREATED

        # Second follow attempt - should fail
        response2 = authenticated_api_client.post('/api/followers', {'following': user_to_follow.id})
        assert response2.status_code == status.HTTP_400_BAD_REQUEST
        assert 'This relationship already exists' in str(response2.data)

        # Verify only one relationship exists
        assert (
            Follower.objects.filter(follower=authenticated_api_client.forced_user, following=user_to_follow).count()
            == 1
        )

        # Verify only one notification was created
        assert Notification.objects.filter(owner=user_to_follow).count() == 1

    def test_user_can_unfollow(self, authenticated_api_client):
        """Test that users can unfollow others."""
        user_to_follow = baker.make(User)

        # Create follow relationship
        Follower.objects.create(follower=authenticated_api_client.forced_user, following=user_to_follow)

        # Unfollow
        response = authenticated_api_client.delete(f'/api/followers/{user_to_follow.id}')

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not Follower.objects.filter(
            follower=authenticated_api_client.forced_user, following=user_to_follow
        ).exists()

    def test_user_can_follow_multiple_users(self, authenticated_api_client):
        """Test that a user can follow multiple different users."""
        user1 = baker.make(User)
        user2 = baker.make(User)

        # Follow user1
        response1 = authenticated_api_client.post('/api/followers', {'following': user1.id})
        assert response1.status_code == status.HTTP_201_CREATED

        # Follow user2
        response2 = authenticated_api_client.post('/api/followers', {'following': user2.id})
        assert response2.status_code == status.HTTP_201_CREATED

        # Verify both relationships exist
        assert Follower.objects.filter(follower=authenticated_api_client.forced_user).count() == 2
        assert Follower.objects.filter(follower=authenticated_api_client.forced_user, following=user1).exists()
        assert Follower.objects.filter(follower=authenticated_api_client.forced_user, following=user2).exists()

        # Verify notifications were created for both users
        assert Notification.objects.filter(owner=user1).count() == 1
        assert Notification.objects.filter(owner=user2).count() == 1

    def test_multiple_users_can_follow_same_user(self, api_client):
        """Test that multiple users can follow the same user."""
        user1 = baker.make(User)
        user2 = baker.make(User)
        target_user = baker.make(User)

        # User1 follows target_user
        api_client.force_authenticate(user=user1)
        response1 = api_client.post('/api/followers', {'following': target_user.id})
        assert response1.status_code == status.HTTP_201_CREATED

        # User2 follows target_user
        api_client.force_authenticate(user=user2)
        response2 = api_client.post('/api/followers', {'following': target_user.id})
        assert response2.status_code == status.HTTP_201_CREATED

        # Verify both relationships exist
        assert Follower.objects.filter(following=target_user).count() == 2

        # Verify target_user received notifications from both followers
        notifications = Notification.objects.filter(owner=target_user).order_by('created_date')
        assert notifications.count() == 2
        assert notifications[0].payload['follower']['id'] == user1.id
        assert notifications[1].payload['follower']['id'] == user2.id

    def test_list_followers(self, api_client):
        """Test listing followers with self_following field."""
        user1 = baker.make(User)
        user2 = baker.make(User)
        user3 = baker.make(User)

        # user2 and user3 follow user1
        Follower.objects.create(follower=user2, following=user1)
        Follower.objects.create(follower=user3, following=user1)

        # user2 also follows user3
        Follower.objects.create(follower=user2, following=user3)

        # Request as user2
        api_client.force_authenticate(user=user2)
        response = api_client.get(f'/api/followers?following={user1.id}')

        assert response.status_code == status.HTTP_200_OK
        results = response.data['results']
        assert len(results) == 2

        # Check self_following field
        for result in results:
            if result['follower']['id'] == user3.id:
                # user2 follows user3
                assert result['self_following'] is True
            elif result['follower']['id'] == user2.id:
                # user2 looking at themselves
                assert result['self_following'] is False

    def test_follower_notification_payload_structure(self, authenticated_api_client):
        """Test that notification payload has correct structure."""
        user_to_follow = baker.make(User)

        response = authenticated_api_client.post('/api/followers', {'following': user_to_follow.id})
        assert response.status_code == status.HTTP_201_CREATED

        notification = Notification.objects.get(owner=user_to_follow)

        # Verify payload structure
        assert 'notification_type' in notification.payload
        assert 'follower' in notification.payload
        assert notification.payload['notification_type'] == 'PROFILE_FOLLOW'

        # Verify follower data includes essential fields
        follower_data = notification.payload['follower']
        assert 'id' in follower_data
        assert 'username' in follower_data
        assert follower_data['id'] == authenticated_api_client.forced_user.id
        assert follower_data['username'] == authenticated_api_client.forced_user.username

    def test_follow_nonexistent_user(self, authenticated_api_client):
        """Test that following a non-existent user fails gracefully."""
        response = authenticated_api_client.post('/api/followers', {'following': 99999})

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_notification_not_created_for_invalid_follow(self, authenticated_api_client):
        """Test that notifications are not created when follow validation fails."""
        user = authenticated_api_client.forced_user
        initial_notification_count = Notification.objects.count()

        # Try to follow self (should fail)
        response = authenticated_api_client.post('/api/followers', {'following': user.id})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

        # Verify no notification was created
        assert Notification.objects.count() == initial_notification_count

    def test_follower_and_following_user_details_in_response(self, authenticated_api_client):
        """Test that the API response includes full user details for follower and following."""
        user_to_follow = baker.make(User, username='target_user')

        response = authenticated_api_client.post('/api/followers', {'following': user_to_follow.id})

        assert response.status_code == status.HTTP_201_CREATED

        # Check follower details in response
        assert 'follower' in response.data
        assert response.data['follower']['id'] == authenticated_api_client.forced_user.id
        assert response.data['follower']['username'] == authenticated_api_client.forced_user.username

        # Check following details in response
        assert 'following' in response.data
        assert response.data['following']['id'] == user_to_follow.id
        assert response.data['following']['username'] == 'target_user'

    def test_list_is_ordered_newest_first(self, api_client):
        profile = baker.make(User)
        now = timezone.now()
        followers = [
            baker.make(Follower, following=profile, created_date=now - timedelta(days=days)) for days in (5, 1, 30, 12)
        ]
        # Rows of the same moment keep a fixed order as well, so pages never overlap
        followers += [baker.make(Follower, following=profile, created_date=now - timedelta(days=40)) for _ in range(2)]

        response = api_client.get(f'/api/followers?following={profile.id}')

        assert response.status_code == status.HTTP_200_OK
        expected = [followers[index].id for index in (1, 0, 3, 2, 5, 4)]
        assert [row['id'] for row in response.data['results']] == expected

        first_page = api_client.get(f'/api/followers?following={profile.id}&page_size=4')
        second_page = api_client.get(f'/api/followers?following={profile.id}&page_size=4&page=2')
        assert [row['id'] for row in first_page.data['results'] + second_page.data['results']] == expected

    def test_list_reports_how_the_reader_stands_to_both_members(self, api_client):
        reader = baker.make(User)
        profile = baker.make(User)
        mutual = baker.make(User)
        admirer = baker.make(User)
        idol = baker.make(User)
        stranger = baker.make(User)

        # The members on the profile, as followers and as followed members
        for user in (reader, mutual, admirer, idol, stranger):
            Follower.objects.create(follower=user, following=profile)
            Follower.objects.create(follower=profile, following=user)

        # What the reader has to do with them
        Follower.objects.create(follower=reader, following=mutual)
        Follower.objects.create(follower=mutual, following=reader)
        Follower.objects.create(follower=admirer, following=reader)
        Follower.objects.create(follower=reader, following=idol)

        api_client.force_authenticate(user=reader)

        response = api_client.get(f'/api/followers?following={profile.id}')
        assert response.status_code == status.HTTP_200_OK
        followers = {row['follower']['id']: row for row in response.data['results']}
        assert {
            user_id: (row['self_following'], row['follower_follows_self']) for user_id, row in followers.items()
        } == {
            admirer.id: (False, True),
            idol.id: (True, False),
            mutual.id: (True, True),
            reader.id: (False, False),
            stranger.id: (False, False),
        }
        # The other member of these rows is the profile, which the reader follows and which follows the reader
        assert all(row['self_follows_following'] and row['following_follows_self'] for row in followers.values())

        response = api_client.get(f'/api/followers?follower={profile.id}')
        assert response.status_code == status.HTTP_200_OK
        following = {row['following']['id']: row for row in response.data['results']}
        assert {
            user_id: (row['self_follows_following'], row['following_follows_self'])
            for user_id, row in following.items()
        } == {
            admirer.id: (False, True),
            idol.id: (True, False),
            mutual.id: (True, True),
            reader.id: (False, False),
            stranger.id: (False, False),
        }

    def test_list_reports_no_relationships_to_a_visitor(self, api_client):
        profile = baker.make(User)
        Follower.objects.create(follower=baker.make(User), following=profile)

        response = api_client.get(f'/api/followers?following={profile.id}')

        assert response.status_code == status.HTTP_200_OK
        (row,) = response.data['results']
        assert not any(
            row[name]
            for name in ('follower_follows_self', 'following_follows_self', 'self_following', 'self_follows_following')
        )

    def test_list_is_searched_by_username(self, api_client):
        profile = baker.make(User, username='moonwalker')
        moana = baker.make(User, username='Moana')
        simon = baker.make(User, username='simon')
        dmitry = baker.make(User, username='dmitry')
        for user in (moana, simon, dmitry):
            Follower.objects.create(follower=user, following=profile)
            Follower.objects.create(follower=profile, following=user)

        def read_usernames(query, member):
            response = api_client.get(f'/api/followers?{query}')
            assert response.status_code == status.HTTP_200_OK
            assert response.data['count'] == len(response.data['results'])
            return {row[member]['username'] for row in response.data['results']}

        # Any part of the username, whatever its case. The profile itself ("moonwalker") is not what is searched
        followers = f'following={profile.id}&follower_username'
        assert read_usernames(f'{followers}=MO', 'follower') == {'Moana', 'simon'}
        assert read_usernames(f'{followers}=dmi', 'follower') == {'dmitry'}
        assert read_usernames(f'{followers}=walker', 'follower') == set()

        following = f'follower={profile.id}&following_username'
        assert read_usernames(f'{following}=mo', 'following') == {'Moana', 'simon'}
        assert read_usernames(f'{following}=walker', 'following') == set()

    def test_follow_response_reports_relationships(self, authenticated_api_client):
        user = authenticated_api_client.forced_user
        fan = baker.make(User)
        Follower.objects.create(follower=fan, following=user)

        response = authenticated_api_client.post('/api/followers', {'following': fan.id})

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data['self_follows_following'] is True
        assert response.data['following_follows_self'] is True
        assert response.data['self_following'] is False
        assert response.data['follower_follows_self'] is False
