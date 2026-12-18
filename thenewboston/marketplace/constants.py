from datetime import timedelta

# Rewards are whole TNB, the same unit wallets use. The cap matches game stakes and fund contributions and keeps every
# total well inside the largest integer the frontend can represent exactly.
MAX_REWARD = 1_000_000_000

TITLE_MAX_LENGTH = 120
DESCRIPTION_MAX_LENGTH = 20_000
ACCEPTANCE_CRITERIA_MAX_LENGTH = 10_000
INSTRUCTIONS_MAX_LENGTH = 5_000
PROPOSAL_MAX_LENGTH = 5_000
EXPERIENCE_MAX_LENGTH = 3_000
SUMMARY_MAX_LENGTH = 10_000
NOTES_MAX_LENGTH = 5_000
REASON_MAX_LENGTH = 5_000
URL_MAX_LENGTH = 300

MAX_SKILLS = 10
SKILL_MAX_LENGTH = 32
MAX_APPLICATION_LINKS = 3
MAX_DELIVERABLE_LINKS = 5

MIN_APPLICATION_WINDOW = timedelta(hours=1)
MAX_APPLICATION_WINDOW = timedelta(days=90)
MIN_WORK_DURATION_DAYS = 1
MAX_WORK_DURATION_DAYS = 180
MAX_ESTIMATED_DAYS = 365

# After applications close the creator has this long to choose a developer before the bounty expires and is refunded
SELECTION_PERIOD = timedelta(days=7)
# Work that waits this long for the creator's review goes to staff instead of being paid or refunded automatically
REVIEW_PERIOD = timedelta(days=14)
# Assigned work this far past its deadline goes to staff, who decide whether to pay or refund
OVERDUE_WORK_GRACE = timedelta(days=7)
# After this many revision requests the creator must approve the work or open a dispute
MAX_REVISION_REQUESTS = 5

# Limits that keep one member from flooding the marketplace or the database
MAX_DRAFTS_PER_CREATOR = 25
MAX_PENDING_APPLICATIONS_PER_APPLICANT = 25

# Bounties the periodic sweep handles in one run. Each one is processed in its own transaction.
SWEEP_BATCH_SIZE = 100
