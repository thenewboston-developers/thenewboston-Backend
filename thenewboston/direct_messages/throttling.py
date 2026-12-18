from rest_framework.throttling import UserRateThrottle


class DirectMessageSendThrottle(UserRateThrottle):
    """A person does not write a message a second for a whole minute. A script that floods someone does."""

    rate = '60/minute'
    scope = 'direct_message_send'
