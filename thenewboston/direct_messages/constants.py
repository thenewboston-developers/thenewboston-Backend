from datetime import timedelta

# Long enough for a letter, short enough to keep a page of messages small
MESSAGE_MAX_LENGTH = 4000

MESSAGES_PAGE_SIZE = 40
MESSAGES_MAX_PAGE_SIZE = 100

# How many members someone can write to for the first time within the period. Nobody who talks to people they know
# gets near it, while an account made to advertise to everyone does at once.
NEW_CONVERSATION_LIMIT = 20
NEW_CONVERSATION_PERIOD = timedelta(days=1)
