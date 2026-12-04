from django import forms
from django.contrib.auth.forms import AuthenticationForm

from .models import Claim


class LoginForm(AuthenticationForm):
    """Bootstrap 5 styled authentication form."""

    username = forms.CharField(
        label='Username',
        widget=forms.TextInput(
            attrs={
                'class': 'form-control',
                'placeholder': 'Enter your username',
                'autocomplete': 'username',
                'autofocus': True,
            }
        ),
    )
    password = forms.CharField(
        label='Password',
        strip=False,
        widget=forms.PasswordInput(
            attrs={
                'class': 'form-control',
                'placeholder': 'Enter your password',
                'autocomplete': 'current-password',
            }
        ),
    )


class ClaimForm(forms.ModelForm):
    """Bootstrap 5 styled form for submitting an expense claim."""

    class Meta:
        model = Claim
        fields = ['claim_id', 'title', 'claim_types', 'amount', 'description']
        widgets = {
            'claim_id': forms.TextInput(
                attrs={
                    'class': 'form-control',
                    'placeholder': 'Enter claim ID (e.g. CLM-001)',
                }
            ),
            'title': forms.TextInput(
                attrs={
                    'class': 'form-control',
                    'placeholder': 'Enter claim title',
                }
            ),
            'claim_types': forms.Select(
                attrs={
                    'class': 'form-select',
                }
            ),
            'amount': forms.NumberInput(
                attrs={
                    'class': 'form-control',
                    'placeholder': '0.00',
                    'step': '0.01',
                    'min': '0.01',
                }
            ),
            'description': forms.Textarea(
                attrs={
                    'class': 'form-control',
                    'rows': 4,
                    'placeholder': 'Describe the expense details...',
                }
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['claim_types'].choices = [
            ('', 'Select claim type'),
            *Claim.ClaimTypes.choices,
        ]
        for field_name in ('claim_id', 'title', 'claim_types', 'amount', 'description'):
            self.fields[field_name].required = True
        self.fields['claim_id'].error_messages['required'] = 'Claim ID is required.'

    def clean_claim_id(self):
        """Strip whitespace and ensure claim_id is non-empty."""
        claim_id = (self.cleaned_data.get('claim_id') or '').strip()
        if not claim_id:
            raise forms.ValidationError('Claim ID is required.')
        return claim_id
