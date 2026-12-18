from rest_framework import serializers

from thenewboston.users.models import User

from .constants import (
    ACCEPTANCE_CRITERIA_MAX_LENGTH,
    DESCRIPTION_MAX_LENGTH,
    EXPERIENCE_MAX_LENGTH,
    INSTRUCTIONS_MAX_LENGTH,
    MAX_APPLICATION_LINKS,
    MAX_DELIVERABLE_LINKS,
    MAX_ESTIMATED_DAYS,
    MAX_REWARD,
    MAX_SKILLS,
    MAX_WORK_DURATION_DAYS,
    MIN_WORK_DURATION_DAYS,
    NOTES_MAX_LENGTH,
    PROPOSAL_MAX_LENGTH,
    REASON_MAX_LENGTH,
    SUMMARY_MAX_LENGTH,
    TITLE_MAX_LENGTH,
    URL_MAX_LENGTH,
)
from .models import (
    Bounty,
    BountyApplication,
    BountyCategory,
    BountyDifficulty,
    BountyDispute,
    BountyEscrow,
    BountyEvent,
    BountyLedgerEntry,
    BountySubmission,
)
from .services import permitted_actions
from .validators import (
    normalize_skill,
    validate_https_url,
    validate_issue_url,
    validate_pull_request_url,
    validate_repository_url,
)


class StrictSerializer(serializers.Serializer):
    """Rejects fields it does not know, so a typo or a protected field such as `status` is never silently ignored."""

    def validate(self, attrs):
        if unknown := set(self.initial_data) - set(self.fields):
            raise serializers.ValidationError(f'Unknown field(s): {", ".join(sorted(unknown))}')
        return attrs


def _text(max_length, **kwargs):
    return serializers.CharField(max_length=max_length, **kwargs)


def _optional_text(max_length):
    return serializers.CharField(max_length=max_length, required=False, allow_blank=True, default='')


def _links(max_items):
    return serializers.ListField(
        child=serializers.CharField(max_length=URL_MAX_LENGTH, validators=[validate_https_url]),
        max_length=max_items,
        required=False,
        default=list,
    )


# Input


class BountyDraftSerializer(StrictSerializer):
    title = _text(TITLE_MAX_LENGTH)
    description = _text(DESCRIPTION_MAX_LENGTH)
    acceptance_criteria = _text(ACCEPTANCE_CRITERIA_MAX_LENGTH)
    additional_instructions = _optional_text(INSTRUCTIONS_MAX_LENGTH)
    category = serializers.ChoiceField(choices=BountyCategory.choices)
    difficulty = serializers.ChoiceField(choices=BountyDifficulty.choices)
    skills = serializers.ListField(
        child=serializers.CharField(max_length=64), max_length=MAX_SKILLS, required=False, default=list
    )
    repository_url = serializers.CharField(
        max_length=URL_MAX_LENGTH, required=False, allow_blank=True, default='', validators=[validate_repository_url]
    )
    issue_url = serializers.CharField(
        max_length=URL_MAX_LENGTH, required=False, allow_blank=True, default='', validators=[validate_issue_url]
    )
    reward = serializers.IntegerField(min_value=1, max_value=MAX_REWARD)
    application_deadline = serializers.DateTimeField()
    work_duration_days = serializers.IntegerField(min_value=MIN_WORK_DURATION_DAYS, max_value=MAX_WORK_DURATION_DAYS)

    @staticmethod
    def validate_skills(value):
        skills = []
        for skill in map(normalize_skill, value):
            if skill not in skills:
                skills.append(skill)
        return skills


class BountyCreateSerializer(BountyDraftSerializer):
    request_id = serializers.UUIDField()


class ActionSerializer(StrictSerializer):
    request_id = serializers.UUIDField()
    expected_version = serializers.IntegerField(min_value=1)


class ReasonActionSerializer(ActionSerializer):
    reason = _optional_text(REASON_MAX_LENGTH)


class DisputeOpenSerializer(ActionSerializer):
    reason = _text(REASON_MAX_LENGTH)


class RevisionSerializer(ActionSerializer):
    feedback = _text(REASON_MAX_LENGTH)


class SubmissionCreateSerializer(ActionSerializer):
    summary = _text(SUMMARY_MAX_LENGTH)
    pull_request_url = serializers.CharField(max_length=URL_MAX_LENGTH, validators=[validate_pull_request_url])
    deliverable_urls = _links(MAX_DELIVERABLE_LINKS)
    testing_notes = _optional_text(NOTES_MAX_LENGTH)
    instructions = _optional_text(NOTES_MAX_LENGTH)


class ApplicationCreateSerializer(StrictSerializer):
    request_id = serializers.UUIDField()
    proposal = _text(PROPOSAL_MAX_LENGTH)
    experience = _optional_text(EXPERIENCE_MAX_LENGTH)
    links = _links(MAX_APPLICATION_LINKS)
    estimated_days = serializers.IntegerField(min_value=1, max_value=MAX_ESTIMATED_DAYS)


class BountyListQuerySerializer(serializers.Serializer):
    reward_min = serializers.IntegerField(min_value=0, max_value=MAX_REWARD, required=False)
    reward_max = serializers.IntegerField(min_value=0, max_value=MAX_REWARD, required=False)


# Output


class MarketplaceUserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ('id', 'username', 'avatar')


class EscrowSerializer(serializers.ModelSerializer):
    funded_at = serializers.DateTimeField(source='created_date')
    outstanding_amount = serializers.IntegerField()
    settled_at = serializers.SerializerMethodField()

    class Meta:
        model = BountyEscrow
        fields = ('amount', 'funded_at', 'outstanding_amount', 'settled_at', 'status')

    @staticmethod
    def get_settled_at(obj):
        # An escrow row is written when it is funded and once more when it is settled
        return None if obj.outstanding_amount else serializers.DateTimeField().to_representation(obj.modified_date)


class BountyListSerializer(serializers.ModelSerializer):
    application_count = serializers.IntegerField(read_only=True)
    creator = MarketplaceUserSerializer()
    description_preview = serializers.CharField(read_only=True)
    developer = MarketplaceUserSerializer(allow_null=True)
    escrow = serializers.SerializerMethodField()

    class Meta:
        model = Bounty
        fields = (
            'application_count',
            'application_deadline',
            'category',
            'closed_at',
            'created_date',
            'creator',
            'description_preview',
            'developer',
            'difficulty',
            'escrow',
            'id',
            'published_at',
            'reward',
            'skills',
            'status',
            'title',
            'work_deadline',
            'work_duration_days',
        )

    def get_escrow(self, obj):
        try:
            escrow = obj.escrow
        except BountyEscrow.DoesNotExist:
            return None
        return EscrowSerializer(escrow, context=self.context).data


class ApplicationSerializer(serializers.ModelSerializer):
    applicant = MarketplaceUserSerializer()

    class Meta:
        model = BountyApplication
        fields = (
            'applicant',
            'bounty',
            'created_date',
            'decided_at',
            'estimated_days',
            'experience',
            'id',
            'links',
            'proposal',
            'status',
        )


class SubmissionSerializer(serializers.ModelSerializer):
    developer = MarketplaceUserSerializer()

    class Meta:
        model = BountySubmission
        fields = (
            'created_date',
            'deliverable_urls',
            'developer',
            'id',
            'instructions',
            'number',
            'pull_request_url',
            'revision_feedback',
            'revision_requested_at',
            'summary',
            'testing_notes',
        )


class DisputeSerializer(serializers.ModelSerializer):
    opened_by = MarketplaceUserSerializer(allow_null=True)

    class Meta:
        model = BountyDispute
        # The staff member who resolved the dispute is not disclosed
        fields = (
            'created_date',
            'opened_by',
            'previous_status',
            'reason',
            'resolution',
            'resolution_reason',
            'resolved_at',
        )


class BountyDetailSerializer(BountyListSerializer):
    """Public bounty details, plus the private parts the viewer is entitled to.

    The view puts `viewer_application` (the viewer's own latest application, or None) in the context, and
    `is_participant`: the creator, the selected developer or staff. Only participants see submissions and the dispute.
    """

    dispute = serializers.SerializerMethodField()
    permitted_actions = serializers.SerializerMethodField()
    submissions = serializers.SerializerMethodField()
    viewer_application = serializers.SerializerMethodField()

    class Meta(BountyListSerializer.Meta):
        fields = BountyListSerializer.Meta.fields + (
            'acceptance_criteria',
            'additional_instructions',
            'assigned_at',
            'description',
            'dispute',
            'issue_url',
            'permitted_actions',
            'repository_url',
            'submissions',
            'submitted_at',
            'timeout_at',
            'version',
            'viewer_application',
        )

    def get_dispute(self, obj):
        if not self.context.get('is_participant'):
            return None
        try:
            return DisputeSerializer(obj.dispute, context=self.context).data
        except BountyDispute.DoesNotExist:
            return None

    def get_permitted_actions(self, obj):
        request = self.context.get('request')
        return permitted_actions(obj, request.user if request else None, self.context.get('viewer_application'))

    def get_submissions(self, obj):
        if not self.context.get('is_participant'):
            return []
        return SubmissionSerializer(obj.submissions.all(), many=True, context=self.context).data

    def get_viewer_application(self, obj):
        application = self.context.get('viewer_application')
        return ApplicationSerializer(application, context=self.context).data if application else None


class BountySummarySerializer(serializers.ModelSerializer):
    creator = MarketplaceUserSerializer()

    class Meta:
        model = Bounty
        fields = ('application_deadline', 'creator', 'id', 'reward', 'status', 'title')


class MyApplicationSerializer(ApplicationSerializer):
    bounty = BountySummarySerializer()


class LedgerEntrySerializer(serializers.ModelSerializer):
    class Meta:
        model = BountyLedgerEntry
        fields = ('amount', 'created_date', 'entry_type', 'id')


class EventSerializer(serializers.ModelSerializer):
    actor = MarketplaceUserSerializer(allow_null=True)
    ledger_entry = LedgerEntrySerializer(allow_null=True)

    class Meta:
        model = BountyEvent
        fields = ('actor', 'created_date', 'event_type', 'from_status', 'id', 'ledger_entry', 'metadata', 'to_status')


class EarningSerializer(serializers.ModelSerializer):
    bounty = serializers.SerializerMethodField()

    class Meta:
        model = BountyLedgerEntry
        fields = ('amount', 'bounty', 'created_date', 'id')

    @staticmethod
    def get_bounty(obj):
        return {'id': obj.bounty_id, 'title': obj.bounty.title}
