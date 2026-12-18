from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.http import FileResponse, Http404, HttpResponseForbidden
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.core.paginator import Paginator
from django.db.models import Q
from django.core.mail import send_mail
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from pathlib import PurePath
import mimetypes
import logging
from smtplib import SMTPException

from requests import RequestException

logger = logging.getLogger(__name__)

from apps.audit.models import UserActivity
from apps.audit.services import record_user_activity
from apps.accounts.views import admin_required
from apps.accounts.models import User
from apps.residents.models import Resident, Vehicle
from apps.residents.forms import ResidentForm, VehicleForm


@login_required
def resident_list(request):
    if request.user.is_resident():
        messages.error(request, 'Access denied.')
        return redirect('resident_dashboard')

    q = request.GET.get('q', '').strip()
    status_q = request.GET.get('status', '').strip().lower()
    vehicles_q = request.GET.get('vehicles', '').strip().lower()
    resident_form = ResidentForm(prefix='resident')
    edit_resident_form = ResidentForm(prefix='edit')
    vehicle_form = VehicleForm(prefix='vehicle')

    if request.method == 'POST' and request.user.is_admin():
        action = request.POST.get('action', '').strip()
        if action == 'create_resident':
            resident_form = ResidentForm(request.POST, request.FILES, prefix='resident')
            if resident_form.is_valid():
                resident = resident_form.save(commit=False)
                resident.registered_by = request.user
                resident.is_approved = True
                resident.approved_by = request.user
                resident.approved_at = timezone.now()
                resident.approval_reason = ''
                resident.save()
                record_user_activity(
                    actor=request.user,
                    action=UserActivity.ACTION_CREATE,
                    summary=f'Registered resident {resident.full_name}',
                    target_type='resident',
                    target_id=resident.pk,
                )
                messages.success(request, f'{resident.full_name} registered successfully.')
                return redirect('resident_list')
            messages.error(request, 'Failed to register resident. Please check the required fields.')

        if action == 'edit_resident':
            resident = get_object_or_404(Resident, pk=request.POST.get('resident_pk'))
            edit_resident_form = ResidentForm(
                request.POST,
                request.FILES,
                instance=resident,
                prefix='edit',
            )
            if edit_resident_form.is_valid():
                resident = edit_resident_form.save()
                record_user_activity(
                    actor=request.user,
                    action=UserActivity.ACTION_UPDATE,
                    summary=f'Updated resident {resident.full_name}',
                    target_type='resident',
                    target_id=resident.pk,
                )
                messages.success(request, 'Resident updated.')
                return redirect(request.get_full_path())
            messages.error(request, 'Failed to update resident. Please correct the highlighted fields.')

        if action == 'create_vehicle':
            vehicle_form = VehicleForm(request.POST, request.FILES, prefix='vehicle')
            resident_pk = request.POST.get('resident_pk')
            resident = get_object_or_404(Resident, pk=resident_pk) if resident_pk else None
            if resident and vehicle_form.is_valid():
                vehicle = vehicle_form.save(commit=False)
                vehicle.resident = resident
                vehicle.save()
                record_user_activity(
                    actor=request.user,
                    action=UserActivity.ACTION_CREATE,
                    summary=f'Registered vehicle {vehicle.plate_number} for {resident.full_name}',
                    target_type='vehicle',
                    target_id=vehicle.pk,
                )
                messages.success(request, f'Vehicle {vehicle.plate_number} registered.')
                if vehicle_form.reused_from_archive:
                    messages.info(request, f'Note: plate {vehicle.plate_number} was previously used by an archived vehicle.')
                return redirect('resident_list')
            messages.error(request, 'Failed to register vehicle. Please complete all required fields.')

    residents_qs = Resident.objects.select_related('user').prefetch_related('vehicles').filter(
        Q(user__isnull=True) | Q(user__role=User.ROLE_RESIDENT)
    ).order_by('is_approved', 'last_name', 'first_name')
    is_read_only_view = not request.user.is_admin()
    if is_read_only_view:
        residents_qs = residents_qs.filter(is_approved=True)

    if status_q == 'approved':
        residents_qs = residents_qs.filter(is_approved=True)
    elif status_q == 'pending':
        residents_qs = residents_qs.filter(is_approved=False, approved_by__isnull=True)
    elif status_q == 'rejected':
        residents_qs = residents_qs.filter(is_approved=False, approved_by__isnull=False)
    else:
        status_q = ''

    if vehicles_q == 'with':
        residents_qs = residents_qs.filter(vehicles__isnull=False).distinct()
    elif vehicles_q == 'without':
        residents_qs = residents_qs.filter(vehicles__isnull=True)
    else:
        vehicles_q = ''

    if q:
        residents_qs = residents_qs.filter(
            Q(first_name__icontains=q)
            | Q(last_name__icontains=q)
            | Q(address__icontains=q)
            | Q(vehicles__plate_number__icontains=q)
        ).distinct()

    paginator = Paginator(residents_qs, 10)
    residents = paginator.get_page(request.GET.get('page', 1))
    return render(request, 'residents/resident_list.html', {
        'residents': residents,
        'q': q,
        'resident_form': resident_form,
        'edit_resident_form': edit_resident_form,
        'vehicle_form': vehicle_form,
        'is_read_only_view': is_read_only_view,
        'status_q': status_q,
        'vehicles_q': vehicles_q,
    })


@login_required
def resident_vehicle_create_self(request):
    if not request.user.is_resident():
        messages.error(request, 'Access denied.')
        return redirect('dashboard')

    resident = get_object_or_404(Resident, user=request.user)
    if request.method != 'POST':
        return redirect('resident_vehicles')

    form = VehicleForm(request.POST, request.FILES)
    if form.is_valid():
        vehicle = form.save(commit=False)
        vehicle.resident = resident
        vehicle.is_approved = False
        vehicle.approved_by = None
        vehicle.approved_at = None
        vehicle.approval_notes = ''
        vehicle.save()
        record_user_activity(
            actor=request.user,
            action=UserActivity.ACTION_CREATE,
            summary=f'Submitted vehicle {vehicle.plate_number} for approval',
            target_type='vehicle',
            target_id=vehicle.pk,
        )
        messages.success(request, f'Vehicle {vehicle.plate_number} submitted and pending admin approval.')
        if form.reused_from_archive:
            messages.info(request, f'Note: plate {vehicle.plate_number} was previously used by an archived vehicle.')
    else:
        for field_errors in form.errors.values():
            for err in field_errors:
                messages.error(request, err)
        return redirect(f"{reverse('resident_vehicles')}?add_vehicle=1")

    return redirect('resident_vehicles')


@login_required
def resident_id_document(request, pk):
    resident = get_object_or_404(Resident, pk=pk)
    if not (
        request.user.is_admin()
        or (request.user.is_resident() and resident.user_id == request.user.pk)
    ):
        return HttpResponseForbidden('You do not have permission to view this document.')
    if not resident.valid_id_image:
        raise Http404('Resident ID document not found.')

    return _registration_document_response(resident.valid_id_image, 'resident-id')


@login_required
def vehicle_registration_document(request, pk, document_type):
    if document_type not in {'or', 'cr'}:
        raise Http404('Vehicle document not found.')

    vehicle = get_object_or_404(Vehicle.objects.select_related('resident'), pk=pk)
    if not (
        request.user.is_admin()
        or (request.user.is_resident() and vehicle.resident.user_id == request.user.pk)
    ):
        return HttpResponseForbidden('You do not have permission to view this document.')

    document = vehicle.or_document if document_type == 'or' else vehicle.cr_document
    if not document:
        raise Http404('Vehicle document not found.')
    return _registration_document_response(document, f'vehicle-{document_type}')


def _registration_document_response(document, filename):
    content_type = mimetypes.guess_type(document.name)[0] or 'application/octet-stream'
    response = FileResponse(
        document.open('rb'),
        as_attachment=False,
        filename=f'{filename}{PurePath(document.name).suffix.lower()}',
        content_type=content_type,
    )
    response['X-Content-Type-Options'] = 'nosniff'
    response['Cache-Control'] = 'private, no-store'
    return response


@admin_required
def resident_create(request):
    if request.method == 'POST':
        form = ResidentForm(request.POST, request.FILES)
        if form.is_valid():
            resident = form.save(commit=False)
            resident.registered_by = request.user
            resident.is_approved = True
            resident.approved_by = request.user
            resident.approved_at = timezone.now()
            resident.approval_reason = ''
            resident.save()
            record_user_activity(
                actor=request.user,
                action=UserActivity.ACTION_CREATE,
                summary=f'Registered resident {resident.full_name}',
                target_type='resident',
                target_id=resident.pk,
            )
            messages.success(request, f'{resident.full_name} registered successfully.')
            return redirect('resident_list')
    else:
        form = ResidentForm()
    return render(request, 'residents/resident_form.html', {'form': form, 'action': 'Register'})


@admin_required
def resident_edit(request, pk):
    resident = get_object_or_404(Resident, pk=pk)
    if request.method == 'POST':
        form = ResidentForm(request.POST, request.FILES, instance=resident)
        if form.is_valid():
            form.save()
            record_user_activity(
                actor=request.user,
                action=UserActivity.ACTION_UPDATE,
                summary=f'Updated resident {resident.full_name}',
                target_type='resident',
                target_id=resident.pk,
            )
            messages.success(request, 'Resident updated.')
            return redirect('resident_list')
    else:
        form = ResidentForm(instance=resident)
    return render(request, 'residents/resident_form.html', {'form': form, 'action': 'Edit', 'resident': resident})


@admin_required
def resident_delete(request, pk):
    resident = get_object_or_404(Resident, pk=pk)
    if request.method == 'POST':
        resident.archive(user=request.user)
        if resident.user:
            resident.user.is_active = False
            resident.user.save(update_fields=['is_active'])
        record_user_activity(
            actor=request.user,
            action=UserActivity.ACTION_ARCHIVE,
            summary=f'Archived resident {resident.full_name}',
            target_type='resident',
            target_id=resident.pk,
        )
        messages.success(request, 'Resident record archived.')
    return redirect('resident_list')


@admin_required
def resident_approve(request, pk):
    resident = get_object_or_404(Resident.objects.select_related('user'), pk=pk)
    if request.method == 'POST':
        resident.is_approved = True
        resident.approved_by = request.user
        resident.approved_at = timezone.now()
        resident.approval_reason = ''
        resident.save(update_fields=['is_approved', 'approved_by', 'approved_at', 'approval_reason', 'updated_at'])
        if resident.user:
            resident.user.is_active = True
            resident.user.save(update_fields=['is_active'])
        record_user_activity(
            actor=request.user,
            action=UserActivity.ACTION_APPROVE,
            summary=f'Approved resident {resident.full_name}',
            target_type='resident',
            target_id=resident.pk,
        )
        messages.success(request, f'{resident.full_name} has been approved.')
    return redirect('resident_list')


@admin_required
def resident_reject(request, pk):
    resident = get_object_or_404(Resident.objects.select_related('user'), pk=pk)
    if request.method == 'POST':
        if resident.is_approved:
            messages.error(request, 'Approved residents cannot be rejected.')
            return redirect('resident_list')
        reason = (request.POST.get('reason') or '').strip()
        if not reason:
            messages.error(request, 'A rejection reason is required.')
            return redirect('resident_list')
        resident.is_approved = False
        resident.approved_by = request.user
        resident.approved_at = timezone.now()
        resident.approval_reason = reason
        resident.save(update_fields=['is_approved', 'approved_by', 'approved_at', 'approval_reason', 'updated_at'])
        if resident.user:
            resident.user.is_active = False
            resident.user.save(update_fields=['is_active'])
        record_user_activity(
            actor=request.user,
            action=UserActivity.ACTION_REJECT,
            summary=f'Rejected resident registration for {resident.full_name}',
            target_type='resident',
            target_id=resident.pk,
        )
        email_sent = False
        if resident.user and resident.user.email:
            reapply_url = request.build_absolute_uri(reverse('resident_register'))
            try:
                email_sent = bool(send_mail(
                    subject='BantayPlaka Resident Registration Rejected',
                    message=(
                        f'Hello {resident.full_name},\n\n'
                        'Your BantayPlaka resident registration was rejected by an administrator.\n\n'
                        f'Reason: {reason}\n\n'
                        'You may correct your registration details and submit a new application at:\n'
                        f'{reapply_url}\n\n'
                        'BantayPlaka Administration'
                    ),
                    from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', None) or None,
                    recipient_list=[resident.user.email],
                    fail_silently=False,
                ))
            except (ImproperlyConfigured, SMTPException, OSError, TimeoutError, RequestException) as error:
                logger.exception(
                    'Failed to send resident rejection email for resident %s to %s',
                    resident.pk,
                    resident.user.email,
                )
                email_error = str(error)
                if getattr(settings, 'DEBUG', False):
                    messages.error(request, f'Rejection email error: {email_error}')
        if email_sent:
            messages.success(request, f'{resident.full_name} was rejected and notified by email.')
        else:
            messages.warning(request, f'{resident.full_name} was rejected, but the rejection email could not be sent.')
    return redirect('resident_list')


# ── Vehicle management ────────────────────────────────────────────────────────

@admin_required
def vehicle_create(request, resident_pk):
    resident = get_object_or_404(Resident, pk=resident_pk)
    if request.method == 'POST':
        form = VehicleForm(request.POST, request.FILES)
        if form.is_valid():
            vehicle = form.save(commit=False)
            vehicle.resident = resident
            vehicle.is_approved = True
            vehicle.approved_by = request.user
            vehicle.approved_at = timezone.now()
            vehicle.approval_notes = ''
            vehicle.save()
            record_user_activity(
                actor=request.user,
                action=UserActivity.ACTION_CREATE,
                summary=f'Registered vehicle {vehicle.plate_number} for {resident.full_name}',
                target_type='vehicle',
                target_id=vehicle.pk,
            )
            messages.success(request, f'Vehicle {vehicle.plate_number} registered.')
            if form.reused_from_archive:
                messages.info(request, f'Note: plate {vehicle.plate_number} was previously used by an archived vehicle.')
            return redirect('resident_list')
    else:
        form = VehicleForm()
    return render(request, 'residents/vehicle_form.html', {'form': form, 'resident': resident})


@admin_required
def vehicle_delete(request, pk):
    vehicle = get_object_or_404(Vehicle, pk=pk)
    if request.method == 'POST':
        vehicle.archive(user=request.user)
        record_user_activity(
            actor=request.user,
            action=UserActivity.ACTION_ARCHIVE,
            summary=f'Archived vehicle {vehicle.plate_number}',
            target_type='vehicle',
            target_id=vehicle.pk,
        )
        messages.success(request, f'Vehicle {vehicle.plate_number} archived.')
    return redirect('resident_list')


@admin_required
def vehicle_approval_list(request):
    vehicle_form = VehicleForm(prefix='vehicle')
    if request.method == 'POST':
        action = (request.POST.get('action') or '').strip()
        if action == 'create_vehicle':
            vehicle_form = VehicleForm(request.POST, request.FILES, prefix='vehicle')
            resident_pk = request.POST.get('resident_pk')
            resident = get_object_or_404(Resident, pk=resident_pk) if resident_pk else None
            if resident and vehicle_form.is_valid():
                vehicle = vehicle_form.save(commit=False)
                vehicle.resident = resident
                vehicle.is_approved = True
                vehicle.approved_by = request.user
                vehicle.approved_at = timezone.now()
                vehicle.approval_notes = ''
                vehicle.save()
                record_user_activity(
                    actor=request.user,
                    action=UserActivity.ACTION_CREATE,
                    summary=f'Registered vehicle {vehicle.plate_number} for {resident.full_name}',
                    target_type='vehicle',
                    target_id=vehicle.pk,
                )
                messages.success(request, f'Vehicle {vehicle.plate_number} registered for {resident.full_name}.')
                if vehicle_form.reused_from_archive:
                    messages.info(request, f'Note: plate {vehicle.plate_number} was previously used by an archived vehicle.')
                return redirect('vehicle_approval_list')
            messages.error(request, 'Failed to register vehicle. Please complete all required fields.')

    q = request.GET.get('q', '').strip()
    type_q = request.GET.get('type', '').strip().upper()
    vehicles_qs = Vehicle.objects.select_related('resident').filter(is_approved=False, approval_notes='').order_by('-created_at')
    if q:
        vehicles_qs = vehicles_qs.filter(
            Q(plate_number__icontains=q)
            | Q(resident__first_name__icontains=q)
            | Q(resident__last_name__icontains=q)
        )
    if type_q in {Vehicle.TYPE_CAR, Vehicle.TYPE_MOTORCYCLE, Vehicle.TYPE_TRUCK, Vehicle.TYPE_VAN, Vehicle.TYPE_OTHER}:
        vehicles_qs = vehicles_qs.filter(vehicle_type=type_q)
    else:
        type_q = ''

    paginator = Paginator(vehicles_qs, 10)
    vehicles = paginator.get_page(request.GET.get('page', 1))

    residents = Resident.objects.filter(is_approved=True).filter(
        Q(user__isnull=True) | Q(user__role=User.ROLE_RESIDENT)
    ).order_by('last_name', 'first_name')

    return render(request, 'residents/vehicle_approvals.html', {
        'vehicles': vehicles,
        'q': q,
        'type_q': type_q,
        'residents': residents,
        'vehicle_form': vehicle_form,
    })


@admin_required
def vehicle_approve(request, pk):
    vehicle = get_object_or_404(Vehicle.objects.select_related('resident'), pk=pk)
    if request.method == 'POST':
        vehicle.is_approved = True
        vehicle.approved_by = request.user
        vehicle.approved_at = timezone.now()
        vehicle.approval_notes = ''
        vehicle.save(update_fields=['is_approved', 'approved_by', 'approved_at', 'approval_notes'])
        record_user_activity(
            actor=request.user,
            action=UserActivity.ACTION_APPROVE,
            summary=f'Approved vehicle {vehicle.plate_number}',
            target_type='vehicle',
            target_id=vehicle.pk,
        )
        messages.success(request, f'Vehicle {vehicle.plate_number} approved.')
    return redirect(request.POST.get('next', 'vehicle_approval_list'))


@admin_required
def vehicle_reject(request, pk):
    vehicle = get_object_or_404(Vehicle.objects.select_related('resident'), pk=pk)
    if request.method == 'POST':
        reason = (request.POST.get('reason') or '').strip()
        vehicle.approval_notes = reason or 'Vehicle registration requirements were not satisfied.'
        vehicle.save(update_fields=['approval_notes'])
        record_user_activity(
            actor=request.user,
            action=UserActivity.ACTION_REJECT,
            summary=f'Rejected vehicle {vehicle.plate_number}',
            target_type='vehicle',
            target_id=vehicle.pk,
        )
        messages.success(request, f'Pending vehicle {vehicle.plate_number} was rejected.')
    return redirect(request.POST.get('next', 'vehicle_approval_list'))