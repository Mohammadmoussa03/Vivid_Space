import os
import uuid
from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.core.files.storage import default_storage
from django.db.models import Count, Sum
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from rest_framework.exceptions import MethodNotAllowed

from accounts.emails import send_account_approved, send_password_reset
from accounts.permissions import IsAdminRole
from bookings.models import (
    AdminSettings, BlockedSlot, Booking, CustomizationRequest, FAQ, GalleryImage,
    Membership, MembershipPlan, Order, PackageCategory, PromoCode, SiteContent, Space,
    TourRequest,
)
from bookings.serializers import (
    BookingCreateSerializer, FAQSerializer, GalleryImageSerializer, MONTHS,
)
from bookings.views import (
    NotEnoughHoursError, apply_booking_change, confirm_order_paid,
    _booking_length_hours, _refund_free_hours, _send_booking_confirmation,
    _send_change_result, _send_schedule_change_result, _slot_end_time,
)

from .serializers import (
    AdminOrderSerializer,
    AdminPackageCategorySerializer,
    AdminSettingsSerializer,
    AdminSpaceSerializer,
    AdminUserSerializer,
    BlockedSlotSerializer,
    ClientSerializer,
    CustomizationRequestSerializer,
    PackageSerializer,
    PromoCodeSerializer,
    ReservationEditSerializer,
    ReservationSerializer,
    SiteContentSerializer,
    TourRequestSerializer,
)

User = get_user_model()


def _money(amount):
    amount = float(amount or 0)
    if amount >= 1000:
        return f'${amount / 1000:.1f}k'
    return f'${amount:.0f}'


def _xlsx_response(filename, headers, rows):
    """Build a formatted .xlsx download (bold frozen header, autosized columns)."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter
    from django.http import HttpResponse

    wb = Workbook()
    ws = wb.active
    ws.title = 'Export'
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for row in rows:
        ws.append(row)
    for i, header in enumerate(headers, 1):
        longest = max([len(str(header))]
                      + [len(str(r[i - 1])) for r in rows if i - 1 < len(r) and r[i - 1] is not None] or [0])
        ws.column_dimensions[get_column_letter(i)].width = min(max(longest + 2, 10), 55)
    ws.freeze_panes = 'A2'
    resp = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    resp['Content-Disposition'] = f'attachment; filename="{filename}.xlsx"'
    wb.save(resp)
    return resp


def _ago(dt):
    secs = (timezone.now() - dt).total_seconds()
    if secs < 3600:
        return f'{int(secs // 60)}m ago'
    if secs < 86400:
        return f'{int(secs // 3600)}h ago'
    return f'{int(secs // 86400)}d ago'


# ----- Users / clients -----

class AdminUserViewSet(viewsets.ModelViewSet):
    """Member accounts: list, approve, reject."""

    serializer_class = AdminUserSerializer
    permission_classes = [IsAdminRole]
    # 'post' stays enabled for the detail @action routes (approve, reject, …);
    # direct user creation is intentionally disabled (see create()).
    http_method_names = ['get', 'post', 'delete', 'head', 'options']

    def create(self, request, *args, **kwargs):
        # Users self-register via /api/auth/register/. Admin-side creation isn't
        # supported (the serializer is read-only) — reject cleanly instead of 500.
        raise MethodNotAllowed('POST')

    def get_queryset(self):
        qs = User.objects.all().select_related('membership__plan')
        s = self.request.query_params.get('status')
        if s == 'pending':
            qs = qs.filter(is_approved=False, is_active=True)
        elif s == 'approved':
            qs = qs.filter(is_approved=True)
        elif s == 'members':
            qs = qs.filter(role=User.Role.MEMBER)
        return qs

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        user = self.get_object()
        was_approved = user.is_approved
        user.is_approved = True
        user.is_active = True
        user.save(update_fields=['is_approved', 'is_active'])
        if not was_approved:
            send_account_approved(user)  # welcome / you-can-log-in-now email
        return Response(self.get_serializer(user).data)

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        user = self.get_object()
        user.is_approved = False
        user.is_active = False
        user.save(update_fields=['is_approved', 'is_active'])
        return Response(self.get_serializer(user).data)

    @action(detail=True, methods=['post'], url_path='set-active')
    def set_active(self, request, pk=None):
        """Activate or deactivate an account. Body: {"is_active": bool} (optional; toggles if omitted)."""
        user = self.get_object()
        value = request.data.get('is_active')
        user.is_active = (not user.is_active) if value is None else bool(value)
        user.save(update_fields=['is_active'])
        return Response(self.get_serializer(user).data)

    @action(detail=True, methods=['post'], url_path='reset-password')
    def reset_password(self, request, pk=None):
        """Email the member a one-time password-reset link.

        We deliberately do NOT set or return a cleartext password: emailing a
        live password (and echoing it in the response) exposes it in inboxes,
        logs and proxies. The member sets their own password via the link.
        """
        user = self.get_object()
        send_password_reset(user)
        return Response({'id': user.id, 'email': user.email,
                         'detail': 'A password-reset link has been emailed to the member.'})

    @action(detail=True, methods=['post'], url_path='set-hours')
    def set_hours(self, request, pk=None):
        """Adjust a member's monthly free hours / current usage.

        Body: {"monthly_hours": int|null, "room_hours_used": number} (both optional).
        """
        user = self.get_object()
        membership = Membership.objects.filter(user=user).select_related('plan').first()
        if not membership:
            return Response({'detail': 'This user has no membership.'},
                            status=status.HTTP_400_BAD_REQUEST)
        membership.sync_period()
        if 'monthly_hours' in request.data:
            mh = request.data.get('monthly_hours')
            membership.monthly_hours = None if mh in (None, '') else int(mh)
        if 'room_hours_used' in request.data:
            membership.room_hours_used = max(0, float(request.data.get('room_hours_used') or 0))
        membership.save(update_fields=['monthly_hours', 'room_hours_used', 'hours_period'])
        return Response({
            'id': user.id,
            'monthly_hours': membership.monthly_hours,
            'effective_hours': membership.effective_hours,
            'room_hours_used': float(membership.room_hours_used),
            'room_hours_left': membership.room_hours_left,
        })

    @staticmethod
    def _membership_detail(user, membership):
        """Shape a membership for the admin Customize modal (or nulls if none)."""
        if not membership:
            return {'id': user.id, 'has_membership': False, 'membership': None}
        return {
            'id': user.id,
            'has_membership': True,
            'membership': {
                'plan': membership.plan_id,
                'plan_name': membership.plan.name,
                'custom_plan_name': membership.custom_plan_name,
                'display_name': membership.display_name,
                'status': membership.status,
                'monthly_hours': membership.monthly_hours,
                'effective_hours': membership.effective_hours,
                'room_hours_used': float(membership.room_hours_used),
                'room_hours_left': membership.room_hours_left,
                # Per-space free hours: the raw grants (to prefill the tick
                # boxes) plus this month's usage per space (to show a balance).
                'space_hours': membership.space_hours or {},
                'space_hours_summary': membership.space_hours_summary,
                'custom_components': membership.custom_components or [],
                'custom_price': (None if membership.custom_price is None
                                 else float(membership.custom_price)),
                'custom_price_label': membership.custom_price_label,
                'price_display': membership.price_display,
                'is_custom': membership.is_custom,
                'member_since': membership.member_since,
                'schedule_change_requested': membership.schedule_change_requested,
                'pending_components': membership.pending_components,
            },
        }

    @action(detail=True, methods=['get'])
    def membership(self, request, pk=None):
        """Current membership detail for prefilling the Customize modal."""
        user = self.get_object()
        ms = Membership.objects.filter(user=user).select_related('plan').first()
        return Response(self._membership_detail(user, ms))

    @action(detail=True, methods=['post'], url_path='set-membership')
    def set_membership(self, request, pk=None):
        """Create or update a member's (optionally bespoke) package.

        Body: {
          "plan": <plan id, required>, "status": "active|paused|cancelled",
          "monthly_hours": int|null, "custom_components": [{service, quantity}, ...],
          "custom_price": number|null, "custom_price_label": "Custom"
        }
        """
        user = self.get_object()
        data = request.data or {}

        plan_id = data.get('plan')
        if not plan_id:
            return Response({'detail': 'A base plan is required.'},
                            status=status.HTTP_400_BAD_REQUEST)
        plan = MembershipPlan.objects.filter(pk=plan_id).first()
        if not plan:
            return Response({'detail': 'That plan does not exist.'},
                            status=status.HTTP_400_BAD_REQUEST)

        defaults = {'plan': plan}
        if 'status' in data and data['status']:
            defaults['status'] = data['status']
        if 'monthly_hours' in data:
            mh = data.get('monthly_hours')
            defaults['monthly_hours'] = None if mh in (None, '') else int(mh)
        if 'custom_components' in data:
            comps = data.get('custom_components') or []
            # Each component is a package allocated to a set of days:
            # {"plan": <id>, "name": str, "dates": [YYYY-MM-DD, ...]}.
            # Legacy free-form rows ({"service", "quantity"}) are still accepted.
            cleaned = []
            for c in comps:
                if not isinstance(c, dict):
                    continue
                name = str(c.get('name') or c.get('service') or '').strip()
                dates = c.get('dates') if isinstance(c.get('dates'), list) else []
                dates = [str(d) for d in dates if d]
                is_lifetime = bool(c.get('lifetime'))
                if not name and not dates and not is_lifetime:
                    continue
                entry = {'name': name, 'dates': dates,
                         'quantity': len(dates) if dates else c.get('quantity')}
                if is_lifetime:
                    entry['lifetime'] = True
                try:
                    if c.get('plan') not in (None, ''):
                        entry['plan'] = int(c['plan'])
                except (TypeError, ValueError):
                    pass
                cleaned.append(entry)
            defaults['custom_components'] = cleaned
        if 'space_hours' in data:
            # {"<space id>": hours/month} — the spaces ticked in the Customize
            # modal. Unknown or deleted space ids and non-numeric/zero-or-less
            # hours are dropped rather than stored: a grant of "0 hours" would
            # read as "free room, no allowance" and block the space entirely.
            raw = data.get('space_hours') or {}
            grants = {}
            if isinstance(raw, dict):
                valid = set(Space.objects.filter(
                    id__in=[k for k in raw if str(k).isdigit()]
                ).values_list('id', flat=True))
                for key, value in raw.items():
                    if not str(key).isdigit() or int(key) not in valid:
                        continue
                    try:
                        hours = float(value)
                    except (TypeError, ValueError):
                        continue
                    if hours > 0:
                        grants[str(key)] = hours
            defaults['space_hours'] = grants
            # Usage rows for spaces no longer granted would otherwise linger and
            # silently eat into the allowance if the space is granted again.
            existing = Membership.objects.filter(user=user).first()
            if existing:
                defaults['space_hours_used'] = {
                    k: v for k, v in (existing.space_hours_used or {}).items()
                    if k in grants
                }
        if 'custom_price' in data:
            cp = data.get('custom_price')
            defaults['custom_price'] = None if cp in (None, '') else cp
        if 'custom_price_label' in data:
            defaults['custom_price_label'] = str(data.get('custom_price_label') or '').strip()
        if 'custom_plan_name' in data:
            defaults['custom_plan_name'] = str(data.get('custom_plan_name') or '').strip()

        membership, created = Membership.objects.get_or_create(
            user=user, defaults={**defaults, 'hours_period': timezone.localdate().strftime('%Y-%m')},
        )
        if not created:
            for field, value in defaults.items():
                setattr(membership, field, value)
            membership.save()
        membership = Membership.objects.select_related('plan').get(pk=membership.pk)
        return Response(self._membership_detail(user, membership),
                        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='approve-schedule-change')
    def approve_schedule_change(self, request, pk=None):
        """Apply a member's proposed package schedule to their membership."""
        user = self.get_object()
        ms = Membership.objects.filter(user=user).select_related('plan').first()
        if not ms or not ms.has_schedule_change:
            return Response({'detail': 'This member has no pending schedule change.'},
                            status=status.HTTP_400_BAD_REQUEST)
        ms.custom_components = ms.pending_components or []
        ms.pending_components = None
        ms.schedule_change_requested = False
        ms.save(update_fields=['custom_components', 'pending_components',
                               'schedule_change_requested'])
        _send_schedule_change_result(ms, approved=True)
        return Response(self._membership_detail(user, ms))

    @action(detail=True, methods=['post'], url_path='reject-schedule-change')
    def reject_schedule_change(self, request, pk=None):
        """Discard a member's proposed package schedule; membership is unchanged."""
        user = self.get_object()
        ms = Membership.objects.filter(user=user).select_related('plan').first()
        if not ms or not ms.has_schedule_change:
            return Response({'detail': 'This member has no pending schedule change.'},
                            status=status.HTTP_400_BAD_REQUEST)
        ms.pending_components = None
        ms.schedule_change_requested = False
        ms.save(update_fields=['pending_components', 'schedule_change_requested'])
        _send_schedule_change_result(ms, approved=False)
        return Response(self._membership_detail(user, ms))


class AdminClientViewSet(viewsets.ReadOnlyModelViewSet):
    """Active clients (approved members) for the Clients table."""

    serializer_class = ClientSerializer
    permission_classes = [IsAdminRole]

    def get_queryset(self):
        return (User.objects.filter(role=User.Role.MEMBER, is_approved=True)
                .select_related('membership__plan'))


# ----- Reservations -----

class AdminReservationViewSet(viewsets.ModelViewSet):
    """All bookings across members, with approve / edit / cancel / payment toggle."""

    permission_classes = [IsAdminRole]
    http_method_names = ['get', 'post', 'patch', 'head', 'options']

    def get_queryset(self):
        qs = Booking.objects.all().select_related('space', 'user', 'order')
        f = self.request.query_params.get('filter')
        today = timezone.localdate()
        if f == 'pending':
            qs = qs.filter(is_pending=True, status=Booking.Status.CONFIRMED)
        elif f == 'change':
            qs = qs.filter(change_requested=True, status=Booking.Status.CONFIRMED)
        elif f == 'confirmed':
            qs = qs.filter(is_pending=False, status=Booking.Status.CONFIRMED, date__gte=today)
        elif f == 'cancelled':
            qs = qs.filter(status=Booking.Status.CANCELLED)
        elif f == 'past':
            qs = qs.exclude(status=Booking.Status.CANCELLED).filter(date__lt=today)
        return qs

    def get_serializer_class(self):
        if self.action in ('partial_update', 'update'):
            return ReservationEditSerializer
        return ReservationSerializer

    def update(self, request, *args, **kwargs):
        super().update(request, *args, **kwargs)
        booking = self.get_object()
        return Response(ReservationSerializer(booking).data)

    @action(detail=False, methods=['get'])
    def export(self, request):
        """GET /api/admin/reservations/export/ — detailed .xlsx of reservations,
        honouring the same ?filter as the list."""
        headers = ['Ref', 'Member', 'Email', 'Space', 'Unit', 'Date', 'Duration',
                   'Start', 'End', 'Attendees', 'Status', 'Payment', 'Price ($)',
                   'Free hours', 'Order #', 'Booked on']
        rows = []
        for b in self.get_queryset().order_by('-date', '-start_time'):
            payment = 'Paid' if b.is_paid else ('Free' if b.is_free else 'Unpaid')
            rows.append([
                f'MS-{b.id}',
                b.user.full_name or b.user.email,
                b.user.email,
                b.space.name,
                b.unit or '',
                b.date.isoformat(),
                b.get_duration_display(),
                b.start_time.strftime('%H:%M') if b.start_time else '',
                b.end_time.strftime('%H:%M') if b.end_time else '',
                b.attendees or '',
                b.reservation_status.capitalize(),
                payment,
                float(b.price) if b.price is not None else '',
                float(b.free_hours_used) if b.free_hours_used else '',
                b.order.order_number if b.order else '',
                timezone.localtime(b.created_at).strftime('%Y-%m-%d %H:%M'),
            ])
        return _xlsx_response('daily-bookings', headers, rows)

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        booking = self.get_object()
        was_pending = booking.is_pending
        booking.is_pending = False
        booking.status = Booking.Status.CONFIRMED
        booking.save(update_fields=['is_pending', 'status'])
        # The member was told "awaiting confirmation" when they booked, so close
        # the loop — otherwise approving is silent and they never learn it's live.
        if was_pending:
            _send_booking_confirmation(booking)
        return Response(ReservationSerializer(booking).data)

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        booking = self.get_object()
        if booking.status != Booking.Status.CANCELLED:
            booking.status = Booking.Status.CANCELLED
            booking.save(update_fields=['status'])
            # Same as a member cancel / order reject: give back the free hours
            # this booking drew, to the bucket it drew them from.
            _refund_free_hours(booking)
        return Response(ReservationSerializer(booking).data)

    @action(detail=True, methods=['post'], url_path='toggle-paid')
    def toggle_paid(self, request, pk=None):
        booking = self.get_object()
        booking.is_paid = not booking.is_paid
        booking.save(update_fields=['is_paid'])
        return Response(ReservationSerializer(booking).data)

    @action(detail=True, methods=['post'], url_path='approve-change')
    def approve_change(self, request, pk=None):
        """Apply a member's pending reschedule to the booking. Re-checks
        availability at approval time in case the new slot was taken meanwhile."""
        booking = self.get_object()
        if not booking.change_requested or not booking.requested_date:
            return Response({'detail': 'This booking has no pending change request.'},
                            status=status.HTTP_400_BAD_REQUEST)

        new_date = booking.requested_date
        # The member may have changed the shape too (hourly ↔ full day, hours).
        duration = booking.requested_duration or booking.duration
        start = end = None
        hours = None
        if duration == Booking.Duration.HOURLY:
            start = booking.requested_start_time
            hours = booking.requested_hours or _booking_length_hours(booking)
            end = _slot_end_time(new_date, start, hours)

        conflict = BookingCreateSerializer._overlap_conflict(
            booking.space, new_date, booking.unit, start, end, exclude_pk=booking.pk,
        )
        if conflict:
            return Response({'detail': f'Can\'t approve — {conflict}'},
                            status=status.HTTP_400_BAD_REQUEST)
        blocked = BookingCreateSerializer._blocked(booking.space, new_date, start, end)
        if blocked:
            return Response({'detail': f'Can\'t approve — {blocked}'},
                            status=status.HTTP_400_BAD_REQUEST)

        try:
            apply_booking_change(booking, new_date, duration, start, end, hours)
        except NotEnoughHoursError as exc:
            return Response({'detail': f'Can\'t approve — {exc}'},
                            status=status.HTTP_400_BAD_REQUEST)
        _send_change_result(booking, approved=True)
        return Response(ReservationSerializer(booking).data)

    @action(detail=True, methods=['post'], url_path='reject-change')
    def reject_change(self, request, pk=None):
        """Discard a member's pending reschedule; the booking is left unchanged."""
        booking = self.get_object()
        if not booking.change_requested:
            return Response({'detail': 'This booking has no pending change request.'},
                            status=status.HTTP_400_BAD_REQUEST)
        booking.change_requested = False
        booking.requested_date = None
        booking.requested_start_time = None
        booking.requested_duration = None
        booking.requested_hours = None
        booking.save(update_fields=[
            'change_requested', 'requested_date', 'requested_start_time',
            'requested_duration', 'requested_hours',
        ])
        _send_change_result(booking, approved=False)
        return Response(ReservationSerializer(booking).data)


# ----- Spaces & packages -----

class AdminSpaceViewSet(viewsets.ModelViewSet):
    serializer_class = AdminSpaceSerializer
    permission_classes = [IsAdminRole]
    queryset = Space.objects.all()

    def destroy(self, request, *args, **kwargs):
        space = self.get_object()
        # Bookings PROTECT the space; give the admin a clear reason instead of a 500.
        if space.bookings.exists():
            return Response(
                {'detail': 'This space has bookings and can’t be deleted. '
                           'Deactivate it instead to hide it from members.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=['post'], url_path='toggle-active')
    def toggle_active(self, request, pk=None):
        space = self.get_object()
        space.is_active = not space.is_active
        space.save(update_fields=['is_active'])
        return Response(self.get_serializer(space).data)


class AdminPackageCategoryViewSet(viewsets.ModelViewSet):
    """CRUD for unlimited, admin-managed package categories."""

    serializer_class = AdminPackageCategorySerializer
    permission_classes = [IsAdminRole]
    queryset = PackageCategory.objects.all()


class AdminPackageViewSet(viewsets.ModelViewSet):
    serializer_class = PackageSerializer
    permission_classes = [IsAdminRole]

    def get_queryset(self):
        qs = MembershipPlan.objects.all().select_related('category')
        if self.request.query_params.get('include_archived') not in ('1', 'true', 'yes'):
            qs = qs.filter(is_archived=False)
        return qs

    @action(detail=True, methods=['post'])
    def duplicate(self, request, pk=None):
        plan = self.get_object()
        clone = MembershipPlan.objects.get(pk=plan.pk)
        clone.pk = None
        clone.name = f'{plan.name} (copy)'[:80]
        clone.is_archived = False
        clone.featured = False
        clone.save()
        return Response(self.get_serializer(clone).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='toggle-archive')
    def toggle_archive(self, request, pk=None):
        plan = self.get_object()
        plan.is_archived = not plan.is_archived
        plan.save(update_fields=['is_archived'])
        return Response(self.get_serializer(plan).data)


# ----- Gallery & FAQ -----

class AdminGalleryViewSet(viewsets.ModelViewSet):
    """CRUD + reorder for public gallery images."""

    serializer_class = GalleryImageSerializer
    permission_classes = [IsAdminRole]
    queryset = GalleryImage.objects.all()

    @action(detail=False, methods=['post'])
    def reorder(self, request):
        """Body: [{"id": 3, "order": 0}, ...] — set display order in bulk."""
        for row in request.data or []:
            GalleryImage.objects.filter(pk=row.get('id')).update(order=row.get('order', 0))
        return Response(self.get_serializer(self.get_queryset(), many=True).data)


class AdminFAQViewSet(viewsets.ModelViewSet):
    """CRUD for public FAQs."""

    serializer_class = FAQSerializer
    permission_classes = [IsAdminRole]
    queryset = FAQ.objects.all()


# ----- Promo codes, tours, blocked slots -----

class AdminPromoCodeViewSet(viewsets.ModelViewSet):
    """CRUD for referral promo codes, with tour-attribution counts."""

    serializer_class = PromoCodeSerializer
    permission_classes = [IsAdminRole]
    queryset = PromoCode.objects.all()


class AdminTourViewSet(viewsets.ModelViewSet):
    """View and manage Book-a-Tour submissions."""

    serializer_class = TourRequestSerializer
    permission_classes = [IsAdminRole]
    http_method_names = ['get', 'patch', 'delete', 'head', 'options']

    def get_queryset(self):
        qs = TourRequest.objects.all().select_related('promo_code')
        s = self.request.query_params.get('status')
        if s in dict(TourRequest.Status.choices):
            qs = qs.filter(status=s)
        return qs


class AdminCustomizationViewSet(viewsets.ModelViewSet):
    """View and manage public 'build your own package' enquiries."""

    serializer_class = CustomizationRequestSerializer
    permission_classes = [IsAdminRole]
    http_method_names = ['get', 'patch', 'delete', 'head', 'options']

    def get_queryset(self):
        qs = CustomizationRequest.objects.all()
        s = self.request.query_params.get('status')
        if s in dict(CustomizationRequest.Status.choices):
            qs = qs.filter(status=s)
        return qs


class AdminBlockedSlotViewSet(viewsets.ModelViewSet):
    """CRUD for admin-blocked dates/time slots (calendar management)."""

    serializer_class = BlockedSlotSerializer
    permission_classes = [IsAdminRole]

    def get_queryset(self):
        qs = BlockedSlot.objects.all().select_related('space')
        space_key = self.request.query_params.get('space')
        if space_key:
            qs = qs.filter(space__key=space_key)
        upcoming = self.request.query_params.get('upcoming')
        if upcoming in ('1', 'true', 'yes'):
            qs = qs.filter(date__gte=date.today())
        return qs


# ----- Content & settings (singletons) -----

class SiteContentView(APIView):
    permission_classes = [IsAdminRole]

    def get(self, request):
        return Response(SiteContentSerializer(SiteContent.load()).data)

    def put(self, request):
        obj = SiteContent.load()
        ser = SiteContentSerializer(obj, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()
        return Response(ser.data)


class GalleryUploadView(APIView):
    """POST /api/admin/upload/ — store an uploaded image or video and return its URL."""

    permission_classes = [IsAdminRole]
    parser_classes = [MultiPartParser, FormParser]

    IMAGE_EXT = {'.jpg', '.jpeg', '.png', '.webp', '.gif'}
    VIDEO_EXT = {'.mp4', '.webm', '.ogg', '.mov'}
    IMAGE_MAX = 8 * 1024 * 1024
    VIDEO_MAX = 64 * 1024 * 1024

    def post(self, request):
        f = request.FILES.get('file')
        if not f:
            return Response({'detail': 'No file provided.'}, status=status.HTTP_400_BAD_REQUEST)
        ext = os.path.splitext(f.name)[1].lower()
        if ext in self.IMAGE_EXT:
            kind, limit = 'image', self.IMAGE_MAX
        elif ext in self.VIDEO_EXT:
            kind, limit = 'video', self.VIDEO_MAX
        else:
            return Response({'detail': 'Unsupported file type.'}, status=status.HTTP_400_BAD_REQUEST)
        if f.size > limit:
            return Response({'detail': f'File too large (max {limit // (1024 * 1024)}MB).'},
                            status=status.HTTP_400_BAD_REQUEST)
        folder = 'video' if kind == 'video' else 'gallery'
        name = f'{folder}/{uuid.uuid4().hex}{ext}'
        path = default_storage.save(name, f)
        # Relative URL (e.g. /media/gallery/xxx.png) so it resolves same-origin
        # through the frontend proxy / tunnel rather than hard-coding the host.
        url = default_storage.url(path)
        label = os.path.splitext(os.path.basename(f.name))[0][:40]
        return Response({'url': url, 'label': label or 'Photo', 'kind': kind},
                        status=status.HTTP_201_CREATED)


class AdminOrderViewSet(viewsets.ReadOnlyModelViewSet):
    """GET /api/admin/orders/ — Whish payment orders, newest first, with
    verify (mark-paid) and reject actions."""

    permission_classes = [IsAdminRole]
    serializer_class = AdminOrderSerializer
    queryset = Order.objects.select_related('user').prefetch_related('bookings__space')

    def get_queryset(self):
        qs = super().get_queryset()
        st = self.request.query_params.get('status')
        if st:
            qs = qs.filter(status=st)
        return qs

    @action(detail=False, methods=['get'])
    def export(self, request):
        """GET /api/admin/orders/export/ — detailed .xlsx of Whish payment orders,
        honouring the same ?status filter."""
        headers = ['Order #', 'Customer', 'Email', 'Amount ($)', 'Method', 'Status',
                   'Bookings', 'Receipt', 'Placed on', 'Paid on']
        rows = []
        for o in self.get_queryset():
            lines = []
            for b in o.bookings.all():
                when = b.start_time.strftime('%H:%M') if b.start_time else 'Full day'
                unit = f' · {b.unit}' if b.unit else ''
                lines.append(f'{b.space.name}{unit} — {b.date.isoformat()} {when}')
            rows.append([
                o.order_number,
                o.user.full_name or o.user.email,
                o.user.email,
                float(o.amount),
                o.get_payment_method_display(),
                o.get_status_display(),
                '; '.join(lines),
                o.receipt_url or '',
                timezone.localtime(o.created_at).strftime('%Y-%m-%d %H:%M'),
                timezone.localtime(o.paid_at).strftime('%Y-%m-%d %H:%M') if o.paid_at else '',
            ])
        return _xlsx_response('whish_orders', headers, rows)

    @action(detail=True, methods=['post'], url_path='mark-paid')
    def mark_paid(self, request, pk=None):
        """Confirm a verified payment: the order is Paid and its held bookings
        become confirmed + paid (a client confirmation email goes out)."""
        order = self.get_object()
        # Only an order still awaiting/under-review can be confirmed. A rejected
        # order's slots are already freed (and possibly rebooked), so paying it
        # would leave a "Paid" order with no live bookings.
        if order.status not in (Order.Status.AWAITING, Order.Status.SUBMITTED):
            return Response({'detail': f'This order is {order.get_status_display().lower()} '
                                       f'and can\'t be marked paid.'},
                            status=status.HTTP_400_BAD_REQUEST)
        confirm_order_paid(order)
        return Response(AdminOrderSerializer(order).data)

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        """Decline the order and release its held slot(s) (bookings cancelled,
        any free hours refunded)."""
        order = self.get_object()
        if order.status == Order.Status.PAID:
            return Response({'detail': 'Paid orders can\'t be rejected.'},
                            status=status.HTTP_400_BAD_REQUEST)
        order.status = Order.Status.REJECTED
        order.note = (request.data.get('reason') or '')[:280]
        order.save(update_fields=['status', 'note'])
        for b in order.bookings.exclude(status=Booking.Status.CANCELLED):
            b.status = Booking.Status.CANCELLED
            b.save(update_fields=['status'])
            _refund_free_hours(b)
        return Response(AdminOrderSerializer(order).data)


class AdminSettingsView(APIView):
    permission_classes = [IsAdminRole]

    def get(self, request):
        return Response(AdminSettingsSerializer(AdminSettings.load()).data)

    def put(self, request):
        obj = AdminSettings.load()
        ser = AdminSettingsSerializer(obj, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()
        return Response(ser.data)


# ----- Dashboard analytics -----

class AdminDashboardView(APIView):
    permission_classes = [IsAdminRole]

    def get(self, request):
        today = timezone.localdate()
        month_start = today.replace(day=1)
        month_end = (month_start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        last_month_end = month_start - timedelta(days=1)
        last_month_start = last_month_end.replace(day=1)

        active = Booking.objects.exclude(status=Booking.Status.CANCELLED)

        this_month = active.filter(date__year=today.year, date__month=today.month)
        last_month = active.filter(date__year=last_month_start.year, date__month=last_month_start.month)

        # Revenue is driven by Payments and recognised on a cash basis: money counts
        # toward the month it was *collected* (Order.paid_at), not the month the
        # booking falls in. Pay-at-center bookings never go through an Order — they're
        # booked directly and flipped paid in the Daily Bookings table — so they're
        # added separately via `order__isnull=True`. The two legs are disjoint (a
        # booking either belongs to an order or it doesn't), so nothing double-counts.
        def _revenue(start, end):
            orders = Order.objects.filter(
                status=Order.Status.PAID, paid_at__date__gte=start, paid_at__date__lte=end,
            ).aggregate(s=Sum('amount'))['s'] or 0
            # Center-paid bookings have no paid_at of their own; fall back to their date.
            center = active.filter(
                is_paid=True, order__isnull=True, date__gte=start, date__lte=end,
            ).aggregate(s=Sum('price'))['s'] or 0
            return orders + center

        revenue = _revenue(month_start, month_end)
        last_revenue = _revenue(last_month_start, last_month_end)
        bookings_count = this_month.count()
        last_bookings = last_month.count()
        members = User.objects.filter(role=User.Role.MEMBER, is_approved=True).count()

        # Occupancy right now: distinct units booked *today* vs total capacity.
        capacity = Space.objects.filter(is_active=True).aggregate(s=Sum('units'))['s'] or 0
        booked_today = active.filter(date=today).count()
        occ = min(100, round((booked_today / capacity) * 100)) if capacity else 0

        kpis = [
            {'icon': 'dollar-sign', 'label': 'Revenue this month', 'value': _money(revenue),
             'trend': _pct(revenue, last_revenue), 'trendUp': revenue >= last_revenue,
             'grad': 'linear-gradient(135deg,#2E73E0,#6B3DAE)'},
            {'icon': 'calendar-check', 'label': 'Bookings', 'value': str(bookings_count),
             'trend': _pct(bookings_count, last_bookings), 'trendUp': bookings_count >= last_bookings,
             'grad': 'linear-gradient(135deg,#6B3DAE,#C0379A)'},
            {'icon': 'users', 'label': 'Active members', 'value': f'{members:,}',
             'trend': f'+{members}', 'trendUp': True,
             'grad': 'linear-gradient(135deg,#C0379A,#F0822E)'},
            {'icon': 'percent', 'label': 'Occupancy', 'value': f'{occ}%',
             'trend': '', 'trendUp': True,
             'grad': 'linear-gradient(135deg,#F0822E,#1FB9A6)'},
        ]

        # 7-month booking chart.
        chart = []
        for i in range(6, -1, -1):
            y, mo = _add_months(month_start.year, month_start.month, -i)
            cnt = active.filter(date__year=y, date__month=mo).count()
            chart.append({'label': MONTHS[mo - 1], 'count': cnt})
        max_c = max([c['count'] for c in chart] + [1])
        for c in chart:
            c['v'] = round((c['count'] / max_c) * 100)

        # Occupancy by space.
        space_grads = {
            'meeting': 'linear-gradient(100deg,#2E73E0,#6B3DAE)',
            'office': 'linear-gradient(100deg,#6B3DAE,#C0379A)',
            'cowork': 'linear-gradient(100deg,#C0379A,#F0822E)',
            'lounge': 'linear-gradient(100deg,#F0822E,#1FB9A6)',
        }
        # Real per-space occupancy today: units booked today vs that space's units.
        per_space = (active.filter(date=today).values('space__key')
                     .annotate(c=Count('id')))
        counts = {r['space__key']: r['c'] for r in per_space}
        occupancy = []
        for sp in Space.objects.filter(is_active=True):
            base = sp.units or 1
            pct = min(100, round((counts.get(sp.key, 0) / base) * 100))
            occupancy.append({'name': sp.name, 'pct': f'{pct}%',
                              'bg': space_grads.get(sp.key, 'linear-gradient(100deg,#2E73E0,#C0379A)')})

        # Recent activity feed from latest bookings + signups.
        activity = []
        for b in Booking.objects.select_related('space', 'user').order_by('-created_at')[:4]:
            if b.is_cancelled:
                activity.append({'icon': 'x-circle', 'iconBg': 'rgba(226,58,75,.14)', 'iconColor': '#F06A78',
                                 'text': f'{b.user.full_name} cancelled {b.space.name}', 'time': _ago(b.created_at)})
            else:
                activity.append({'icon': 'calendar-plus', 'iconBg': 'rgba(46,115,224,.16)', 'iconColor': '#6BA4F5',
                                 'text': f'{b.user.full_name} booked {b.space.name}'
                                         + (f' · {b.unit}' if b.unit else ''), 'time': _ago(b.created_at)})
        for u in User.objects.filter(role=User.Role.MEMBER, is_active=True).order_by('-date_joined')[:2]:
            activity.append({'icon': 'user-plus', 'iconBg': 'rgba(192,55,154,.16)', 'iconColor': '#E36FBF',
                             'text': f'New member — {u.full_name}', 'time': _ago(u.date_joined)})

        return Response({'kpis': kpis, 'chart': chart, 'occupancy': occupancy, 'activity': activity})


def _pct(now, prev):
    now, prev = float(now or 0), float(prev or 0)
    if prev == 0:
        return '+100%' if now > 0 else '0%'
    change = round((now - prev) / prev * 100)
    return f'{"+" if change >= 0 else ""}{change}%'


def _add_months(year, month, delta):
    idx = (year * 12 + (month - 1)) + delta
    return idx // 12, idx % 12 + 1
