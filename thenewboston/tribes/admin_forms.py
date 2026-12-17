from datetime import timedelta

from django import forms
from django.contrib.admin.widgets import AdminSplitDateTime
from django.contrib.auth import get_user_model
from django.utils import timezone

from .countries import COUNTRIES
from .images import MAX_COVER_BYTES, validate_cover_image
from .models import Tournament


class TournamentCoverField(forms.ImageField):
    def to_python(self, data):
        if data and getattr(data, 'size', 0) > MAX_COVER_BYTES:
            raise forms.ValidationError('Choose an image no larger than 10 MB.')
        image = super().to_python(data)
        return validate_cover_image(image) if image else image


class TournamentForm(forms.ModelForm):
    cover_image = TournamentCoverField(
        required=False,
        help_text='Optional JPEG, PNG, or WebP, up to 10 MB. Resized to fit 1600 pixels and saved as JPEG.',
    )
    ends_at = forms.SplitDateTimeField(
        required=False,
        widget=AdminSplitDateTime(),
        help_text='Leave blank to end seven days after the start.',
    )

    class Meta:
        model = Tournament
        fields = ('title', 'cover_image', 'starts_at', 'ends_at', 'balance_settings')
        help_texts = {
            'balance_settings': 'Optional JSON overrides for land_costs, settlement_seconds, election_count, '
            'election_seconds and overthrow_seconds. election_count includes the initial election. '
            'With the default count of one, a second ballot opens at kickoff for active players. '
            'See tribes/API.md.',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        zone = timezone.get_current_timezone_name()
        if 'starts_at' in self.fields:
            self.fields[
                'starts_at'
            ].help_text = f'Enter the date and time in {zone}. Organizer assignments lock at this time.'
        if 'ends_at' in self.fields:
            self.fields['ends_at'].help_text += f' Dates and times use {zone}.'

    def clean(self):
        data = super().clean()
        starts_at = data.get('starts_at')
        if starts_at:
            if starts_at <= timezone.now():
                self.add_error('starts_at', 'Choose a start time in the future so the roster can be prepared.')
            data['ends_at'] = data.get('ends_at') or starts_at + timedelta(days=7)
            if data['ends_at'] <= starts_at:
                self.add_error('ends_at', 'The tournament must end after it starts.')
        return data


def tribe_choices(tournament, include_unassigned=True):
    choices = [('', 'Unassigned')] if include_unassigned else []
    return choices + [(str(tribe['id']), tribe['name']) for tribe in tournament.state.get('tribes', [])]


class EnrollPlayerForm(forms.Form):
    username = forms.CharField(
        max_length=150,
        label='Registered username',
        help_text='Enter an existing active account username. Matching is case-insensitive.',
    )
    tribe_id = forms.ChoiceField(required=False, label='Country')

    def __init__(self, *args, tournament, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['tribe_id'].choices = tribe_choices(tournament)

    def clean_username(self):
        matches = list(
            get_user_model().objects.filter(username__iexact=self.cleaned_data['username'], is_active=True)[:2]
        )
        if not matches:
            raise forms.ValidationError('No active registered user has that username.')
        if len(matches) > 1:
            raise forms.ValidationError(
                'More than one account matches that username. Resolve the duplicate accounts first.'
            )
        return matches[0]


class CreateCountryForm(forms.Form):
    country_code = forms.ChoiceField(label='Country template')

    def __init__(self, *args, tournament, **kwargs):
        super().__init__(*args, **kwargs)
        used = {country['country_code'] for country in tournament.state.get('tribes', [])}
        self.fields['country_code'].choices = [
            (code, template['name']) for code, template in COUNTRIES.items() if code not in used
        ]


class AssignPlayerForm(forms.Form):
    user_id = forms.ChoiceField(label='Enrolled player')
    tribe_id = forms.ChoiceField(required=False, label='Country')

    def __init__(self, *args, tournament, participants, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['user_id'].choices = [(str(p.user_id), p.user.username) for p in participants]
        self.fields['tribe_id'].choices = tribe_choices(tournament)


class RemovePlayerForm(forms.Form):
    user_id = forms.ChoiceField(label='Enrolled player')

    def __init__(self, *args, participants, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['user_id'].choices = [(str(p.user_id), p.user.username) for p in participants]


class RemoveCountryForm(forms.Form):
    tribe_id = forms.ChoiceField(label='Country')
    confirm = forms.BooleanField(label='Remove this country and leave its players enrolled but unassigned')

    def __init__(self, *args, tournament, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['tribe_id'].choices = tribe_choices(tournament, include_unassigned=False)
