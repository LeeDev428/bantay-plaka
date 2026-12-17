from django import forms
from django.conf import settings
from django.contrib.auth import authenticate
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import AuthenticationForm, PasswordResetForm
from django.contrib.auth.password_validation import validate_password
from django.db import transaction
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.text import slugify
import re

from apps.accounts.models import User
from apps.residents.models import Resident
from apps.residents.forms import VehicleRegistrationFormSetFactory
from apps.residents.validators import validate_uploaded_document


CONTACT_NUMBER_REGEX = re.compile(r'^09\d{9}$')
PRIVACY_NOTICE_VERSION = '2026-10-v2'
TERMS_VERSION = '2026-11-v1'


def _normalize_contact_number(raw_value: str) -> str:
    value = (raw_value or '').strip()
    if not CONTACT_NUMBER_REGEX.match(value):
        raise forms.ValidationError('Contact number must be 11 digits and start with 09 (example: 09XXXXXXXXX).')
    return value


def _validate_strong_password(value: str):
    if len(value or '') < 8:
        raise forms.ValidationError('Password must be at least 8 characters long.')
    if not re.search(r'[a-z]', value):
        raise forms.ValidationError('Password must contain at least one lowercase letter.')
    if not re.search(r'[A-Z]', value):
        raise forms.ValidationError('Password must contain at least one uppercase letter.')
    if not re.search(r'\d', value):
        raise forms.ValidationError('Password must contain at least one number.')
    if not re.search(r'[^A-Za-z0-9]', value):
        raise forms.ValidationError('Password must contain at least one special character.')


class LoginForm(AuthenticationForm):
    username = forms.CharField(
        widget=forms.TextInput(attrs={
            'class': 'input input-bordered w-full',
            'placeholder': 'Username or email address',
            'autofocus': True,
        })
    )
    password = forms.CharField(
        widget=forms.PasswordInput(attrs={
            'class': 'input input-bordered w-full',
            'placeholder': 'Password',
        })
    )

    def clean(self):
        username = self.cleaned_data.get('username')
        password = self.cleaned_data.get('password')

        if username:
            user_model = get_user_model()
            username_match = user_model._default_manager.filter(username__iexact=username).first()
            if username_match is None:
                email_match = user_model._default_manager.filter(email__iexact=username).first()
                if email_match:
                    username = email_match.username

        if username and password:
            self.user_cache = authenticate(self.request, username=username, password=password)
            if self.user_cache is None:
                user_model = get_user_model()
                matched_user = user_model._default_manager.filter(username__iexact=username).first()
                if matched_user and matched_user.check_password(password):
                    if not matched_user.is_active:
                        if matched_user.role == User.ROLE_RESIDENT:
                            resident_profile = getattr(matched_user, 'resident_profile', None)
                            # Self-heal inconsistent records: approved resident but inactive user.
                            if resident_profile and resident_profile.is_approved:
                                matched_user.is_active = True
                                matched_user.save(update_fields=['is_active'])
                                self.user_cache = authenticate(self.request, username=matched_user.username, password=password)
                                if self.user_cache is not None:
                                    self.confirm_login_allowed(self.user_cache)
                                    return self.cleaned_data

                            raise ValidationError(
                                'Your registration was rejected or is pending admin approval. '
                                'If rejected, review the reason sent to your email and submit a re-application.',
                                code='inactive',
                            )

                        raise ValidationError(
                            'Your account is inactive. Please contact the administrator.',
                            code='inactive',
                        )

                raise self.get_invalid_login_error()

            if self.user_cache.role == User.ROLE_RESIDENT:
                resident_profile = getattr(self.user_cache, 'resident_profile', None)
                if resident_profile and not resident_profile.is_approved:
                    if self.user_cache.is_active:
                        self.user_cache.is_active = False
                        self.user_cache.save(update_fields=['is_active'])
                    raise ValidationError(
                        'Your registration was rejected or is pending admin approval. '
                        'If rejected, review the reason sent to your email and submit a re-application.',
                        code='inactive',
                    )

            self.confirm_login_allowed(self.user_cache)

        return self.cleaned_data


class ResidentSignupForm(forms.Form):
    email = forms.EmailField(
        widget=forms.EmailInput(attrs={'class': 'input input-bordered w-full', 'placeholder': 'Email address'}),
    )
    password1 = forms.CharField(
        widget=forms.PasswordInput(attrs={'class': 'input input-bordered w-full', 'placeholder': 'Password'}),
        label='Password',
        help_text='Use at least 8 characters with uppercase, lowercase, number, and special character.',
    )
    password2 = forms.CharField(
        widget=forms.PasswordInput(attrs={'class': 'input input-bordered w-full', 'placeholder': 'Confirm password'}),
        label='Confirm Password',
    )
    first_name = forms.CharField(
        max_length=100,
        widget=forms.TextInput(attrs={'class': 'input input-bordered w-full'}),
    )
    middle_name = forms.CharField(
        max_length=100,
        required=False,
        widget=forms.TextInput(attrs={'class': 'input input-bordered w-full'}),
    )
    last_name = forms.CharField(
        max_length=100,
        widget=forms.TextInput(attrs={'class': 'input input-bordered w-full'}),
    )
    suffix = forms.CharField(
        max_length=20,
        required=False,
        widget=forms.TextInput(attrs={'class': 'input input-bordered w-full', 'placeholder': 'Jr, Sr, III'}),
    )
    sex = forms.ChoiceField(
        choices=[('', '-- Select --')] + Resident.SEX_CHOICES,
        widget=forms.Select(attrs={'class': 'select select-bordered w-full'}),
    )
    birth_date = forms.DateField(
        widget=forms.DateInput(attrs={'class': 'input input-bordered w-full', 'type': 'date'}),
    )
    contact_number = forms.CharField(
        max_length=11,
        min_length=11,
        widget=forms.TextInput(attrs={
            'class': 'input input-bordered w-full',
            'placeholder': '09XXXXXXXXX',
            'maxlength': 11,
            'inputmode': 'numeric',
        }),
    )
    telephone_number = forms.CharField(
        max_length=20,
        required=False,
        widget=forms.TextInput(attrs={
            'class': 'input input-bordered w-full',
            'placeholder': 'Optional landline number',
            'inputmode': 'tel',
        }),
    )
    blk_number = forms.CharField(
        max_length=30,
        required=False,
        label='BLK Number',
        widget=forms.TextInput(attrs={'class': 'input input-bordered w-full', 'placeholder': 'e.g. 12'}),
    )
    lot_number = forms.CharField(
        max_length=30,
        required=False,
        label='LOT Number',
        widget=forms.TextInput(attrs={'class': 'input input-bordered w-full', 'placeholder': 'e.g. 4'}),
    )
    house_number = forms.CharField(
        max_length=30,
        required=False,
        label='House Number',
        widget=forms.TextInput(attrs={'class': 'input input-bordered w-full', 'placeholder': 'e.g. 128'}),
    )
    street_name = forms.CharField(
        max_length=150,
        required=False,
        widget=forms.TextInput(attrs={'class': 'input input-bordered w-full', 'placeholder': 'Street name'}),
    )
    address = forms.CharField(
        max_length=255,
        widget=forms.TextInput(attrs={'class': 'input input-bordered w-full', 'placeholder': 'Complete address'}),
    )
    valid_id_type = forms.ChoiceField(
        choices=Resident.VALID_ID_TYPE_CHOICES,
        widget=forms.Select(attrs={'class': 'select select-bordered w-full'}),
    )
    valid_id_image = forms.FileField(
        required=True,
        label='Government-issued ID document',
        widget=forms.FileInput(attrs={
            'class': 'file-input file-input-bordered w-full',
            'accept': '.jpg,.jpeg,.png,.pdf',
        }),
        validators=[validate_uploaded_document],
        help_text='JPG, PNG, or PDF. Maximum 5 MB.',
    )
    privacy_consent = forms.BooleanField(
        required=True,
        error_messages={'required': 'Please agree to the privacy and project-use notice before submitting.'},
        widget=forms.CheckboxInput(attrs={'class': 'checkbox checkbox-primary'}),
    )
    terms_consent = forms.BooleanField(
        required=True,
        error_messages={'required': 'Please agree to the BantayPlaka Terms and Conditions before submitting.'},
        widget=forms.CheckboxInput(attrs={'class': 'checkbox checkbox-primary'}),
    )

    def clean_email(self):
        email = self.cleaned_data['email'].strip().lower()
        existing = User.objects.select_related('resident_profile').filter(email__iexact=email).first()
        if existing:
            resident_profile = getattr(existing, 'resident_profile', None)
            if not (
                existing.role == User.ROLE_RESIDENT
                and resident_profile
                and not resident_profile.is_approved
                and resident_profile.approved_by_id
            ):
                raise forms.ValidationError('Email address is already in use.')
        return email

    def clean_contact_number(self):
        return _normalize_contact_number(self.cleaned_data.get('contact_number'))

    def clean_telephone_number(self):
        return (self.cleaned_data.get('telephone_number') or '').strip()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['birth_date'].widget.attrs['max'] = timezone.localdate().isoformat()

    def clean(self):
        cleaned = super().clean()
        password1 = cleaned.get('password1')
        password2 = cleaned.get('password2')
        if password1 and password2 and password1 != password2:
            self.add_error('password2', 'Passwords do not match.')
        if password1:
            try:
                _validate_strong_password(password1)
                validate_password(password1)
            except ValidationError as exc:
                self.add_error('password1', exc)

        birth_date = cleaned.get('birth_date')
        if birth_date:
            today = timezone.localdate()
            age = today.year - birth_date.year - ((today.month, today.day) < (birth_date.month, birth_date.day))
            if age < 0:
                self.add_error('birth_date', 'Birth date cannot be in the future.')
            else:
                cleaned['computed_age'] = age
        return cleaned

    @transaction.atomic
    def save(self, vehicle_formset):
        blk = (self.cleaned_data.get('blk_number') or '').strip()
        lot = (self.cleaned_data.get('lot_number') or '').strip()
        house = (self.cleaned_data.get('house_number') or '').strip()
        street_number_parts = []
        if blk:
            street_number_parts.append(f'Blk {blk}')
        if lot:
            street_number_parts.append(f'Lot {lot}')
        if house:
            street_number_parts.append(f'House {house}')
        street_number = ' '.join(street_number_parts)

        existing_email_user = User.objects.select_related('resident_profile').filter(
            email__iexact=self.cleaned_data['email']
        ).first()
        existing_resident = (
            getattr(existing_email_user, 'resident_profile', None)
            if existing_email_user
            and existing_email_user.role == User.ROLE_RESIDENT
            else None
        )
        if existing_resident and existing_resident.is_approved:
            existing_email_user = None
            existing_resident = None

        username_base = slugify(
            f"{self.cleaned_data['first_name']} {self.cleaned_data['last_name']}"
        ).replace('-', '_')[:140] or 'resident'
        if existing_email_user:
            user = existing_email_user
            user.first_name = self.cleaned_data['first_name']
            user.last_name = self.cleaned_data['last_name']
            user.contact_number = self.cleaned_data['contact_number']
            user.is_active = False
            user.set_password(self.cleaned_data['password1'])
            user.save(update_fields=['first_name', 'last_name', 'contact_number', 'is_active', 'password'])
            resident = existing_resident
        else:
            username = username_base
            suffix = 1
            while User.objects.filter(username__iexact=username).exists():
                username = f'{username_base[:140 - len(str(suffix))]}{suffix}'
                suffix += 1
            user = User(
                username=username,
                email=self.cleaned_data['email'],
                first_name=self.cleaned_data['first_name'],
                last_name=self.cleaned_data['last_name'],
                role=User.ROLE_RESIDENT,
                contact_number=self.cleaned_data['contact_number'],
                is_active=False,
            )
            user.set_password(self.cleaned_data['password1'])
            user.save()
            resident = Resident(user=user)

        resident.first_name = self.cleaned_data['first_name']
        resident.middle_name = self.cleaned_data.get('middle_name', '')
        resident.last_name = self.cleaned_data['last_name']
        resident.suffix = self.cleaned_data.get('suffix', '')
        resident.sex = self.cleaned_data.get('sex', '')
        resident.birth_date = self.cleaned_data.get('birth_date')
        resident.age = self.cleaned_data.get('computed_age')
        resident.contact_number = self.cleaned_data['contact_number']
        resident.telephone_number = self.cleaned_data.get('telephone_number', '')
        resident.address = self.cleaned_data['address']
        resident.street_number = street_number
        resident.street_name = self.cleaned_data.get('street_name', '')
        resident.valid_id_type = self.cleaned_data.get('valid_id_type', '')
        resident.valid_id_image = self.cleaned_data.get('valid_id_image')
        resident.privacy_consent_at = timezone.now()
        resident.privacy_notice_version = PRIVACY_NOTICE_VERSION
        resident.terms_consent_at = timezone.now()
        resident.terms_version = TERMS_VERSION
        resident.is_approved = False
        resident.approved_by = None
        resident.approved_at = None
        resident.approval_reason = ''
        resident.registered_by = None
        resident.save()

        if existing_resident:
            for old_vehicle in resident.vehicles.filter(is_archived=False):
                old_vehicle.archive(user=user)
        deleted_vehicle_forms = vehicle_formset.deleted_forms
        for vehicle_form in vehicle_formset.forms:
            if vehicle_form in deleted_vehicle_forms:
                continue
            vehicle = vehicle_form.save(commit=False)
            vehicle.resident = resident
            vehicle.is_approved = False
            vehicle.approved_by = None
            vehicle.approved_at = None
            vehicle.approval_notes = ''
            vehicle.save()
        return user, resident


class UserCreateForm(forms.ModelForm):
    password = forms.CharField(
        widget=forms.PasswordInput(attrs={'class': 'input input-bordered w-full'}),
        label='Password'
    )

    class Meta:
        model = User
        fields = ['username', 'email', 'first_name', 'last_name', 'contact_number', 'role', 'password']
        widgets = {
            'username': forms.TextInput(attrs={'class': 'input input-bordered w-full'}),
            'email': forms.EmailInput(attrs={'class': 'input input-bordered w-full'}),
            'first_name': forms.TextInput(attrs={'class': 'input input-bordered w-full'}),
            'last_name': forms.TextInput(attrs={'class': 'input input-bordered w-full'}),
            'contact_number': forms.TextInput(attrs={
                'class': 'input input-bordered w-full',
                'placeholder': '09XXXXXXXXX',
                'maxlength': 11,
                'inputmode': 'numeric',
            }),
            'role': forms.Select(attrs={'class': 'select select-bordered w-full'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['email'].required = True
        self.fields['role'].choices = [
            (User.ROLE_ADMIN, 'Admin'),
            (User.ROLE_GUARD, 'Security Guard'),
        ]

    def clean_email(self):
        email = (self.cleaned_data.get('email') or '').strip().lower()
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError('Email address is already in use.')
        return email

    def clean_contact_number(self):
        contact_number = self.cleaned_data.get('contact_number')
        if contact_number:
            return _normalize_contact_number(contact_number)
        return ''

    @transaction.atomic
    def save(self, commit=True):
        user = super().save(commit=False)
        user.set_password(self.cleaned_data['password'])
        if commit:
            user.save()
            if user.role == User.ROLE_RESIDENT:
                Resident.objects.create(
                    user=user,
                    first_name=user.first_name,
                    last_name=user.last_name,
                    contact_number=user.contact_number or '',
                    address='',
                    is_approved=False,
                    registered_by=None,
                )
        return user


class UserEditForm(forms.ModelForm):
    class Meta:
        model = User
        fields = ['email', 'first_name', 'last_name', 'contact_number', 'role', 'is_active']
        widgets = {
            'email': forms.EmailInput(attrs={'class': 'input input-bordered w-full'}),
            'first_name': forms.TextInput(attrs={'class': 'input input-bordered w-full'}),
            'last_name': forms.TextInput(attrs={'class': 'input input-bordered w-full'}),
            'contact_number': forms.TextInput(attrs={
                'class': 'input input-bordered w-full',
                'placeholder': '09XXXXXXXXX',
                'maxlength': 11,
                'inputmode': 'numeric',
            }),
            'role': forms.Select(attrs={'class': 'select select-bordered w-full'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['email'].required = True

    def clean_email(self):
        email = (self.cleaned_data.get('email') or '').strip().lower()
        qs = User.objects.filter(email__iexact=email)
        if self.instance and self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise forms.ValidationError('Email address is already in use.')
        return email

    def clean_contact_number(self):
        contact_number = self.cleaned_data.get('contact_number')
        if contact_number:
            return _normalize_contact_number(contact_number)
        return ''


class BantayPlakaPasswordResetForm(PasswordResetForm):
    def save(self, *args, **kwargs):
        configured_domain = getattr(settings, 'PASSWORD_RESET_DOMAIN', '')
        if configured_domain:
            kwargs['domain_override'] = configured_domain
        return super().save(*args, **kwargs)