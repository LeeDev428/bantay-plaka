import datetime
import json
import logging
from pathlib import Path
from urllib.parse import quote

from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.shortcuts import render, redirect, get_object_or_404
from django.core.paginator import Paginator
from django.http import FileResponse, Http404, HttpResponse, StreamingHttpResponse
from django.urls import reverse
from django.utils import timezone
import requests

from apps.audit.models import UserActivity
from apps.audit.services import record_user_activity
from apps.logs.models import VehicleLog, VehicleLogEditHistory, VideoRecording, UnrecognizedPlateAlert
from apps.logs.forms import ManualLogForm, LogEditForm
from apps.logs.services import broadcast_log, attach_blacklist_metadata
from apps.residents.models import Vehicle
from apps.visitors.models import BlacklistEntry, Visitor

logger = logging.getLogger(__name__)


def resolve_plate(plate_number: str) -> dict:
    """Check if the plate belongs to a registered resident vehicle or a known visitor."""
    try:
        vehicle = Vehicle.objects.select_related('resident').get(
            plate_number__iexact=plate_number,
            is_approved=True,
        )
        return {
            'entry_type': VehicleLog.TYPE_RESIDENT,
            'resident_name': vehicle.resident.full_name,
            'visitor_name': '',
        }
    except Vehicle.DoesNotExist:
        pass

    # Check known visitors with this plate to persist their name.
    known_visitor = (
        Visitor.objects
        .filter(plate_number__iexact=plate_number)
        .order_by('-created_at')
        .first()
    )
    if known_visitor:
        return {
            'entry_type': VehicleLog.TYPE_VISITOR,
            'resident_name': '',
            'visitor_name': known_visitor.full_name,
        }

    return {
        'entry_type': VehicleLog.TYPE_VISITOR,
        'resident_name': '',
        'visitor_name': '',
    }


@login_required
def manual_entry(request):
    if request.user.is_resident():
        messages.error(request, 'Access denied.')
        return redirect('resident_dashboard')

    form = ManualLogForm()
    if request.method == 'POST':
        form = ManualLogForm(request.POST)
        if form.is_valid():
            log = form.save(commit=False)
            blacklist_entry = BlacklistEntry.objects.filter(
                plate_number__iexact=log.plate_number,
                is_active=True,
            ).first()

            log.source = VehicleLog.SOURCE_MANUAL
            log.logged_by = request.user

            # auto-resolve resident if plate is registered
            resolved = resolve_plate(log.plate_number)
            if resolved['entry_type'] == VehicleLog.TYPE_RESIDENT:
                log.entry_type = VehicleLog.TYPE_RESIDENT
                log.resident_name = log.resident_name or resolved['resident_name']
                log.visitor_name = ''
            elif log.entry_type == VehicleLog.TYPE_RESIDENT:
                log.entry_type = VehicleLog.TYPE_VISITOR
                log.resident_name = ''

            log.save()
            record_user_activity(
                actor=request.user,
                action=UserActivity.ACTION_CREATE,
                summary=f'Manual vehicle log added for {log.plate_number} ({log.get_status_display()})',
                target_type='vehicle log',
                target_id=log.pk,
            )
            broadcast_log(log)
            if blacklist_entry:
                blacklist_note = blacklist_entry.remarks or blacklist_entry.reason or 'Blocklisted plate.'
                messages.warning(
                    request,
                    f'Log entry saved for {log.plate_number}. Plate is on the blocklist: {blacklist_note}'
                )
            else:
                messages.success(request, f'Log entry saved for {log.plate_number}.')
            return redirect('manual_entry')

    recent_logs = VehicleLog.objects.filter(source=VehicleLog.SOURCE_MANUAL).order_by('-timestamp')[:20]
    recent_logs = attach_blacklist_metadata(recent_logs)
    return render(request, 'logs/manual_entry.html', {
        'form': form,
        'recent_logs': recent_logs,
    })


@login_required
def log_list(request):
    if request.user.is_resident():
        messages.error(request, 'Access denied.')
        return redirect('resident_dashboard')

    edit_history = VehicleLogEditHistory.objects.filter(vehicle_log_id=OuterRef('pk'))
    logs_qs = VehicleLog.objects.select_related('logged_by').prefetch_related(
        'edit_history__edited_by',
    ).annotate(
        has_edits=Exists(edit_history),
    ).order_by('-timestamp')

    # filters
    q = request.GET.get('q', '').strip()
    plate_q = request.GET.get('plate', '').strip()
    entry_type_q = request.GET.get('entry_type', '').strip()
    status_q = request.GET.get('status', '').strip()
    edited_q = request.GET.get('edited', '').strip()
    date_from_q = request.GET.get('date_from', '').strip()
    date_to_q = request.GET.get('date_to', '').strip()

    if q:
        logs_qs = logs_qs.filter(
            Q(plate_number__icontains=q)
            | Q(resident_name__icontains=q)
            | Q(visitor_name__icontains=q)
        )
    if plate_q:
        logs_qs = logs_qs.filter(plate_number__icontains=plate_q)
    if entry_type_q:
        logs_qs = logs_qs.filter(entry_type=entry_type_q)
    if status_q:
        logs_qs = logs_qs.filter(status=status_q)
    if edited_q == 'edited':
        logs_qs = logs_qs.filter(edit_history__isnull=False).distinct()
    elif edited_q == 'not_edited':
        logs_qs = logs_qs.filter(edit_history__isnull=True)
    else:
        edited_q = ''
    tz = timezone.get_current_timezone()
    if date_from_q:
        try:
            d = datetime.date.fromisoformat(date_from_q)
            day_start = timezone.make_aware(datetime.datetime.combine(d, datetime.time.min), tz)
            logs_qs = logs_qs.filter(timestamp__gte=day_start)
        except ValueError:
            pass
    if date_to_q:
        try:
            d = datetime.date.fromisoformat(date_to_q)
            day_end = timezone.make_aware(datetime.datetime.combine(d, datetime.time.min), tz) + datetime.timedelta(days=1)
            logs_qs = logs_qs.filter(timestamp__lt=day_end)
        except ValueError:
            pass

    paginator = Paginator(logs_qs, 10)
    page = request.GET.get('page', 1)
    logs = paginator.get_page(page)
    attach_blacklist_metadata(logs.object_list)

    return render(request, 'logs/log_list.html', {
        'logs': logs,
        'q': q,
        'plate_q': plate_q,
        'entry_type_q': entry_type_q,
        'status_q': status_q,
        'edited_q': edited_q,
        'date_from_q': date_from_q,
        'date_to_q': date_to_q,
    })


@login_required
def snapshot_gallery(request):
    if request.user.is_resident():
        messages.error(request, 'Access denied.')
        return redirect('resident_dashboard')

    q = request.GET.get('q', '').strip()
    camera_q = request.GET.get('camera', '').strip().upper()
    status_q = request.GET.get('status', '').strip().upper()
    date_from_q = request.GET.get('date_from', '').strip()
    date_to_q = request.GET.get('date_to', '').strip()

    snapshots_qs = VehicleLog.objects.select_related('logged_by').filter(
        snapshot__isnull=False,
    ).exclude(snapshot='').order_by('-timestamp')

    if q:
        snapshots_qs = snapshots_qs.filter(
            Q(plate_number__icontains=q)
            | Q(resident_name__icontains=q)
            | Q(visitor_name__icontains=q)
        )
    if camera_q in {VehicleLog.CAMERA_ROLE_ENTRY, VehicleLog.CAMERA_ROLE_EXIT, VehicleLog.CAMERA_ROLE_UNKNOWN}:
        snapshots_qs = snapshots_qs.filter(camera_role=camera_q)
    else:
        camera_q = ''
    if status_q in {VehicleLog.STATUS_IN, VehicleLog.STATUS_OUT}:
        snapshots_qs = snapshots_qs.filter(status=status_q)
    else:
        status_q = ''

    tz = timezone.get_current_timezone()
    if date_from_q:
        try:
            d = datetime.date.fromisoformat(date_from_q)
            day_start = timezone.make_aware(datetime.datetime.combine(d, datetime.time.min), tz)
            snapshots_qs = snapshots_qs.filter(timestamp__gte=day_start)
        except ValueError:
            date_from_q = ''
    if date_to_q:
        try:
            d = datetime.date.fromisoformat(date_to_q)
            day_end = timezone.make_aware(datetime.datetime.combine(d, datetime.time.min), tz) + datetime.timedelta(days=1)
            snapshots_qs = snapshots_qs.filter(timestamp__lt=day_end)
        except ValueError:
            date_to_q = ''

    paginator = Paginator(snapshots_qs, 18)
    snapshots = paginator.get_page(request.GET.get('page', 1))

    return render(request, 'logs/snapshot_gallery.html', {
        'snapshots': snapshots,
        'q': q,
        'camera_q': camera_q,
        'status_q': status_q,
        'date_from_q': date_from_q,
        'date_to_q': date_to_q,
    })


def _archive_media_record(request, model, pk, label, redirect_name, **filters):
    if request.user.is_resident():
        messages.error(request, 'Access denied.')
        return redirect('resident_dashboard')

    if request.method == 'POST':
        item = get_object_or_404(model, pk=pk, **filters)
        item.archive(user=request.user)
        messages.success(request, f'{label} archived.')
    return redirect(request.POST.get('next') or redirect_name)


@login_required
def snapshot_archive(request, pk):
    return _archive_media_record(
        request, VehicleLog, pk, 'Snapshot', 'snapshot_gallery',
        snapshot__isnull=False,
        snapshot__gt='',
    )


@login_required
def video_archive(request, pk):
    return _archive_media_record(
        request, VideoRecording, pk, 'Recorded video', 'video_gallery',
    )


@login_required
def alert_archive(request, pk):
    return _archive_media_record(
        request, UnrecognizedPlateAlert, pk, 'Alert', 'alert_gallery',
    )


@login_required
def alert_gallery(request):
    if request.user.is_resident():
        messages.error(request, 'Access denied.')
        return redirect('resident_dashboard')

    alerts = UnrecognizedPlateAlert.objects.select_related('recording').all()
    camera_q = request.GET.get('camera', '').strip().upper()
    if camera_q in {VehicleLog.CAMERA_ROLE_ENTRY, VehicleLog.CAMERA_ROLE_EXIT}:
        alerts = alerts.filter(camera_role=camera_q)
    else:
        camera_q = ''

    return render(request, 'logs/alert_gallery.html', {
        'alerts': Paginator(alerts, 18).get_page(request.GET.get('page', 1)),
        'camera_q': camera_q,
    })


@login_required
def video_gallery(request):
    if request.user.is_resident():
        messages.error(request, 'Access denied.')
        return redirect('resident_dashboard')

    recordings_dir = Path(settings.ANPR_RECORDINGS_DIR)
    query = request.GET.get('q', '').strip().lower()
    camera_q = request.GET.get('camera', '').strip().upper()
    if camera_q not in {VehicleLog.CAMERA_ROLE_ENTRY, VehicleLog.CAMERA_ROLE_EXIT}:
        camera_q = ''

    recordings = []
    cloud_recordings = VideoRecording.objects.all()
    if camera_q:
        cloud_recordings = cloud_recordings.filter(camera_role=camera_q)
    if query:
        cloud_recordings = cloud_recordings.filter(
            Q(source_filename__icontains=query) | Q(plate_search__icontains=query)
        )

    for recording in cloud_recordings:
        plates = recording.plates if isinstance(recording.plates, list) else []
        plate_numbers = [
            str(event.get('plate', ''))
            for event in plates
            if isinstance(event, dict) and event.get('plate')
        ]
        recordings.append({
            'id': recording.pk,
            'name': recording.source_filename,
            'role': recording.camera_role,
            'role_label': recording.get_camera_role_display(),
            'plates': plate_numbers,
            'started_at': recording.started_at,
            'duration_seconds': recording.duration_seconds,
            'size_bytes': recording.size_bytes,
            'modified_at': recording.uploaded_at,
            'url': recording.video.url,
            'thumbnail_url': recording.thumbnail.url if getattr(recording, 'thumbnail', None) else '',
            'is_cloud': True,
        })

    if recordings_dir.is_dir():
        for path in recordings_dir.glob('*.mp4'):
            if not path.is_file():
                continue
            if any(item['name'] == path.name for item in recordings):
                continue
            metadata = {}
            metadata_path = path.with_suffix('.json')
            if metadata_path.is_file():
                try:
                    loaded_metadata = json.loads(metadata_path.read_text(encoding='utf-8'))
                    if isinstance(loaded_metadata, dict):
                        metadata = loaded_metadata
                except (OSError, json.JSONDecodeError) as exc:
                    logger.warning("Could not read recording metadata %s: %s", metadata_path, exc)

            role = str(metadata.get('camera_role', '')).upper()
            if role not in {VehicleLog.CAMERA_ROLE_ENTRY, VehicleLog.CAMERA_ROLE_EXIT}:
                role = VehicleLog.CAMERA_ROLE_UNKNOWN
            plates = metadata.get('plates', [])
            plate_numbers = [
                str(event.get('plate', ''))
                for event in plates
                if isinstance(event, dict) and event.get('plate')
            ] if isinstance(plates, list) else []

            if camera_q and role != camera_q:
                continue
            if query and query not in path.name.lower() and not any(
                query in plate.lower() for plate in plate_numbers
            ):
                continue

            stat = path.stat()
            recordings.append({
                'name': path.name,
                'role': role,
                'role_label': dict(VehicleLog.CAMERA_ROLE_CHOICES).get(role, role),
                'plates': plate_numbers,
                'started_at': metadata.get('started_at', ''),
                'duration_seconds': metadata.get('duration_seconds'),
                'size_bytes': stat.st_size,
                'modified_at': timezone.make_aware(
                    datetime.datetime.fromtimestamp(stat.st_mtime),
                    timezone.get_current_timezone(),
                ),
                'url': reverse('recording_file', args=[path.name]),
                'thumbnail_url': reverse('recording_thumbnail', args=[path.name])
                if path.with_suffix('.jpg').is_file() else '',
                'is_cloud': False,
            })

    recordings.sort(key=lambda item: item['modified_at'], reverse=True)
    page = Paginator(recordings, 12).get_page(request.GET.get('page', 1))
    return render(request, 'logs/video_gallery.html', {
        'recordings': page,
        'q': request.GET.get('q', '').strip(),
        'camera_q': camera_q,
    })


@login_required
def recording_file(request, filename: str):
    if request.user.is_resident():
        raise Http404
    if Path(filename).name != filename or Path(filename).suffix.lower() != '.mp4':
        raise Http404

    recordings_dir = Path(settings.ANPR_RECORDINGS_DIR).resolve()
    recording_path = (recordings_dir / filename).resolve()
    if recording_path.parent != recordings_dir or not recording_path.is_file():
        raise Http404
    return FileResponse(recording_path.open('rb'), content_type='video/mp4')


@login_required
def recording_thumbnail(request, filename: str):
    if request.user.is_resident():
        raise Http404
    if Path(filename).name != filename or Path(filename).suffix.lower() != '.mp4':
        raise Http404

    recordings_dir = Path(settings.ANPR_RECORDINGS_DIR).resolve()
    thumbnail_path = (recordings_dir / Path(filename).with_suffix('.jpg')).resolve()
    if thumbnail_path.parent != recordings_dir or not thumbnail_path.is_file():
        raise Http404
    return FileResponse(thumbnail_path.open('rb'), content_type='image/jpeg')


@login_required
def recording_download(request, filename: str):
    if request.user.is_resident():
        raise Http404
    if Path(filename).name != filename or Path(filename).suffix.lower() != '.mp4':
        raise Http404

    recording = VideoRecording.objects.filter(source_filename=filename).first()
    if recording:
        storage = recording.video.storage
        backend = getattr(storage, 'backend', storage)
        from cloudinary_storage.storage import VideoMediaCloudinaryStorage

        if isinstance(backend, VideoMediaCloudinaryStorage):
            upstream_response: requests.Response | None = None
            try:
                upstream_response = requests.get(
                    recording.video.url,
                    stream=True,
                    timeout=(10, 60),
                )
                upstream_response.raise_for_status()
            except requests.exceptions.RequestException:
                if upstream_response is not None:
                    upstream_response.close()
                logger.exception("Could not retrieve Cloudinary recording %s for download", filename)
                return HttpResponse('Video download is temporarily unavailable.', status=502)

            def stream_video():
                assert upstream_response is not None
                try:
                    yield from upstream_response.iter_content(chunk_size=64 * 1024)
                finally:
                    upstream_response.close()

            response = StreamingHttpResponse(stream_video(), content_type='video/mp4')
            response['Content-Disposition'] = f"attachment; filename*=UTF-8''{quote(filename, safe='')}"
            content_length = upstream_response.headers.get('Content-Length')
            if content_length:
                response['Content-Length'] = content_length
            return response

        return FileResponse(
            recording.video.open('rb'),
            as_attachment=True,
            filename=filename,
            content_type='video/mp4',
        )

    recordings_dir = Path(settings.ANPR_RECORDINGS_DIR).resolve()
    recording_path = (recordings_dir / filename).resolve()
    if recording_path.parent != recordings_dir or not recording_path.is_file():
        raise Http404
    return FileResponse(
        recording_path.open('rb'),
        as_attachment=True,
        filename=filename,
        content_type='video/mp4',
    )


@login_required
def log_edit(request, pk):
    if request.user.is_resident():
        messages.error(request, 'Access denied.')
        return redirect('resident_dashboard')

    log = get_object_or_404(VehicleLog, pk=pk)
    if request.method == 'POST':
        form = LogEditForm(request.POST, instance=log)
        tracked_fields = {
            'plate_number': 'Plate Number',
            'entry_type': 'Entry Type',
            'status': 'Status',
            'resident_name': 'Resident Name',
            'visitor_name': 'Visitor Name',
        }
        previous_values = {
            field_name: getattr(log, field_name)
            for field_name in tracked_fields
        }
        if form.is_valid():
            updated_log = form.save(commit=False)
            if updated_log.entry_type == VehicleLog.TYPE_RESIDENT:
                updated_log.visitor_name = ''
            else:
                updated_log.resident_name = ''

            choice_labels = {
                'entry_type': dict(VehicleLog.ENTRY_TYPE_CHOICES),
                'status': dict(VehicleLog.STATUS_CHOICES),
            }
            changes = {}
            for field_name, label in tracked_fields.items():
                old_value = previous_values[field_name]
                new_value = getattr(updated_log, field_name)
                if old_value == new_value:
                    continue
                changes[label] = {
                    'old': choice_labels.get(field_name, {}).get(old_value, old_value),
                    'new': choice_labels.get(field_name, {}).get(new_value, new_value),
                }

            with transaction.atomic():
                updated_log.save()
                if changes:
                    VehicleLogEditHistory.objects.create(
                        vehicle_log=updated_log,
                        edited_by=request.user,
                        changes=changes,
                    )
                    record_user_activity(
                        actor=request.user,
                        action=UserActivity.ACTION_UPDATE,
                        summary=f'Edited vehicle log #{pk} for {updated_log.plate_number}',
                        target_type='vehicle log',
                        target_id=pk,
                        details={'changes': changes},
                    )
            if changes:
                messages.success(request, f'Log #{pk} updated successfully.')
            else:
                messages.info(request, f'No changes were detected for log #{pk}.')
        else:
            messages.error(request, 'Failed to update log. Please check the fields.')
    return redirect(request.POST.get('next', 'log_list'))


@login_required
def log_delete(request, pk):
    if request.user.is_resident():
        messages.error(request, 'Access denied.')
        return redirect('resident_dashboard')

    log = get_object_or_404(VehicleLog, pk=pk)
    if request.method == 'POST':
        log.archive(user=request.user)
        record_user_activity(
            actor=request.user,
            action=UserActivity.ACTION_ARCHIVE,
            summary=f'Archived vehicle log for {log.plate_number}',
            target_type='vehicle log',
            target_id=pk,
        )
        messages.success(request, f'Log #{pk} archived.')
    return redirect(request.POST.get('next', 'log_list'))
