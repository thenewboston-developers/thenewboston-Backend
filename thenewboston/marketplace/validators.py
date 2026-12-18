"""Validation of the links and tags members attach to bounties. Links are stored and shown, never fetched."""

import re
from urllib.parse import urlsplit

from django.core.validators import URLValidator
from rest_framework.exceptions import ValidationError

from .constants import SKILL_MAX_LENGTH, URL_MAX_LENGTH

GITHUB_REPOSITORY = re.compile(r'^https://github\.com/[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}/?$')
GITHUB_ISSUE = re.compile(r'^https://github\.com/[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}/issues/[1-9][0-9]{0,9}/?$')
GITHUB_PULL_REQUEST = re.compile(
    r'^https://github\.com/[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}/pull/[1-9][0-9]{0,9}/?$'
)
SKILL = re.compile(rf'^[a-z0-9][a-z0-9+#./ -]{{0,{SKILL_MAX_LENGTH - 1}}}$')

_https_validator = URLValidator(schemes=['https'])


def validate_https_url(value):
    """A plain https link: no credentials, no other scheme, nothing a browser could run."""
    if len(value) > URL_MAX_LENGTH:
        raise ValidationError(f'Links can be up to {URL_MAX_LENGTH} characters long.')
    try:
        _https_validator(value)
    except Exception as error:
        raise ValidationError('Enter a valid https:// link.') from error
    parts = urlsplit(value)
    if parts.username or parts.password or '@' in parts.netloc:
        raise ValidationError('Links cannot contain credentials.')
    return value


def _github(pattern, message):
    def validate(value):
        if not value:
            return value
        validate_https_url(value)
        if not pattern.match(value):
            raise ValidationError(message)
        return value

    return validate


validate_repository_url = _github(
    GITHUB_REPOSITORY, 'Enter a GitHub repository link, like https://github.com/owner/repo.'
)
validate_issue_url = _github(GITHUB_ISSUE, 'Enter a GitHub issue link, like https://github.com/owner/repo/issues/1.')
validate_pull_request_url = _github(
    GITHUB_PULL_REQUEST, 'Enter a GitHub pull request link, like https://github.com/owner/repo/pull/1.'
)


def normalize_skill(value):
    skill = ' '.join(value.split()).lower()
    if not SKILL.match(skill):
        raise ValidationError(
            f'Skills are up to {SKILL_MAX_LENGTH} letters, digits, spaces or + # . / - characters, like "django".'
        )
    return skill
