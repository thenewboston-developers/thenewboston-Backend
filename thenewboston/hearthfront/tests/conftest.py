"""Keep game tests independent from the deployment's password-hashing cost."""

import pytest
from django.test import override_settings


@pytest.fixture(autouse=True)
def fast_password_hashing():
    with override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher']):
        yield
