import logging

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.utils import timezone
import threading

from apps.logs.models import VehicleLog

logger = logging.getLogger(__name__)


def get_active_blacklist_map(plates):
    from apps.visitors.models import BlacklistEntry

    normalized = {str(p).strip().upper() for p in plates if p}
    if not normalized:
        return {}

    tag_labels = dict(BlacklistEntry.TAG_CHOICES)

    entries = (
        BlacklistEntry.objects
        .filter(plate_number__in=normalized, is_active=True)
        .values('plate_number', 'tag', 'reason', 'remarks')
    )
    return {
        e['plate_number'].upper(): {
            'tag': e.get('tag', ''),
            'tag_display': tag_labels.get(e.get('tag', ''), e.get('tag', '')),
            'reason': e.get('reason', ''),
            'remarks': e.get('remarks', ''),
        }
        for e in entries
    }


def attach_blacklist_metadata(logs):
    logs_list = list(logs)
    bl_map = get_active_blacklist_map([log.plate_number for log in logs_list])
    for log in logs_list:
        info = bl_map.get((log.plate_number or '').upper())
        log.blacklist_tag = info.get('tag', '') if info else ''
        log.blacklist_tag_display = info.get('tag_display', '') if info else ''
        log.blacklist_reason = info.get('reason', '') if info else ''
        log.blacklist_remarks = info.get('remarks', '') if info else ''
    return logs_list


def _send_group_message(payload: dict):
    """Best-effort websocket send; never raises to caller."""
    try:
        channel_layer = get_channel_layer()
        if not channel_layer:
            logger.warning("Channel layer is not configured; broadcast skipped.")
            return
        async_to_sync(channel_layer.group_send)('vehicle_logs', payload)
    except Exception:
        # Broadcast failures should never break normal HTTP request/response flow,
        # but we still want to see why in the logs instead of failing silently.
        logger.exception("Broadcast failed for payload type=%s", payload.get('type'))
        return


def _send_group_message_async(payload: dict):
    """Dispatch websocket sends in a daemon thread to avoid request blocking."""
    thread = threading.Thread(target=_send_group_message, args=(payload,), daemon=True)
    thread.start()


def broadcast_log(vehicle_log: VehicleLog):
    """Push a log entry to all connected WebSocket clients."""
    local_ts = timezone.localtime(vehicle_log.timestamp)
    bl_info = get_active_blacklist_map([vehicle_log.plate_number]).get(vehicle_log.plate_number.upper(), {})
    _send_group_message_async({
        'type': 'log_entry',
        'data': {
            'id': vehicle_log.pk,
            'plate_number': vehicle_log.plate_number,
            'entry_type': vehicle_log.entry_type,
            'status': vehicle_log.status,
            'source': vehicle_log.source,
            'camera_role': vehicle_log.camera_role,
            'snapshot_url': vehicle_log.snapshot.url if vehicle_log.snapshot else '',
            'display_name': vehicle_log.get_display_name(),
            'blacklist_tag': bl_info.get('tag', ''),
            'blacklist_tag_display': bl_info.get('tag_display', ''),
            'blacklist_remarks': bl_info.get('remarks', ''),
            'timestamp': local_ts.strftime('%b %d, %Y %I:%M:%S %p'),
        },
    })


def broadcast_blacklist_alert(plate_number: str, tag: str = '', remarks: str = ''):
    """Push a high-visibility alert when a blocklisted plate is detected."""
    details = f' [{tag}]' if tag else ''
    _send_group_message_async({
        'type': 'blacklist_alert',
        'data': {
            'event_type': 'blacklist_alert',
            'plate_number': plate_number,
            'title': 'Blocklisted Vehicle Detected',
            'message': (
                f'Plate {plate_number}{details} is on the blocklist. '
                f'{remarks or "Please cooperate and proceed to the guard for verification and proper action."}'
            ),
            'tag': tag,
            'remarks': remarks,
        },
    })


def broadcast_unrecognized_plate_alert(alert):
    """Push a saved unrecognized-plate alert to connected dashboard clients."""
    _send_group_message_async({
        'type': 'blacklist_alert',
        'data': {
            'event_type': 'unrecognized_plate_alert',
            'title': 'Plate Could Not Be Recognized',
            'message': alert.reason,
            'camera_role': alert.camera_role,
            'snapshot_url': alert.snapshot.url if alert.snapshot else '',
            'recording_url': alert.recording.video.url if alert.recording.video else '',
            'alerts_url': '/logs/alerts/',
        },
    })


def broadcast_camera_frame(
    camera_role: str,
    snapshot_url: str = '',
    timestamp_str: str = '',
    snapshot_b64: str = '',
):
    """Push a live camera frame update to all connected WebSocket clients."""
    if not timestamp_str:
        from django.utils import timezone as tz
        timestamp_str = timezone.localtime(tz.now()).strftime('%b %d, %Y %I:%M:%S %p')
    _send_group_message_async({
        'type': 'camera_frame_update',
        'data': {
            'event_type': 'camera_frame_update',
            'camera_role': camera_role,
            'snapshot_url': snapshot_url,
            'snapshot_b64': snapshot_b64,
            'timestamp': timestamp_str,
        },
    })