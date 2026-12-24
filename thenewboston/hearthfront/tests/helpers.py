"""Create site users for game behavior tests without a second authentication system."""

from django.contrib.auth import get_user_model
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from thenewboston.hearthfront import services


def create_player(username, password=None):
    user = get_user_model().objects.create_user(username=username, password=password)
    return services.ensure_player(user)


def jwt_client(user, *, enforce_csrf_checks=False):
    client = APIClient(enforce_csrf_checks=enforce_csrf_checks)
    client.credentials(HTTP_AUTHORIZATION=f'Bearer {AccessToken.for_user(user)}')
    return client
