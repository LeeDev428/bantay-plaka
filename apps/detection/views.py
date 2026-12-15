from django.http import JsonResponse
from django.http import StreamingHttpResponse
from django.http import HttpResponse
from django.shortcuts import render
from django.views.decorators.csrf import csrf_exempt
from django.conf import settings
from django.core.files.base import ContentFile
from django.contrib.auth.decorators import login_required
from django.db import transaction
import json
import base64
import binascii
import logging
import time
import os
import threading
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse, unquote

try:
    import cv2
except Exception:
    cv2 = None
import requests
from requests.auth import HTTPDigestAuth, HTTPBasicAuth

from apps.logs.models import VehicleLog, CameraFeedSnapshot, VideoRecording, UnrecognizedPlateAlert
from apps.logs.services import broadcast_log, broadcast_blacklist_alert, broadcast_unrecognized_plate_alert
from apps.logs.views import resolve_plate
from apps.visitors.models import BlacklistEntry
from django.utils import timezone

logger = logging.getLogger(__name__)

_FRAME_CACHE: dict[str, tuple[bytes, float]] = {}
_FRAME_CACHE_LOCK = threading.Lock()
_CAMERA_WORKERS: dict[str, threading.Thread] = {}
_CAMERA_WORKERS_LOCK = threading.Lock()
_LAST_LIVE_SNAPSHOT_PERSIST_TS: dict[str, float] = {}
_LAST_LIVE_SNAPSHOT_PERSIST_LOCK = threading.Lock()
_PLATE_INGEST_LOCK = threading.Lock()
MIN_GLOBAL_PLATE_RELOG_SECONDS = 30
MAX_FRESH_CACHE_SECONDS = 1.5
MAX_RECORDING_UPLOAD_BYTES = 200 * 1024 * 1024
LIVE_HEARTBEAT_PERSIST_SECONDS = max(
    5.0,
    float(getattr(settings, 'LIVE_HEARTBEAT_PERSIST_SECONDS', 12.0) or 12.0),
)
CAMERA_WORKER_MAX_WIDTH = max(480, int(getattr(settings, 'CAMERA_STREAM_MAX_WIDTH', 720) or 720))
CAMERA_WORKER_JPEG_QUALITY = min(90, max(45, int(getattr(settings, 'CAMERA_STREAM_JPEG_QUALITY', 70) or 70)))
CAMERA_STREAM_POLL_SLEEP_SECONDS = max(
    0.01,
    float(getattr(settings, 'CAMERA_STREAM_POLL_SLEEP_SECONDS', 0.03) or 0.03),
)


def _cv2_available() -> bool:
    return cv2 is not None


def _open_capture_fast(rtsp_url: str):
    """Open RTSP capture with short open/read timeouts to avoid request hangs."""
    open_timeout = int(getattr(cv2, 'CAP_PROP_OPEN_TIMEOUT_MSEC', 53))
    read_timeout = int(getattr(cv2, 'CAP_PROP_READ_TIMEOUT_MSEC', 54))
    try:
        return cv2.VideoCapture(
            rtsp_url,
            cv2.CAP_FFMPEG,
            [open_timeout, 2000, read_timeout, 2000],
        )
    except Exception:
        cap = cv2.VideoCapture(rtsp_url, cv2.CAP_FFMPEG)
        try:
            cap.set(open_timeout, 2000)
            cap.set(read_timeout, 2000)
        except Exception:
            pass
        return cap


def _check_api_key(request):
    """
    Validate the ANPR engine API key from the X-Api-Key header.
    The key is set via ANPR_API_KEY in .env / settings.py.
    """
    expected_key = getattr(settings, 'ANPR_API_KEY', None)
    if not expected_key:
        return False
    incoming_key = request.headers.get('X-Api-Key', '')
    return incoming_key == expected_key


def _cloud_media_storage_ready() -> bool:
    return bool(
        getattr(settings, 'USE_CLOUDINARY', False)
        and getattr(settings, 'CLOUDINARY_CLOUD_NAME', '')
        and getattr(settings, 'CLOUDINARY_API_KEY', '')
        and getattr(settings, 'CLOUDINARY_API_SECRET', '')
    )


@csrf_exempt
def ingest_recording(request):
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    if not _check_api_key(request):
        return JsonResponse({'error': 'Unauthorized — invalid or missing API key'}, status=401)

    if not settings.DEBUG and not _cloud_media_storage_ready():
        logger.error('Rejected recording upload: durable Cloudinary media storage is not configured.')
        return JsonResponse({'error': 'Durable media storage is not configured'}, status=503)

    uploaded = request.FILES.get('recording')
    if uploaded is None:
        return JsonResponse({'error': 'recording file required'}, status=400)
    if uploaded.size > MAX_RECORDING_UPLOAD_BYTES:
        return JsonResponse({'error': 'recording exceeds the 200 MB upload limit'}, status=413)

    filename = Path(uploaded.name.replace('\\', '/')).name
    if not filename or Path(filename).suffix.lower() != '.mp4':
        return JsonResponse({'error': 'recording must be an MP4 file'}, status=400)

    camera_role = _normalize_camera_role(request.POST.get('camera_role', ''))
    if camera_role not in {VehicleLog.CAMERA_ROLE_ENTRY, VehicleLog.CAMERA_ROLE_EXIT}:
        return JsonResponse({'error': 'camera_role must be ENTRY_CAM or EXIT_CAM'}, status=400)

    try:
        metadata = json.loads(request.POST.get('metadata', '{}'))
    except json.JSONDecodeError:
        return JsonResponse({'error': 'metadata must be valid JSON'}, status=400)
    if not isinstance(metadata, dict):
        return JsonResponse({'error': 'metadata must be a JSON object'}, status=400)

    existing = VideoRecording.objects.filter(source_filename=filename).first()
    if existing:
        return JsonResponse({'ok': True, 'duplicate': True, 'recording_id': existing.pk})

    try:
        started_at = datetime.fromisoformat(str(metadata['started_at'])) if metadata.get('started_at') else None
    except ValueError:
        return JsonResponse({'error': 'metadata.started_at must be an ISO-8601 datetime'}, status=400)
    if started_at and timezone.is_naive(started_at):
        started_at = timezone.make_aware(started_at, timezone.get_current_timezone())

    try:
        duration_seconds = float(metadata['duration_seconds']) if metadata.get('duration_seconds') is not None else None
    except (TypeError, ValueError):
        return JsonResponse({'error': 'metadata.duration_seconds must be numeric'}, status=400)
    if duration_seconds is not None and duration_seconds < 0:
        return JsonResponse({'error': 'metadata.duration_seconds cannot be negative'}, status=400)

    plates = metadata.get('plates', [])
    if not isinstance(plates, list):
        return JsonResponse({'error': 'metadata.plates must be a list'}, status=400)
    plate_search = ' '.join(
        str(event['plate']) for event in plates
        if isinstance(event, dict) and event.get('plate')
    )
    alert_image = request.FILES.get('alert_snapshot')
    if alert_image is not None and alert_image.size > 10 * 1024 * 1024:
        return JsonResponse({'error': 'alert snapshot exceeds the 10 MB limit'}, status=413)
    if alert_image is not None and Path(alert_image.name).suffix.lower() not in {'.jpg', '.jpeg'}:
        return JsonResponse({'error': 'alert snapshot must be a JPEG image'}, status=400)
    thumbnail = request.FILES.get('thumbnail')
    if thumbnail is not None and thumbnail.size > 10 * 1024 * 1024:
        return JsonResponse({'error': 'recording thumbnail exceeds the 10 MB limit'}, status=413)
    if thumbnail is not None and Path(thumbnail.name).suffix.lower() not in {'.jpg', '.jpeg'}:
        return JsonResponse({'error': 'recording thumbnail must be a JPEG image'}, status=400)

    recording = VideoRecording.objects.create(
        source_filename=filename,
        video=uploaded,
        thumbnail=thumbnail,
        camera_role=camera_role,
        started_at=started_at,
        duration_seconds=duration_seconds,
        size_bytes=uploaded.size,
        plates=plates,
        plate_search=plate_search,
        metadata=metadata,
    )
    alert_created = False
    if metadata.get('unrecognized_plate_alert') is True:
        alert = UnrecognizedPlateAlert.objects.create(
            recording=recording,
            snapshot=alert_image,
            camera_role=camera_role,
        )
        alert_created = True
        broadcast_unrecognized_plate_alert(alert)
        if alert_image is None:
            logger.error(
                'Recording %s requested an unrecognized-plate alert but included no snapshot.',
                filename,
            )

    return JsonResponse({
        'ok': True,
        'recording_id': recording.pk,
        'alert_created': alert_created,
    })


def _normalize_camera_role(camera_role: str) -> str:
    role = (camera_role or '').strip().upper()
    if role in {
        VehicleLog.CAMERA_ROLE_ENTRY,
        VehicleLog.CAMERA_ROLE_EXIT,
        VehicleLog.CAMERA_ROLE_UNKNOWN,
    }:
        return role
    return VehicleLog.CAMERA_ROLE_UNKNOWN


def _update_live_camera_snapshot(camera_role: str, image_bytes: bytes):
    if camera_role not in {VehicleLog.CAMERA_ROLE_ENTRY, VehicleLog.CAMERA_ROLE_EXIT}:
        return
    if not image_bytes:
        return

    snapshot_obj, _ = CameraFeedSnapshot.objects.get_or_create(camera_role=camera_role)
    filename = f'live_{camera_role.lower()}.jpg'
    snapshot_obj.snapshot.save(filename, ContentFile(image_bytes), save=True)


def _next_status_for_plate(plate_number: str, camera_role: str = VehicleLog.CAMERA_ROLE_UNKNOWN) -> str:
    """
    Primary rule:
    - ENTRY_CAM -> TIME_IN
    - EXIT_CAM  -> TIME_OUT

    Fallback rule (UNKNOWN role):
    Strict alternation per plate to prevent duplicate consecutive statuses.
    """
    if camera_role == VehicleLog.CAMERA_ROLE_ENTRY:
        return VehicleLog.STATUS_IN
    if camera_role == VehicleLog.CAMERA_ROLE_EXIT:
        return VehicleLog.STATUS_OUT

    last_log = (
        VehicleLog.objects
        .filter(plate_number__iexact=plate_number)
        .order_by('-timestamp')
        .values_list('status', flat=True)
        .first()
    )
    if last_log == VehicleLog.STATUS_IN:
        return VehicleLog.STATUS_OUT
    return VehicleLog.STATUS_IN


def _camera_rtsp_for_role(camera_role: str) -> str:
    def _normalize_rtsp_url(rtsp_url: str) -> str:
        if not rtsp_url or '://' not in rtsp_url:
            return rtsp_url
        scheme, rest = rtsp_url.split('://', 1)
        if rest.count('@') <= 1:
            return rtsp_url

        userinfo, hostpart = rest.rsplit('@', 1)
        userinfo = userinfo.replace('@', '%40')
        return f'{scheme}://{userinfo}@{hostpart}'

    if camera_role == VehicleLog.CAMERA_ROLE_ENTRY:
        return _normalize_rtsp_url(getattr(settings, 'ENTRY_CAMERA_RTSP', '').strip())
    if camera_role == VehicleLog.CAMERA_ROLE_EXIT:
        return _normalize_rtsp_url(getattr(settings, 'EXIT_CAMERA_RTSP', '').strip())
    return ''


def _heartbeat_source_allowed(camera_role: str, camera_source: str) -> bool:
    source = (camera_source or '').strip()
    source_parts = urlparse(source)
    if source_parts.scheme.lower() not in {'rtsp', 'rtsps'}:
        return bool(getattr(settings, 'ANPR_ALLOW_WEBCAM_HEARTBEATS', False))

    expected_parts = urlparse(_camera_rtsp_for_role(camera_role))
    if not expected_parts.hostname:
        return True
    if not source_parts.hostname:
        return False

    try:
        expected_port = expected_parts.port or (322 if expected_parts.scheme.lower() == 'rtsps' else 554)
        source_port = source_parts.port or (322 if source_parts.scheme.lower() == 'rtsps' else 554)
    except ValueError:
        return False

    return (
        source_parts.scheme.lower() == expected_parts.scheme.lower()
        and source_parts.hostname.casefold() == expected_parts.hostname.casefold()
        and source_port == expected_port
    )


def _rtsp_candidates(rtsp_url: str) -> list[str]:
    urls = [rtsp_url]
    if '/Streaming/Channels/101' in rtsp_url:
        urls.append(rtsp_url.replace('/Streaming/Channels/101', '/Streaming/Channels/102'))
    elif '/Streaming/Channels/102' in rtsp_url:
        urls.append(rtsp_url.replace('/Streaming/Channels/102', '/Streaming/Channels/101'))

    seen = set()
    unique = []
    for u in urls:
        if u and u not in seen:
            unique.append(u)
            seen.add(u)
    return unique


def _mjpeg_frame_stream(rtsp_url: str):
    os.environ['OPENCV_FFMPEG_CAPTURE_OPTIONS'] = 'rtsp_transport;tcp|max_delay;500000|stimeout;5000000'
    candidate_urls = _rtsp_candidates(rtsp_url)
    candidate_idx = 0
    cap = cv2.VideoCapture(candidate_urls[candidate_idx], cv2.CAP_FFMPEG)
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    fail_count = 0
    try:
        if not cap.isOpened():
            switched = False
            for idx, candidate in enumerate(candidate_urls[1:], start=1):
                probe = cv2.VideoCapture(candidate, cv2.CAP_FFMPEG)
                probe.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                if probe.isOpened():
                    cap = probe
                    candidate_idx = idx
                    switched = True
                    break
                probe.release()
            if not switched:
                return

        while True:
            ok, frame = cap.read()
            if not ok:
                fail_count += 1
                if fail_count >= 15:
                    cap.release()
                    time.sleep(0.5)
                    candidate_idx = (candidate_idx + 1) % len(candidate_urls)
                    cap = cv2.VideoCapture(candidate_urls[candidate_idx], cv2.CAP_FFMPEG)
                    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                    fail_count = 0
                time.sleep(0.2)
                continue
            fail_count = 0

            max_width = 960
            if frame.shape[1] > max_width:
                scale = max_width / frame.shape[1]
                frame = cv2.resize(
                    frame,
                    (max_width, int(frame.shape[0] * scale)),
                    interpolation=cv2.INTER_AREA,
                )

            encoded_ok, buffer = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), 75])
            if not encoded_ok:
                continue

            payload = buffer.tobytes()
            yield (
                b'--frame\r\n'
                b'Content-Type: image/jpeg\r\n\r\n' + payload + b'\r\n'
            )
    finally:
        cap.release()


def _cached_mjpeg_stream(camera_role: str, rtsp_url: str):
    _ensure_camera_worker(camera_role, rtsp_url)
    last_ts = 0.0
    while True:
        with _FRAME_CACHE_LOCK:
            cached = _FRAME_CACHE.get(camera_role)

        if cached:
            frame_bytes, ts = cached
            if ts != last_ts:
                last_ts = ts
                yield (
                    b'--frame\r\n'
                    b'Content-Type: image/jpeg\r\n\r\n' + frame_bytes + b'\r\n'
                )

        time.sleep(CAMERA_STREAM_POLL_SLEEP_SECONDS)


def _camera_worker_loop(camera_role: str, rtsp_url: str):
    os.environ['OPENCV_FFMPEG_CAPTURE_OPTIONS'] = (
        'rtsp_transport;tcp|fflags;nobuffer|flags;low_delay|'
        'max_delay;500000|stimeout;5000000|reorder_queue_size;0'
    )
    candidate_urls = _rtsp_candidates(rtsp_url)
    candidate_idx = 0
    cap = _open_capture_fast(candidate_urls[candidate_idx])
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    fail_count = 0

    while True:
        if not cap.isOpened():
            cap.release()
            time.sleep(0.5)
            candidate_idx = (candidate_idx + 1) % len(candidate_urls)
            cap = _open_capture_fast(candidate_urls[candidate_idx])
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            continue

        # Drain a couple of buffered frames so UI stays close to real-time.
        for _ in range(2):
            cap.grab()

        ok, frame = cap.read()
        if not ok or frame is None:
            fail_count += 1
            if fail_count >= 12:
                cap.release()
                time.sleep(0.3)
                candidate_idx = (candidate_idx + 1) % len(candidate_urls)
                cap = _open_capture_fast(candidate_urls[candidate_idx])
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                fail_count = 0
            time.sleep(0.03)
            continue

        fail_count = 0

        max_width = CAMERA_WORKER_MAX_WIDTH
        if frame.shape[1] > max_width:
            scale = max_width / frame.shape[1]
            frame = cv2.resize(
                frame,
                (max_width, int(frame.shape[0] * scale)),
                interpolation=cv2.INTER_AREA,
            )

        encoded_ok, buffer = cv2.imencode(
            '.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), CAMERA_WORKER_JPEG_QUALITY]
        )
        if encoded_ok:
            with _FRAME_CACHE_LOCK:
                _FRAME_CACHE[camera_role] = (buffer.tobytes(), time.time())

        time.sleep(0.008)


def _no_cache_image_response(frame_bytes: bytes, stale: bool = False) -> HttpResponse:
    resp = HttpResponse(frame_bytes, content_type='image/jpeg')
    resp['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    resp['Pragma'] = 'no-cache'
    resp['Expires'] = '0'
    if stale:
        resp['X-Frame-Stale'] = '1'
    return resp


def _ensure_camera_worker(camera_role: str, rtsp_url: str):
    with _CAMERA_WORKERS_LOCK:
        thread = _CAMERA_WORKERS.get(camera_role)
        if thread and thread.is_alive():
            return

        worker = threading.Thread(
            target=_camera_worker_loop,
            args=(camera_role, rtsp_url),
            daemon=True,
            name=f'camera-worker-{camera_role.lower()}',
        )
        worker.start()
        _CAMERA_WORKERS[camera_role] = worker


def _read_single_frame(rtsp_url: str):
    os.environ['OPENCV_FFMPEG_CAPTURE_OPTIONS'] = (
        'rtsp_transport;tcp|fflags;nobuffer|flags;low_delay|'
        'max_delay;500000|stimeout;5000000|reorder_queue_size;0'
    )
    for candidate in _rtsp_candidates(rtsp_url):
        cap = _open_capture_fast(candidate)
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        try:
            if not cap.isOpened():
                continue

            # Skip a couple of frames to improve chance of clean decode.
            for _ in range(3):
                cap.read()

            ok, frame = cap.read()
            if not ok or frame is None:
                continue

            max_width = 960
            if frame.shape[1] > max_width:
                scale = max_width / frame.shape[1]
                frame = cv2.resize(
                    frame,
                    (max_width, int(frame.shape[0] * scale)),
                    interpolation=cv2.INTER_AREA,
                )

            encoded_ok, buffer = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), 65])
            if encoded_ok:
                return buffer.tobytes()
        finally:
            cap.release()
    return None


def _read_camera_http_snapshot(rtsp_url: str):
    parsed = urlparse(rtsp_url)
    if not parsed.hostname:
        return None

    username = unquote(parsed.username or 'admin')
    password = unquote(parsed.password or '')
    channel = '101'
    if '/Streaming/Channels/102' in rtsp_url:
        channel = '102'

    snapshot_url = f'http://{parsed.hostname}/ISAPI/Streaming/channels/{channel}/picture'
    timeout = 1.2

    try:
        resp = requests.get(snapshot_url, auth=HTTPDigestAuth(username, password), timeout=timeout)
        if resp.status_code == 200 and resp.content:
            return resp.content
    except Exception:
        pass

    try:
        resp = requests.get(snapshot_url, auth=HTTPBasicAuth(username, password), timeout=timeout)
        if resp.status_code == 200 and resp.content:
            return resp.content
    except Exception:
        pass

    return None


@login_required
def plate_monitor(request):
    """Fullscreen plate monitor for a second display."""
    latest = VehicleLog.objects.order_by('-timestamp').first()
    return render(request, 'detection/plate_monitor.html', {'latest': latest})


@login_required
def plate_monitor_latest(request):
    """JSON endpoint polled by the plate monitor page for latest log."""
    latest = VehicleLog.objects.order_by('-timestamp').first()
    if not latest:
        return JsonResponse({'plate': None})
    return JsonResponse({
        'plate': latest.plate_number,
        'status': latest.status,
        'entry_type': latest.entry_type,
        'name': latest.resident_name or latest.visitor_name or '',
        'timestamp': latest.timestamp.isoformat(),
    })


@login_required
def camera_preview(request, camera_role: str):
    if not _cv2_available():
        return JsonResponse({'error': 'Camera preview unavailable in this deployment (OpenCV missing).'}, status=503)

    role = _normalize_camera_role(camera_role)
    rtsp_url = _camera_rtsp_for_role(role)
    if role not in {VehicleLog.CAMERA_ROLE_ENTRY, VehicleLog.CAMERA_ROLE_EXIT}:
        return JsonResponse({'error': 'Invalid camera role'}, status=400)
    if not rtsp_url:
        return JsonResponse({'error': f'RTSP URL not configured for {role}'}, status=400)

    response = StreamingHttpResponse(
        _cached_mjpeg_stream(role, rtsp_url),
        content_type='multipart/x-mixed-replace; boundary=frame',
    )
    response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response['Pragma'] = 'no-cache'
    response['Expires'] = '0'
    response['X-Accel-Buffering'] = 'no'
    return response


@login_required
def camera_frame(request, camera_role: str):
    if not _cv2_available():
        return JsonResponse({'error': 'Camera frame unavailable in this deployment (OpenCV missing).'}, status=503)

    role = _normalize_camera_role(camera_role)
    rtsp_url = _camera_rtsp_for_role(role)
    if role not in {VehicleLog.CAMERA_ROLE_ENTRY, VehicleLog.CAMERA_ROLE_EXIT}:
        return JsonResponse({'error': 'Invalid camera role'}, status=400)
    if not rtsp_url:
        return JsonResponse({'error': f'RTSP URL not configured for {role}'}, status=400)

    stale_frame_bytes = None
    with _FRAME_CACHE_LOCK:
        cached = _FRAME_CACHE.get(role)
    if cached:
        frame_bytes, ts = cached
        age = (time.time() - ts)
        if age <= MAX_FRESH_CACHE_SECONDS:
            return _no_cache_image_response(frame_bytes)
        stale_frame_bytes = frame_bytes

    frame = _read_camera_http_snapshot(rtsp_url)
    if frame is None:
        if stale_frame_bytes is not None:
            return _no_cache_image_response(stale_frame_bytes, stale=True)
        return JsonResponse({'error': 'Camera frame unavailable'}, status=503)
    return _no_cache_image_response(frame)


@csrf_exempt
def ingest_plate(request):
    """
    Endpoint called by the ANPR engine when a plate is detected.
    Requires header:  X-Api-Key: <ANPR_API_KEY from .env>
    POST JSON: { "plate_number": "ABC 1234", "camera_role": "ENTRY_CAM|EXIT_CAM|UNKNOWN" }
    Status is camera-role based when role is provided, otherwise auto-toggle fallback is used.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    if not _check_api_key(request):
        return JsonResponse({'error': 'Unauthorized — invalid or missing API key'}, status=401)

    try:
        data = json.loads(request.body)
        plate = data.get('plate_number', '').upper().strip()
        camera_role = _normalize_camera_role(data.get('camera_role', ''))
        snapshot_b64 = (data.get('snapshot_b64', '') or '').strip()

        if not plate:
            return JsonResponse({'error': 'plate_number required'}, status=400)

        with _PLATE_INGEST_LOCK:
            with transaction.atomic():
                recent_logs = (
                    VehicleLog.objects
                    .select_for_update()
                    .filter(
                        source=VehicleLog.SOURCE_CAMERA,
                        plate_number__iexact=plate,
                        camera_role=camera_role,
                    )
                    .order_by('-timestamp')
                )
                last_camera_log = recent_logs.first()
                if last_camera_log is not None:
                    age_sec = (timezone.now() - last_camera_log.timestamp).total_seconds()
                    if age_sec < MIN_GLOBAL_PLATE_RELOG_SECONDS:
                        return JsonResponse(
                            {
                                'ok': True,
                                'skipped': True,
                                'reason': 'debounced',
                                'log_id': last_camera_log.pk,
                                'status': last_camera_log.status,
                                'camera_role': last_camera_log.camera_role,
                            }
                        )

                blacklist_entry = BlacklistEntry.objects.filter(plate_number__iexact=plate, is_active=True).first()
                if blacklist_entry:
                    broadcast_blacklist_alert(
                        plate,
                        tag=getattr(blacklist_entry, 'tag', ''),
                        remarks=(getattr(blacklist_entry, 'remarks', '') or getattr(blacklist_entry, 'reason', '')),
                    )
                    # Only hard-block; watchlist and high-risk still get a log entry.
                    if not blacklist_entry.tag in {BlacklistEntry.TAG_WATCHLIST, BlacklistEntry.TAG_HIGH_RISK}:
                        return JsonResponse({'ok': False, 'blocked': True, 'error': 'Plate is on the blocklist'}, status=403)

                status = _next_status_for_plate(plate, camera_role)

                resolved = resolve_plate(plate)
                log = VehicleLog.objects.create(
                    plate_number=plate,
                    entry_type=resolved['entry_type'],
                    status=status,
                    source=VehicleLog.SOURCE_CAMERA,
                    camera_role=camera_role,
                    resident_name=resolved.get('resident_name', ''),
                    visitor_name=resolved.get('visitor_name', ''),
                )

                snapshot_saved = False
                if snapshot_b64 and (settings.DEBUG or _cloud_media_storage_ready()):
                    try:
                        image_bytes = base64.b64decode(snapshot_b64, validate=True)
                        safe_plate = ''.join(c for c in plate if c.isalnum())[:12] or 'plate'
                        filename = f'{camera_role.lower()}_{safe_plate}_{log.pk}.jpg'
                        log.snapshot.save(filename, ContentFile(image_bytes), save=True)
                        snapshot_saved = True
                        _update_live_camera_snapshot(camera_role, image_bytes)
                    except (binascii.Error, ValueError):
                        pass
                elif snapshot_b64:
                    logger.error('Skipped plate snapshot upload because durable Cloudinary media storage is not configured.')

                broadcast_log(log)
                return JsonResponse({
                    'ok': True,
                    'log_id': log.pk,
                    'status': status,
                    'camera_role': camera_role,
                    'snapshot_saved': snapshot_saved,
                })

    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON body'}, status=400)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)


@csrf_exempt
def ingest_camera_frame(request):
    """
    Lightweight camera heartbeat endpoint used by ANPR workers to keep
    latest ENTRY/EXIT snapshot visible on cloud dashboard even without plate hits.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    if not _check_api_key(request):
        return JsonResponse({'error': 'Unauthorized — invalid or missing API key'}, status=401)

    try:
        data = json.loads(request.body)
        camera_role = _normalize_camera_role(data.get('camera_role', ''))
        camera_source = str(data.get('camera_source', '') or '').strip()
        snapshot_b64 = (data.get('snapshot_b64', '') or '').strip()

        if camera_role not in {VehicleLog.CAMERA_ROLE_ENTRY, VehicleLog.CAMERA_ROLE_EXIT}:
            return JsonResponse({'error': 'camera_role must be ENTRY_CAM or EXIT_CAM'}, status=400)
        if not _heartbeat_source_allowed(camera_role, camera_source):
            source_kind = 'webcam/unknown' if '://' not in camera_source else 'unconfigured RTSP camera'
            logger.warning("Rejected %s heartbeat from %s source", camera_role, source_kind)
            return JsonResponse({'error': 'Camera source does not match the configured camera for this role'}, status=409)
        if not snapshot_b64:
            return JsonResponse({'error': 'snapshot_b64 required'}, status=400)

        image_bytes = base64.b64decode(snapshot_b64, validate=True)
        with _FRAME_CACHE_LOCK:
            _FRAME_CACHE[camera_role] = (image_bytes, time.time())

        # Persisting every heartbeat frame to media storage adds jitter (especially on cloud storage).
        # Keep a persistent snapshot occasionally, but stream live updates over WebSocket every tick.
        snapshot_url = ''
        should_persist = False
        now_ts = time.time()
        with _LAST_LIVE_SNAPSHOT_PERSIST_LOCK:
            last_persist_ts = _LAST_LIVE_SNAPSHOT_PERSIST_TS.get(camera_role, 0.0)
            if (now_ts - last_persist_ts) >= LIVE_HEARTBEAT_PERSIST_SECONDS:
                _LAST_LIVE_SNAPSHOT_PERSIST_TS[camera_role] = now_ts
                should_persist = True
        if should_persist and (settings.DEBUG or _cloud_media_storage_ready()):
            _update_live_camera_snapshot(camera_role, image_bytes)
            snap = CameraFeedSnapshot.objects.filter(camera_role=camera_role).first()
            if snap and snap.snapshot:
                snapshot_url = snap.snapshot.url
        elif should_persist:
            logger.error('Skipped live camera snapshot upload because durable Cloudinary media storage is not configured.')

        # Push WebSocket event so browser refreshes immediately using inline frame payload.
        try:
            from apps.logs.services import broadcast_camera_frame
            broadcast_camera_frame(
                camera_role,
                snapshot_url=snapshot_url,
                snapshot_b64=snapshot_b64,
            )
        except Exception:
            pass

        return JsonResponse({'ok': True, 'camera_role': camera_role})

    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON body'}, status=400)
    except (binascii.Error, ValueError):
        return JsonResponse({'error': 'Invalid snapshot_b64'}, status=400)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=500)
