from django import forms
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings
from django.core import mail
from django.urls import reverse
from types import SimpleNamespace
from unittest.mock import patch

from apps.accounts.forms import ResidentSignupForm
from apps.residents.forms import ResidentForm, VehicleForm, VehicleRegistrationFormSetFactory
from apps.residents.management.commands.migrate_registration_documents import Command
from apps.residents.storage import PrivateRegistrationDocumentStorage
from apps.residents.validators import MAX_DOCUMENT_SIZE, validate_uploaded_document
from apps.residents.views import resident_id_document
from apps.residents.models import Resident
from apps.accounts.models import User


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    STATICFILES_STORAGE='django.contrib.staticfiles.storage.StaticFilesStorage',
)
class ResidentRejectAndReapplyTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username='resident_admin',
            password='SecurePass123!',
            role=User.ROLE_ADMIN,
        )
        self.resident_user = User.objects.create_user(
            username='jane_reapply',
            email='jane@example.com',
            password='SecurePass123!',
            role=User.ROLE_RESIDENT,
            is_active=False,
        )
        self.resident = Resident.objects.create(
            user=self.resident_user,
            first_name='Jane',
            last_name='Reapply',
            address='Paragon Village',
            is_approved=False,
        )

    def test_reject_sends_reason_to_resident_email(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse('resident_reject', args=[self.resident.pk]),
            {'reason': 'The uploaded ID is unclear.'},
        )

        self.assertRedirects(response, reverse('resident_list'))
        self.resident.refresh_from_db()
        self.assertEqual(self.resident.approval_reason, 'The uploaded ID is unclear.')
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['jane@example.com'])
        self.assertIn('The uploaded ID is unclear.', mail.outbox[0].body)
        self.assertIn('/resident/register/', mail.outbox[0].body)

    @patch('apps.residents.views.send_mail', side_effect=OSError('SMTP connection refused'))
    def test_reject_does_not_claim_success_when_email_delivery_fails(self, send_mail):
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse('resident_reject', args=[self.resident.pk]),
            {'reason': 'The uploaded ID is unclear.'},
        )

        self.assertRedirects(response, reverse('resident_list'))
        send_mail.assert_called_once()
        self.assertFalse(send_mail.call_args.kwargs['fail_silently'])

    def test_approved_resident_cannot_be_rejected_by_post(self):
        self.resident.is_approved = True
        self.resident.approved_by = self.admin
        self.resident.save(update_fields=['is_approved', 'approved_by'])
        self.resident_user.is_active = True
        self.resident_user.save(update_fields=['is_active'])
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse('resident_reject', args=[self.resident.pk]),
            {'reason': 'Should not be allowed.'},
        )

        self.assertRedirects(response, reverse('resident_list'))
        self.resident.refresh_from_db()
        self.resident_user.refresh_from_db()
        self.assertTrue(self.resident.is_approved)
        self.assertTrue(self.resident_user.is_active)
        self.assertEqual(len(mail.outbox), 0)

    def test_rejected_resident_email_can_submit_reapplication(self):
        self.resident.is_approved = False
        self.resident.approved_by = self.admin
        self.resident.save(update_fields=['is_approved', 'approved_by'])
        form = ResidentSignupForm(data={
            'email': 'jane@example.com',
            'password1': 'NewPass123!',
            'password2': 'NewPass123!',
            'first_name': 'Jane',
            'middle_name': '',
            'last_name': 'Reapply',
            'suffix': '',
            'sex': 'FEMALE',
            'birth_date': '1995-05-10',
            'contact_number': '09123456789',
            'telephone_number': '',
            'blk_number': '',
            'lot_number': '',
            'house_number': '',
            'street_name': 'Main Street',
            'address': 'Blk 1 Lot 2',
            'valid_id_type': 'DRIVERS_LICENSE',
            'privacy_consent': True,
            'terms_consent': True,
        }, files={
            'valid_id_image': SimpleUploadedFile('id.jpg', b'\xff\xd8\xff\x00document'),
        })
        self.assertTrue(form.is_valid(), form.errors.as_text())


class RegistrationDocumentValidationTests(SimpleTestCase):
    def test_accepts_supported_pdf_and_image_signatures(self):
        documents = (
            SimpleUploadedFile('id.pdf', b'%PDF-1.7 document'),
            SimpleUploadedFile('id.jpg', b'\xff\xd8\xff\x00document'),
            SimpleUploadedFile('id.png', b'\x89PNG\r\n\x1a\n document'),
        )
        for document in documents:
            with self.subTest(filename=document.name):
                validate_uploaded_document(document)

    def test_rejects_mismatched_file_content(self):
        document = SimpleUploadedFile('document.pdf', b'not a pdf')
        with self.assertRaises(ValidationError):
            validate_uploaded_document(document)

    def test_rejects_unsupported_extension_and_files_over_five_megabytes(self):
        unsupported = SimpleUploadedFile('document.gif', b'GIF89a')
        oversized = SimpleUploadedFile('document.pdf', b'%PDF-' + b'x' * MAX_DOCUMENT_SIZE)

        with self.assertRaises(ValidationError):
            validate_uploaded_document(unsupported)
        with self.assertRaises(ValidationError):
            validate_uploaded_document(oversized)


class ResidentRegistrationWizardTests(SimpleTestCase):
    def test_resident_edit_upload_widget_does_not_render_public_storage_urls(self):
        form = ResidentForm()

        self.assertIsInstance(form.fields['valid_id_image'].widget, forms.FileInput)

    def test_signup_fields_do_not_ask_for_username_and_require_consent(self):
        form = ResidentSignupForm()

        self.assertNotIn('username', form.fields)
        self.assertIn('telephone_number', form.fields)
        self.assertFalse(form.fields['telephone_number'].required)
        self.assertTrue(form.fields['privacy_consent'].required)
        self.assertTrue(form.fields['terms_consent'].required)
        self.assertTrue(form.fields['valid_id_image'].required)

    def test_signup_rejects_missing_privacy_or_terms_acceptance(self):
        form = ResidentSignupForm(data={})

        self.assertFalse(form.is_valid())
        self.assertIn('privacy_consent', form.errors)
        self.assertIn('terms_consent', form.errors)

    def test_vehicle_documents_are_required_when_a_vehicle_is_added(self):
        form = VehicleForm()

        self.assertTrue(form.fields['or_document'].required)
        self.assertTrue(form.fields['cr_document'].required)

    def test_registration_allows_zero_vehicles(self):
        formset = VehicleRegistrationFormSetFactory(
            data={
                'vehicles-TOTAL_FORMS': '0',
                'vehicles-INITIAL_FORMS': '0',
                'vehicles-MIN_NUM_FORMS': '0',
                'vehicles-MAX_NUM_FORMS': '1000',
            },
            prefix='vehicles',
        )

        self.assertTrue(formset.is_valid())
        self.assertEqual(formset.forms, [])

    @override_settings(STATICFILES_STORAGE='django.contrib.staticfiles.storage.StaticFilesStorage')
    def test_registration_page_renders_review_step_and_local_privacy_text(self):
        response = Client().get('/resident/register/')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Account &amp; Personal')
        self.assertContains(response, 'Contact &amp; Address')
        self.assertContains(response, 'Vehicles &amp; Consent')
        self.assertContains(response, 'Review &amp; Submit')
        self.assertContains(response, 'Please note your username before continuing.')
        self.assertContains(response, 'registration-review-content')
        self.assertContains(response, 'privacy-notice-modal')
        self.assertContains(response, 'terms-and-conditions-modal')
        self.assertContains(response, 'Back to Login')
        self.assertContains(response, 'selected readable provisions')
        self.assertContains(response, 'Section 11. General Data Privacy Principles.')
        self.assertContains(response, 'https://privacy.gov.ph/data-privacy-act/')
        self.assertNotContains(response, '<iframe')


class PrivateRegistrationDocumentStorageTests(SimpleTestCase):
    @override_settings(
        DEBUG=False,
        USE_CLOUDINARY=True,
        CLOUDINARY_CLOUD_NAME='test-cloud',
        CLOUDINARY_API_KEY='test-key',
        CLOUDINARY_API_SECRET='test-secret',
    )
    @patch('cloudinary.uploader.upload')
    def test_uploads_documents_as_authenticated_cloudinary_assets(self, upload):
        upload.return_value = {
            'public_id': 'resident_ids/test-document',
            'resource_type': 'image',
            'type': 'authenticated',
        }
        storage = PrivateRegistrationDocumentStorage()

        saved_name = storage._save('resident_ids/test-document.pdf', b'%PDF-1.7')

        self.assertEqual(saved_name, 'resident_ids/test-document.pdf')
        self.assertEqual(upload.call_args.kwargs['type'], 'authenticated')
        self.assertEqual(upload.call_args.kwargs['resource_type'], 'image')

    @override_settings(
        DEBUG=False,
        USE_CLOUDINARY=True,
        CLOUDINARY_CLOUD_NAME='test-cloud',
        CLOUDINARY_API_KEY='test-key',
        CLOUDINARY_API_SECRET='test-secret',
    )
    @patch('cloudinary.utils.private_download_url', return_value='https://cloudinary.test/private')
    def test_document_urls_are_signed_authenticated_downloads(self, private_url):
        storage = PrivateRegistrationDocumentStorage()

        url = storage.url('vehicle_documents/or/test-document.jpg')

        self.assertEqual(url, 'https://cloudinary.test/private')
        self.assertEqual(private_url.call_args.args, ('vehicle_documents/or/test-document', 'jpg'))
        self.assertEqual(private_url.call_args.kwargs['type'], 'authenticated')

    @override_settings(
        DEBUG=False,
        USE_CLOUDINARY=True,
        CLOUDINARY_CLOUD_NAME='',
        CLOUDINARY_API_KEY='',
        CLOUDINARY_API_SECRET='',
    )
    def test_production_fails_closed_without_cloudinary_credentials(self):
        with self.assertRaisesMessage(ImproperlyConfigured, 'requires all Cloudinary credentials'):
            PrivateRegistrationDocumentStorage().exists('resident_ids/test-document.pdf')

    @override_settings(DEBUG=True, USE_CLOUDINARY=False)
    def test_local_storage_does_not_expose_a_public_url(self):
        with self.assertRaisesMessage(ValueError, 'authenticated application views'):
            PrivateRegistrationDocumentStorage().url('resident_ids/test-document.pdf')


class RegistrationDocumentAccessTests(SimpleTestCase):
    def setUp(self):
        self.request_factory = RequestFactory()
        self.document = SimpleNamespace(
            name='resident_ids/test-document.pdf',
            open=lambda _mode: ContentFile(b'%PDF-1.7'),
        )
        self.resident = SimpleNamespace(user_id=7, valid_id_image=self.document)

    @patch('apps.residents.views.get_object_or_404')
    def test_resident_can_open_their_own_id_document(self, get_object):
        get_object.return_value = self.resident
        request = self.request_factory.get('/residents/7/id-document/')
        request.user = SimpleNamespace(
            pk=7,
            is_authenticated=True,
            is_admin=lambda: False,
            is_resident=lambda: True,
        )

        response = resident_id_document(request, 7)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertEqual(response['X-Content-Type-Options'], 'nosniff')
        response.close()

    @patch('apps.residents.views.get_object_or_404')
    def test_other_residents_cannot_open_the_document(self, get_object):
        get_object.return_value = self.resident
        request = self.request_factory.get('/residents/7/id-document/')
        request.user = SimpleNamespace(
            pk=8,
            is_authenticated=True,
            is_admin=lambda: False,
            is_resident=lambda: True,
        )

        response = resident_id_document(request, 7)

        self.assertEqual(response.status_code, 403)


class RegistrationDocumentMigrationCommandTests(SimpleTestCase):
    @override_settings(
        USE_CLOUDINARY=True,
        CLOUDINARY_CLOUD_NAME='test-cloud',
        CLOUDINARY_API_KEY='test-key',
        CLOUDINARY_API_SECRET='test-secret',
    )
    @patch('apps.residents.management.commands.migrate_registration_documents.requests.get')
    @patch('cloudinary.utils.cloudinary_url')
    @patch('cloudinary.api.resource')
    def test_cloudinary_legacy_public_id_removes_file_extension(
        self,
        resource,
        cloudinary_url,
        request_get,
    ):
        resource.return_value = {'format': 'pdf'}
        cloudinary_url.return_value = ('https://cloudinary.test/legacy.pdf', {})
        request_get.return_value.content = b'%PDF-1.7'
        request_get.return_value.raise_for_status.return_value = None

        content, file_format = Command()._read_legacy_document('resident_ids/legacy-id.pdf')

        self.assertEqual((content, file_format), (b'%PDF-1.7', 'pdf'))
        resource.assert_called_once_with(
            'resident_ids/legacy-id',
            resource_type='image',
            type='upload',
        )

    @override_settings(
        USE_CLOUDINARY=True,
        CLOUDINARY_CLOUD_NAME='test-cloud',
        CLOUDINARY_API_KEY='test-key',
        CLOUDINARY_API_SECRET='test-secret',
    )
    @patch('cloudinary.uploader.destroy')
    @patch('cloudinary.api.resource')
    def test_cloudinary_legacy_cleanup_removes_file_extension(self, resource, destroy):
        destroy.return_value = {'result': 'ok'}

        Command()._delete_legacy_document('resident_ids/legacy-id.pdf')

        resource.assert_called_once_with(
            'resident_ids/legacy-id',
            resource_type='image',
            type='upload',
        )
        destroy.assert_called_once_with(
            'resident_ids/legacy-id',
            resource_type='image',
            type='upload',
            invalidate=True,
        )
