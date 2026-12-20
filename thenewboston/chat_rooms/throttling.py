from rest_framework.throttling import UserRateThrottle


class RoomCreationThrottle(UserRateThrottle):
    rate = '20/day'
    scope = 'chat_room_create'


class RoomImageThrottle(UserRateThrottle):
    rate = '120/hour'
    scope = 'chat_room_image'


class RoomMembershipThrottle(UserRateThrottle):
    rate = '30/hour'
    scope = 'chat_room_membership'


class RoomMessageThrottle(UserRateThrottle):
    rate = '60/minute'
    scope = 'chat_room_message'


class RoomModerationThrottle(UserRateThrottle):
    rate = '120/hour'
    scope = 'chat_room_moderation'


class RoomReportThrottle(UserRateThrottle):
    rate = '30/hour'
    scope = 'chat_room_report'
