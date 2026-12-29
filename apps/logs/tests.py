import json
import tempfile
import datetime
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

from django.http import Http404
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.urls import reverse
from unittest.mock import Mock, patch

from apps.logs.views import (
    alert_archive,
    alert_gallery,
    log_edit,
    log_list,
    recording_download,
    recording_file,
    recording_thumbnail,
    snapshot_archive,
    snapshot_gallery,
    video_archive,
    video_gallery,
)
from apps.logs.models import UnrecognizedPlateAlert, VehicleLog, VehicleLogEditHistory, VideoRecording
from apps.archive.registry import ARCHIVE_REGISTRY


class VehicleLogEditHistoryTests(SimpleTestCase):
    def test_edit_view_records_changes_from_a_real_bound_form(self):
        user = SimpleNamespace(
            is_authenticated=True,
            is_resident=lambda: False,
        )
        log = VehicleLog(
            pk=12,
            plate_number='OLD1234',
            entry_type=VehicleLog.TYPE_VISITOR,
            status=VehicleLog.STATUS_IN,
            visitor_name='Visitor Name',
        )
        request = RequestFactory().post('/logs/12/edit/', {
            'plate_number': 'NEW1234',
            'entry_type': VehicleLog.TYPE_VISITOR,
            'status': VehicleLog.STATUS_OUT,
            'resident_name': '',
            'visitor_name': 'Visitor Name',
            'next': '/logs/',
        })
        request.user = user

        with (
            patch('apps.logs.views.get_object_or_404', return_value=log),
            patch.object(log, 'save'),
            patch('apps.logs.views.VehicleLogEditHistory.objects.create') as create_history,
            patch('apps.logs.views.record_user_activity'),
            patch('apps.logs.views.transaction.atomic', return_value=nullcontext()),
            patch('apps.logs.views.messages.success'),
        ):
            response = log_edit(request, 12)

        self.assertEqual(response.status_code, 302)
        create_history.assert_called_once()
        changes = create_history.call_args.kwargs['changes']
        self.assertEqual(changes['Plate Number'], {'old': 'OLD1234', 'new': 'NEW1234'})
        self.assertEqual(changes['Status'], {'old': 'Time In', 'new': 'Time Out'})

    def test_log_correction_records_old_and_new_values(self):
        user = SimpleNamespace(
            is_authenticated=True,
            is_resident=lambda: False,
        )
        original_log = SimpleNamespace(
            pk=12,
            plate_number='OLD1234',
            entry_type=VehicleLog.TYPE_VISITOR,
            status=VehicleLog.STATUS_IN,
            resident_name='',
            visitor_name='Visitor Name',
        )
        updated_log = SimpleNamespace(
            pk=12,
            plate_number='NEW1234',
            entry_type=VehicleLog.TYPE_RESIDENT,
            status=VehicleLog.STATUS_OUT,
            resident_name='Resident Name',
            visitor_name='',
            save=Mock(),
        )
        form = Mock()
        form.is_valid.return_value = True
        form.save.return_value = updated_log
        request = RequestFactory().post('/logs/12/edit/', {'next': '/logs/'})
        request.user = user

        with (
            patch('apps.logs.views.get_object_or_404', return_value=original_log),
            patch('apps.logs.views.LogEditForm', return_value=form),
            patch('apps.logs.views.VehicleLogEditHistory.objects.create') as create_history,
            patch('apps.logs.views.record_user_activity'),
            patch('apps.logs.views.transaction.atomic', return_value=nullcontext()),
            patch('apps.logs.views.messages.success'),
        ):
            response = log_edit(request, 12)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/logs/')
        create_history.assert_called_once_with(
            vehicle_log=updated_log,
            edited_by=user,
            changes={
                'Plate Number': {'old': 'OLD1234', 'new': 'NEW1234'},
                'Entry Type': {'old': 'Visitor', 'new': 'Resident'},
                'Status': {'old': 'Time In', 'new': 'Time Out'},
                'Resident Name': {'old': '', 'new': 'Resident Name'},
                'Visitor Name': {'old': 'Visitor Name', 'new': ''},
            },
        )
        updated_log.save.assert_called_once_with()


@override_settings(STATICFILES_STORAGE='django.contrib.staticfiles.storage.StaticFilesStorage')
class VehicleLogListTests(SimpleTestCase):
    class LogQuery(list):
        def __init__(self, items):
            super().__init__(items)
            self.filters = []

        def select_related(self, *_args):
            return self

        def prefetch_related(self, *_args):
            return self

        def annotate(self, **_kwargs):
            return self

        def order_by(self, *_args):
            return self

        def distinct(self):
            return self

        def filter(self, **kwargs):
            self.filters.append(kwargs)
            return self

        def count(self):
            return len(self)

    def setUp(self):
        self.factory = RequestFactory()
        self.user = SimpleNamespace(
            is_authenticated=True,
            is_resident=lambda: False,
            username='test-guard',
            first_name='Test',
            role='GUARD',
            get_full_name=lambda: 'Test Guard',
            get_role_display=lambda: 'Security Guard',
        )
        edit = SimpleNamespace(
            changed_at=datetime.datetime(2026, 11, 3, 3, 0, tzinfo=datetime.timezone.utc),
            edited_by=SimpleNamespace(username='test-guard', get_full_name=lambda: 'Test Guard'),
            changes={'Plate Number': {'old': 'OLD1234', 'new': 'ABC1234'}},
        )
        log = SimpleNamespace(
            pk=12,
            plate_number='ABC1234',
            has_edits=True,
            snapshot=SimpleNamespace(url='https://media.example/ABC1234.jpg'),
            entry_type=VehicleLog.TYPE_VISITOR,
            status=VehicleLog.STATUS_IN,
            source=VehicleLog.SOURCE_CAMERA,
            logged_by=None,
            local_time=datetime.datetime(2026, 11, 3, 3, 0, tzinfo=datetime.timezone.utc),
            resident_name='',
            visitor_name='Visitor Name',
            blacklist_tag='',
            blacklist_remarks='',
            edit_history=SimpleNamespace(all=lambda: [edit]),
            get_display_name=lambda: 'Visitor Name',
        )
        self.query = self.LogQuery([log])

    def test_list_shows_snapshot_edit_badge_and_edit_history(self):
        request = self.factory.get('/logs/?edited=edited')
        request.user = self.user

        with (
            patch('apps.logs.views.VehicleLog.objects.select_related', return_value=self.query),
            patch('apps.logs.views.attach_blacklist_metadata'),
        ):
            response = log_list(request)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'See Snapshot')
        self.assertContains(response, 'https://media.example/ABC1234.jpg')
        self.assertContains(response, 'Edited')
        self.assertContains(response, 'See Edit Logs')
        self.assertContains(response, 'openEditHistoryModal(12,')
        self.assertContains(response, 'id="edit-history-modal"')
        self.assertContains(response, 'OLD1234')
        self.assertContains(response, 'ABC1234')
        self.assertContains(response, 'value="edited" selected')
        self.assertIn({'edit_history__isnull': False}, self.query.filters)

    def test_list_hides_snapshot_action_when_log_has_no_snapshot(self):
        self.query[0].snapshot = None
        self.query[0].has_edits = False
        request = self.factory.get('/logs/?edited=not_edited')
        request.user = self.user

        with (
            patch('apps.logs.views.VehicleLog.objects.select_related', return_value=self.query),
            patch('apps.logs.views.attach_blacklist_metadata'),
        ):
            response = log_list(request)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'See Snapshot')
        self.assertContains(response, 'See Edit Logs')
        self.assertContains(response, 'No edit history has been recorded for this log.')
        self.assertIn({'edit_history__isnull': True}, self.query.filters)
        self.assertContains(response, 'value="not_edited" selected')

    def test_pagination_shows_current_page_and_preserves_filters(self):
        self.query = self.LogQuery([self.query[0]] * 21)
        request = self.factory.get(
            '/logs/?page=2&plate=ABC&entry_type=VISITOR&status=TIME_IN&edited=edited'
            '&date_from=2026-11-03&date_to=2026-11-04'
        )
        request.user = self.user

        with (
            patch('apps.logs.views.VehicleLog.objects.select_related', return_value=self.query),
            patch('apps.logs.views.attach_blacklist_metadata'),
        ):
            response = log_list(request)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Showing page 2 of 3')
        self.assertContains(response, 'data-open-page-number')
        self.assertContains(response, 'id="pagination-page-modal"')
        self.assertContains(response, 'max="3" value="2"')
        self.assertContains(response, 'window.location.href')
        self.assertContains(response, "url.searchParams.set('page'")

    def test_saving_without_changes_does_not_create_edit_history(self):
        user = SimpleNamespace(
            is_authenticated=True,
            is_resident=lambda: False,
        )
        log = SimpleNamespace(
            pk=12,
            plate_number='ABC1234',
            entry_type=VehicleLog.TYPE_VISITOR,
            status=VehicleLog.STATUS_IN,
            resident_name='',
            visitor_name='Visitor Name',
            save=Mock(),
        )
        form = Mock()
        form.is_valid.return_value = True
        form.save.return_value = log
        request = RequestFactory().post('/logs/12/edit/', {'next': '/logs/'})
        request.user = user

        with (
            patch('apps.logs.views.get_object_or_404', return_value=log),
            patch('apps.logs.views.LogEditForm', return_value=form),
            patch('apps.logs.views.VehicleLogEditHistory.objects.create') as create_history,
            patch('apps.logs.views.record_user_activity'),
            patch('apps.logs.views.transaction.atomic', return_value=nullcontext()),
            patch('apps.logs.views.messages.info') as info_message,
        ):
            response = log_edit(request, 12)

        self.assertEqual(response.status_code, 302)
        create_history.assert_not_called()
        info_message.assert_called_once_with(request, 'No changes were detected for log #12.')


class VideoGalleryTests(SimpleTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.recordings_dir = Path(self.temp_dir.name)
        self.override = override_settings(
            ANPR_RECORDINGS_DIR=self.recordings_dir,
            STATICFILES_STORAGE='django.contrib.staticfiles.storage.StaticFilesStorage',
        )
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.factory = RequestFactory()
        self.video_records = patch('apps.logs.views.VideoRecording.objects.all', return_value=[])
        self.video_records.start()
        self.addCleanup(lambda: self.video_records.stop())
        self.user = SimpleNamespace(
            is_authenticated=True,
            is_resident=lambda: False,
            is_admin=lambda: False,
            is_guard=lambda: True,
            username='test-guard',
            first_name='Test',
            role='GUARD',
            get_full_name=lambda: 'Test Guard',
            get_role_display=lambda: 'Security Guard',
        )

    def _request(self, path):
        request = self.factory.get(path)
        request.user = self.user
        request.resolver_match = SimpleNamespace(url_name='video_gallery', namespace='')
        return request

    def test_video_gallery_renders_local_recording_metadata(self):
        recording = self.recordings_dir / 'vehicle_entry.mp4'
        recording.write_bytes(b'local-video')
        recording.with_suffix('.jpg').write_bytes(b'jpeg-thumbnail')
        recording.with_suffix('.json').write_text(json.dumps({
            'camera_role': 'ENTRY_CAM',
            'started_at': '2026-10-07T03:00:00',
            'duration_seconds': 4.2,
            'plates': [{'plate': 'ABC1234'}],
        }), encoding='utf-8')

        response = video_gallery(self._request(reverse('video_gallery')))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'vehicle_entry.mp4')
        self.assertContains(response, 'ABC1234')
        self.assertContains(response, reverse('recording_file', args=['vehicle_entry.mp4']))
        self.assertContains(response, reverse('recording_thumbnail', args=['vehicle_entry.mp4']))
        self.assertContains(response, reverse('recording_download', args=['vehicle_entry.mp4']))
        self.assertContains(response, 'data-media-preview')
        self.assertContains(response, 'media-preview-modal')
        self.assertContains(response, 'Play recording')
        self.assertNotContains(response, reverse('video_archive', args=[1]))

    def test_video_gallery_pagination_shows_current_page_and_preserves_filters(self):
        for index in range(25):
            recording = self.recordings_dir / f'vehicle_entry_{index:02}.mp4'
            recording.write_bytes(b'local-video')
            recording.with_suffix('.json').write_text(json.dumps({
                'camera_role': 'ENTRY_CAM',
                'plates': [],
            }), encoding='utf-8')

        class RecordingQuery(list):
            def filter(self, *_args, **_kwargs):
                return self

        with patch(
            'apps.logs.views.VideoRecording.objects.all',
            return_value=RecordingQuery([]),
        ):
            response = video_gallery(self._request(
                reverse('video_gallery') + '?q=vehicle&camera=ENTRY_CAM&page=2'
            ))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Showing page 2 of 3')
        self.assertContains(response, 'data-open-page-number')
        self.assertContains(response, 'id="pagination-page-modal"')
        self.assertContains(response, 'max="3" value="2"')

    def test_video_gallery_renders_cloud_recordings(self):
        cloud_recording = SimpleNamespace(
            pk=12,
            source_filename='hosted_entry.mp4',
            camera_role='ENTRY_CAM',
            get_camera_role_display=lambda: 'Entry Camera',
            plates=[{'plate': 'ABC1234'}],
            started_at=None,
            duration_seconds=4.2,
            size_bytes=1024,
            uploaded_at=datetime.datetime(2026, 10, 7, 3, 0, tzinfo=datetime.timezone.utc),
            video=SimpleNamespace(url='https://media.example/hosted_entry.mp4'),
        )
        self.video_records.stop()
        self.video_records = patch(
            'apps.logs.views.VideoRecording.objects.all',
            return_value=[cloud_recording],
        )
        self.video_records.start()

        response = video_gallery(self._request(reverse('video_gallery')))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'hosted_entry.mp4')
        self.assertContains(response, 'ABC1234')
        self.assertContains(response, 'https://media.example/hosted_entry.mp4')
        self.assertContains(response, 'data-preview-type="video"')
        self.assertContains(response, 'media-preview-modal')
        self.assertContains(response, reverse('video_archive', args=[12]))
        self.assertContains(response, 'badge shrink-0 whitespace-nowrap')

    def test_recording_file_serves_only_mp4_in_recordings_directory(self):
        recording = self.recordings_dir / 'clip.mp4'
        recording.write_bytes(b'local-video')

        response = recording_file(self._request('/logs/videos/clip.mp4/'), 'clip.mp4')

        self.assertEqual(response['Content-Type'], 'video/mp4')
        self.assertEqual(b''.join(response.streaming_content), b'local-video')

    def test_recording_file_rejects_path_traversal(self):
        with self.assertRaises(Http404):
            recording_file(self._request('/logs/videos/../outside.mp4/'), '../outside.mp4')

    def test_recording_thumbnail_serves_local_jpeg_companion(self):
        thumbnail = self.recordings_dir / 'clip.jpg'
        thumbnail.write_bytes(b'jpeg-thumbnail')

        response = recording_thumbnail(
            self._request('/logs/videos/clip.mp4/thumbnail/'),
            'clip.mp4',
        )

        self.assertEqual(response['Content-Type'], 'image/jpeg')
        self.assertEqual(b''.join(response.streaming_content), b'jpeg-thumbnail')

    def test_local_recording_download_is_an_attachment(self):
        recording = self.recordings_dir / 'clip.mp4'
        recording.write_bytes(b'local-video')

        with patch(
            'apps.logs.views.VideoRecording.objects.filter',
            return_value=SimpleNamespace(first=lambda: None),
        ):
            response = recording_download(self._request('/logs/videos/clip.mp4/download/'), 'clip.mp4')

        self.assertEqual(response['Content-Type'], 'video/mp4')
        self.assertEqual(response['Content-Disposition'], 'attachment; filename="clip.mp4"')
        self.assertEqual(b''.join(response.streaming_content), b'local-video')

    @override_settings(
        USE_CLOUDINARY=True,
        CLOUDINARY_CLOUD_NAME='test-cloud',
        CLOUDINARY_API_KEY='test-key',
        CLOUDINARY_API_SECRET='test-secret',
    )
    def test_cloud_recording_download_streams_playable_video_as_attachment(self):
        storage = VideoRecording._meta.get_field('video').storage
        cloud_recording = SimpleNamespace(
            source_filename='hosted_entry.mp4',
            video=SimpleNamespace(
                name='recordings/hosted_entry',
                storage=storage,
                url='https://media.example/hosted_entry_h264.mp4',
            ),
        )
        upstream_response = SimpleNamespace(
            headers={'Content-Length': '10'},
            iter_content=Mock(return_value=iter([b'video', b'-data'])),
            raise_for_status=Mock(),
            close=Mock(),
        )
        with (
            patch('apps.logs.views.VideoRecording.objects.filter') as filter_recordings,
            patch('apps.logs.views.requests.get', return_value=upstream_response) as get_video,
        ):
            filter_recordings.return_value.first.return_value = cloud_recording
            response = recording_download(
                self._request('/logs/videos/hosted_entry.mp4/download/'),
                'hosted_entry.mp4',
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'video/mp4')
        self.assertEqual(
            response['Content-Disposition'],
            "attachment; filename*=UTF-8''hosted_entry.mp4",
        )
        self.assertEqual(response['Content-Length'], '10')
        self.assertEqual(b''.join(response.streaming_content), b'video-data')
        get_video.assert_called_once_with(
            'https://media.example/hosted_entry_h264.mp4',
            stream=True,
            timeout=(10, 60),
        )
        upstream_response.close.assert_called_once()

    def test_alert_gallery_renders_snapshot_and_clip_links(self):
        alert = SimpleNamespace(
            pk=14,
            snapshot=SimpleNamespace(url='https://media.example/alert.jpg'),
            recording=SimpleNamespace(video=SimpleNamespace(url='https://media.example/clip.mp4')),
            camera_role='ENTRY_CAM',
            get_camera_role_display=lambda: 'Entry Camera',
            reason='Vehicle detected but plate could not be recognized',
            created_at=datetime.datetime(2026, 10, 7, 3, 0, tzinfo=datetime.timezone.utc),
        )
        alerts = patch(
            'apps.logs.views.UnrecognizedPlateAlert.objects.select_related',
            return_value=SimpleNamespace(all=lambda: [alert]),
        )
        alerts.start()
        self.addCleanup(alerts.stop)

        response = alert_gallery(self._request(reverse('alert_gallery')))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Plate not recognized')
        self.assertContains(response, 'https://media.example/alert.jpg')
        self.assertContains(response, 'https://media.example/clip.mp4')
        self.assertContains(response, 'data-preview-type="image"')
        self.assertContains(response, 'data-preview-type="video"')
        self.assertContains(response, 'media-preview-modal')
        self.assertContains(response, reverse('alert_archive', args=[14]))
        self.assertNotContains(response, 'target="_blank"')
        self.assertContains(response, 'badge shrink-0 whitespace-nowrap')

    def test_alert_gallery_pagination_shows_current_page_and_preserves_camera_filter(self):
        alert = SimpleNamespace(
            pk=14,
            snapshot=None,
            recording=SimpleNamespace(video=SimpleNamespace(url='https://media.example/clip.mp4')),
            camera_role='ENTRY_CAM',
            get_camera_role_display=lambda: 'Entry Camera',
            reason='Vehicle detected but plate could not be recognized',
            created_at=datetime.datetime(2026, 10, 7, 3, 0, tzinfo=datetime.timezone.utc),
        )
        class AlertQuery(list):
            def filter(self, **_kwargs):
                return self

        alerts = patch(
            'apps.logs.views.UnrecognizedPlateAlert.objects.select_related',
            return_value=SimpleNamespace(all=lambda: AlertQuery([alert] * 37)),
        )
        with alerts:
            response = alert_gallery(self._request(
                reverse('alert_gallery') + '?camera=ENTRY_CAM&page=2'
            ))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Showing page 2 of 3')
        self.assertContains(response, 'data-open-page-number')
        self.assertContains(response, 'id="pagination-page-modal"')
        self.assertContains(response, 'max="3" value="2"')

    def test_snapshot_gallery_renders_uncropped_in_page_preview(self):
        class SnapshotQuery:
            def __init__(self, items):
                self.items = items

            def filter(self, **kwargs):
                return self

            def exclude(self, **kwargs):
                return self

            def order_by(self, *args):
                return self

            def count(self):
                return len(self.items)

            def __getitem__(self, item):
                return self.items[item]

        log = SimpleNamespace(
            pk=13,
            snapshot=SimpleNamespace(url='https://media.example/plate.jpg'),
            plate_number='ABC1234',
            get_entry_type_display=lambda: 'Visitor',
            get_status_display=lambda: 'Time In',
            get_camera_role_display=lambda: 'Entry Camera',
            local_time=datetime.datetime(2026, 10, 7, 3, 0, tzinfo=datetime.timezone.utc),
        )
        with patch(
            'apps.logs.views.VehicleLog.objects.select_related',
            return_value=SnapshotQuery([log] * 37),
        ):
            response = snapshot_gallery(self._request(
                reverse('snapshot_gallery') + '?page=2'
            ))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Showing page 2 of 3')
        self.assertContains(response, 'data-open-page-number')
        self.assertContains(response, 'id="pagination-page-modal"')
        self.assertContains(response, 'max="3" value="2"')
        self.assertContains(response, 'https://media.example/plate.jpg')
        self.assertContains(response, 'data-media-preview')
        self.assertContains(response, 'object-contain')
        self.assertContains(response, 'media-preview-modal')
        self.assertContains(response, reverse('snapshot_archive', args=[13]))
        self.assertNotContains(response, 'target="_blank"')

    @override_settings(
        USE_CLOUDINARY=True,
        CLOUDINARY_CLOUD_NAME='test-cloud',
        CLOUDINARY_API_KEY='test-key',
        CLOUDINARY_API_SECRET='test-secret',
    )
    def test_video_field_uses_cloudinary_video_resource_type(self):
        storage = VideoRecording._meta.get_field('video').storage

        with patch(
            'cloudinary.utils.cloudinary_url',
            return_value=('https://media.example/hosted_entry_h264.mp4', {}),
        ) as build_url:
            url = storage.url('recordings/hosted_entry.mp4')

        self.assertEqual(url, 'https://media.example/hosted_entry_h264.mp4')
        self.assertEqual(build_url.call_args.kwargs['resource_type'], 'video')
        self.assertEqual(build_url.call_args.kwargs['format'], 'mp4')
        self.assertEqual(build_url.call_args.kwargs['video_codec'], 'h264')


class MediaArchiveActionTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user = SimpleNamespace(
            is_authenticated=True,
            is_resident=lambda: False,
        )

    def test_media_models_are_registered_in_archive_categories(self):
        self.assertIs(ARCHIVE_REGISTRY['snapshots']['model'], VehicleLog)
        self.assertIs(ARCHIVE_REGISTRY['videos']['model'], VideoRecording)
        self.assertIs(ARCHIVE_REGISTRY['alerts']['model'], UnrecognizedPlateAlert)

    def test_snapshot_archive_archives_associated_vehicle_log(self):
        item = SimpleNamespace(archive=Mock())
        request = self.factory.post(
            '/logs/snapshots/13/archive/',
            {'next': '/logs/snapshots/?camera=ENTRY_CAM'},
        )
        request.user = self.user

        with (
            patch('apps.logs.views.get_object_or_404', return_value=item) as get_item,
            patch('apps.logs.views.messages.success'),
        ):
            response = snapshot_archive(request, 13)

        get_item.assert_called_once_with(
            VehicleLog, pk=13, snapshot__isnull=False, snapshot__gt='',
        )
        item.archive.assert_called_once_with(user=self.user)
        self.assertEqual(response.url, '/logs/snapshots/?camera=ENTRY_CAM')

    def test_video_archive_archives_database_recording(self):
        item = SimpleNamespace(archive=Mock())
        request = self.factory.post('/logs/videos/recordings/12/archive/')
        request.user = self.user

        with (
            patch('apps.logs.views.get_object_or_404', return_value=item),
            patch('apps.logs.views.messages.success'),
        ):
            response = video_archive(request, 12)

        item.archive.assert_called_once_with(user=self.user)
        self.assertEqual(response.url, '/logs/videos/')

    def test_alert_archive_archives_alert_without_deleting_recording(self):
        item = SimpleNamespace(archive=Mock())
        request = self.factory.post('/logs/alerts/14/archive/')
        request.user = self.user

        with (
            patch('apps.logs.views.get_object_or_404', return_value=item),
            patch('apps.logs.views.messages.success'),
        ):
            response = alert_archive(request, 14)

        item.archive.assert_called_once_with(user=self.user)
        self.assertEqual(response.url, '/logs/alerts/')

    def test_resident_cannot_archive_media(self):
        self.user.is_resident = lambda: True
        request = self.factory.post('/logs/alerts/14/archive/')
        request.user = self.user

        with (
            patch('apps.logs.views.get_object_or_404') as get_item,
            patch('apps.logs.views.messages.error') as error_message,
        ):
            response = alert_archive(request, 14)

        get_item.assert_not_called()
        error_message.assert_called_once_with(request, 'Access denied.')
        self.assertEqual(response.url, '/dashboard/resident/')
