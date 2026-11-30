from rest_framework import viewsets, status, generics, permissions
from rest_framework.decorators import action
from rest_framework.response import Response
from django_filters.rest_framework import DjangoFilterBackend
from django_filters import rest_framework as django_filters
from rest_framework import filters
from django.utils import timezone

from .models import Lead, LeadStatusHistory, LeadFollowUp, LeadCrossCheck, CallLog, PhoneComment
from .serializers import (
    LeadSerializer, LeadStatusHistorySerializer, LeadFollowUpSerializer,
    LeadCrossCheckSerializer, CallLogSerializer, PhoneCommentSerializer, PublicLeadSerializer,
    LEAD_SOURCE_CHOICES_LIST, LEAD_STATUS_CHOICES_LIST, LEAD_BUCKET_CHOICES_LIST,
    FOLLOW_UP_TYPE_CHOICES_LIST,
)


class LeadFilter(django_filters.FilterSet):
    from_date = django_filters.DateFilter(field_name='created_on', lookup_expr='date__gte')
    to_date = django_filters.DateFilter(field_name='created_on', lookup_expr='date__lte')

    class Meta:
        model = Lead
        fields = ['status', 'bucket', 'lead_source', 'assigned_employee', 'created_by_identifier', 'from_date', 'to_date']


class LeadViewSet(viewsets.ModelViewSet):
    """ViewSet for Lead management - Module 2"""
    queryset = Lead.objects.select_related(
        'assigned_employee', 'interested_project'
    ).filter(is_deleted=False)
    serializer_class = LeadSerializer
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_class = LeadFilter
    search_fields = ['name', 'mobile', 'email', 'code']
    ordering_fields = ['created_on', 'status', 'name']
    ordering = ['-created_on']

    def get_queryset(self):
        from utils import apply_data_scope
        qs = super().get_queryset()
        return apply_data_scope(qs, self.request.user, 'lead', employee_field='assigned_employee')

    def perform_create(self, serializer):
        serializer.save()

    def perform_update(self, serializer):
        instance = self.get_object()
        instance._previous_status = instance.status
        serializer.save()

    @action(detail=False, methods=['post'])
    def cross_check(self, request):
        """Module 3: Cross Lead Check"""
        mobile = request.data.get('mobile', '').strip()
        alternate_number = request.data.get('alternate_number', '').strip()
        email = request.data.get('email', '').strip()

        if not any([mobile, alternate_number, email]):
            return Response(
                {'has_duplicates': False, 'duplicates': [], 'message': 'No fields provided'},
                status=status.HTTP_400_BAD_REQUEST
            )

        from django.db.models import Q
        dup_q = Q()
        if mobile:
            dup_q |= Q(mobile=mobile)
        if alternate_number:
            dup_q |= Q(alternate_number=alternate_number)
        if email:
            dup_q |= Q(email__iexact=email)

        duplicates = Lead.objects.filter(dup_q).filter(is_deleted=False).distinct()

        if duplicates.exists():
            dup_list = []
            for dup in duplicates:
                match_field = 'unknown'
                match_value = ''
                if mobile and dup.mobile == mobile:
                    match_field, match_value = 'mobile', mobile
                elif alternate_number and dup.alternate_number == alternate_number:
                    match_field, match_value = 'alternate_number', alternate_number
                elif email and dup.email and dup.email.lower() == email.lower():
                    match_field, match_value = 'email', email

                last_fu = dup.follow_ups.order_by('-follow_up_date').values_list('follow_up_date', flat=True).first()
                emp = dup.assigned_employee
                emp_name = (
                    f"{emp.first_name} {emp.last_name}".strip() or emp.username
                ) if emp else None

                dup_list.append({
                    'lead': {
                        'id': str(dup.id),
                        'code': dup.code,
                        'name': dup.name,
                        'status': dup.get_status_display(),
                        'last_follow_up_date': last_fu.isoformat() if last_fu else None,
                        'assigned_employee': {'name': emp_name} if emp_name else None,
                    },
                    'match_field': match_field,
                    'match_value': match_value,
                })

            return Response({
                'has_duplicates': True,
                'duplicates': dup_list,
                'message': f'Found {duplicates.count()} duplicate lead(s)',
            })

        return Response({'has_duplicates': False, 'duplicates': [], 'message': 'No duplicates found'})

    @action(detail=True, methods=['get'])
    def status_history(self, request, pk=None):
        """Get status change history for a lead"""
        lead = self.get_object()
        history = lead.status_history.all()
        serializer = LeadStatusHistorySerializer(history, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=['patch'])
    def update_status(self, request, pk=None):
        """Update lead status and record history"""
        lead = self.get_object()
        new_status = request.data.get('status')
        remarks = request.data.get('remarks', '')

        if not new_status:
            return Response({'error': 'status is required'}, status=status.HTTP_400_BAD_REQUEST)

        old_status = lead.status
        lead.status = new_status
        lead.save(update_fields=['status'])

        LeadStatusHistory.objects.create(
            lead=lead,
            from_status=old_status,
            to_status=new_status,
            changed_by=request.user,
            remarks=remarks,
        )

        return Response(LeadSerializer(lead, context={'request': request}).data)

    @action(detail=False, methods=['get'])
    def choices(self, request):
        """Get all dropdown choices"""
        return Response({
            'lead_sources': LEAD_SOURCE_CHOICES_LIST,
            'lead_statuses': LEAD_STATUS_CHOICES_LIST,
            'lead_buckets': LEAD_BUCKET_CHOICES_LIST,
            'follow_up_types': FOLLOW_UP_TYPE_CHOICES_LIST,
        })

    @action(detail=False, methods=['get'])
    def stats(self, request):
        """Lead statistics for dashboard"""
        today = timezone.now().date()
        qs = Lead.objects.filter(is_deleted=False)

        return Response({
            'total': qs.count(),
            'today': qs.filter(created_on__date=today).count(),
            'ongoing': qs.filter(status='ONGOING').count(),
            'live': qs.filter(status='LIVE').count(),
            'dead': qs.filter(status='DEAD').count(),
            'by_source': list(
                qs.values('lead_source').annotate(
                    count=__import__('django.db.models', fromlist=['Count']).Count('id')
                ).order_by('-count')
            ),
        })

    @action(detail=False, methods=['get'])
    def export(self, request):
        """Export current filtered leads as Excel or PDF"""
        from django.http import HttpResponse
        from rest_framework.exceptions import PermissionDenied
        from RealEstateReports.services import export_to_excel, export_to_pdf

        # Check export permission
        if not request.user.is_superuser and not request.user.has_perm('Lead.export_lead'):
            raise PermissionDenied('You do not have permission to export leads.')

        export_format = request.query_params.get('export_type', 'excel')

        # Apply same filters as list view
        qs = self.filter_queryset(self.get_queryset())

        # Build export data
        data = []
        for lead in qs[:5000]:  # Cap at 5000 for performance
            emp = lead.assigned_employee
            emp_name = f"{emp.first_name} {emp.last_name}".strip() or emp.username if emp else '-'
            data.append({
                'code': lead.code or '',
                'name': lead.name,
                'mobile': lead.mobile,
                'email': lead.email or '-',
                'lead_source': lead.get_lead_source_display(),
                'status': lead.get_status_display(),
                'assigned_employee': emp_name,
                'budget': lead.budget or '-',
                'preferred_area': lead.preferred_area or '-',
                'property_requirement': lead.property_requirement or '-',
                'created_on': lead.created_on.strftime('%d-%b-%Y') if lead.created_on else '-',
            })

        columns = [
            {'key': 'code', 'label': 'Lead ID'},
            {'key': 'name', 'label': 'Name'},
            {'key': 'mobile', 'label': 'Mobile'},
            {'key': 'email', 'label': 'Email'},
            {'key': 'lead_source', 'label': 'Source'},
            {'key': 'status', 'label': 'Status'},
            {'key': 'assigned_employee', 'label': 'Assigned To'},
            {'key': 'budget', 'label': 'Budget'},
            {'key': 'preferred_area', 'label': 'Preferred Area'},
            {'key': 'property_requirement', 'label': 'Property Type'},
            {'key': 'created_on', 'label': 'Created On'},
        ]

        if export_format == 'pdf':
            content = export_to_pdf(data, columns, 'Lead Report')
            response = HttpResponse(content, content_type='application/pdf')
            response['Content-Disposition'] = 'attachment; filename="Lead_Report.pdf"'
            return response
        else:
            content = export_to_excel(data, columns, 'Leads')
            response = HttpResponse(
                content,
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            )
            response['Content-Disposition'] = 'attachment; filename="Lead_Report.xlsx"'
            return response


class FollowUpFilter(django_filters.FilterSet):
    from_date = django_filters.DateFilter(field_name='follow_up_date', lookup_expr='gte')
    to_date = django_filters.DateFilter(field_name='follow_up_date', lookup_expr='lte')

    class Meta:
        model = LeadFollowUp
        fields = ['lead', 'follow_up_type', 'from_date', 'to_date']


class LeadFollowUpViewSet(viewsets.ModelViewSet):
    """ViewSet for Lead Follow-ups - Module 4"""
    queryset = LeadFollowUp.objects.select_related('lead', 'created_by').filter(lead__is_deleted=False)
    serializer_class = LeadFollowUpSerializer
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_class = FollowUpFilter
    search_fields = ['lead__name', 'lead__mobile', 'lead__code', 'discussion_notes']
    ordering_fields = ['follow_up_date', 'next_follow_up_date']
    ordering = ['-follow_up_date']

    def get_queryset(self):
        from utils import apply_data_scope
        from django.db.models import Q
        qs = super().get_queryset()
        user = self.request.user

        if user.is_superuser or user.is_staff:
            return apply_data_scope(qs, user, 'followup', employee_field='lead__assigned_employee')

        # OWN/TEAM: scoped by lead's assigned employee OR created_by (direct FK)
        scope = getattr(user, 'followup_data_scope', 'OWN')
        if scope == 'ALL':
            return qs

        if scope == 'TEAM':
            from Users.models import User as UserModel
            team_ids = {user.id}
            if hasattr(user, 'get_team_users'):
                for m in user.get_team_users():
                    team_ids.add(m.id)
            return qs.filter(
                Q(lead__assigned_employee__in=team_ids) | Q(created_by__in=team_ids)
            ).distinct()

        # OWN
        return qs.filter(
            Q(lead__assigned_employee=user) | Q(created_by=user)
        ).distinct()

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)

    @action(detail=False, methods=['get'])
    def due_today(self, request):
        """Get follow-ups due today"""
        today = timezone.now().date()
        followups = self.get_queryset().filter(next_follow_up_date=today)
        serializer = LeadFollowUpSerializer(followups, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def overdue(self, request):
        """Get overdue follow-ups"""
        today = timezone.now().date()
        followups = self.get_queryset().filter(
            next_follow_up_date__lt=today
        ).exclude(lead__status__in=['DEAD'])
        serializer = LeadFollowUpSerializer(followups, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def reminders(self, request):
        """
        Notification reminders for the logged-in user.
        Returns follow-ups where next_follow_up_date <= today (today + overdue).
        Also returns server_now (ISO) so the frontend can classify
        Upcoming vs Missed without relying on client clock.
        - Superuser / staff: sees all
        - Regular user: sees leads assigned to them OR created by them
        Sorted by next_follow_up_date asc, then follow_up_time asc (nulls last).
        """
        from django.db.models import Q

        now = timezone.now()
        today = now.date()
        user = request.user

        qs = self.get_queryset().filter(
            next_follow_up_date__lte=today
        ).exclude(
            lead__status__in=['DEAD']
        )

        if not user.is_superuser and not user.is_staff and not getattr(user, 'is_admin', False):
            qs = qs.filter(
                Q(lead__assigned_employee=user) | Q(created_by=user)
            )

        # Sort: date asc (oldest overdue first), then time asc (nulls last)
        qs = qs.order_by('next_follow_up_date', 'follow_up_time')

        serializer = LeadFollowUpSerializer(qs, many=True)
        data = serializer.data

        return Response({
            'server_now': now.isoformat(),   # e.g. "2026-07-21T13:45:00+05:30"
            'count': len(data),
            'results': data,
        })

    @action(detail=False, methods=['get'])
    def export(self, request):
        """Export current filtered follow-ups as Excel or PDF"""
        from django.http import HttpResponse
        from rest_framework.exceptions import PermissionDenied
        from RealEstateReports.services import export_to_excel, export_to_pdf

        # Check export permission
        if not request.user.is_superuser and not request.user.has_perm('Lead.export_leadfollowup'):
            raise PermissionDenied('You do not have permission to export follow-ups.')

        export_format = request.query_params.get('export_type', 'excel')

        qs = self.filter_queryset(self.get_queryset())

        data = []
        for fu in qs[:5000]:
            lead = fu.lead
            created_by = fu.created_by
            data.append({
                'lead_code': lead.code if lead else '-',
                'lead_name': lead.name if lead else '-',
                'lead_mobile': lead.mobile if lead else '-',
                'follow_up_date': fu.follow_up_date.strftime('%d-%b-%Y') if fu.follow_up_date else '-',
                'follow_up_time': fu.follow_up_time.strftime('%H:%M') if fu.follow_up_time else '-',
                'follow_up_type': fu.get_follow_up_type_display() if hasattr(fu, 'get_follow_up_type_display') else fu.follow_up_type,
                'discussion_notes': fu.discussion_notes or '-',
                'next_follow_up_date': fu.next_follow_up_date.strftime('%d-%b-%Y') if fu.next_follow_up_date else '-',
                'created_by': f"{created_by.first_name} {created_by.last_name}".strip() or created_by.username if created_by else '-',
            })

        columns = [
            {'key': 'lead_code', 'label': 'Lead ID'},
            {'key': 'lead_name', 'label': 'Lead Name'},
            {'key': 'lead_mobile', 'label': 'Mobile'},
            {'key': 'follow_up_date', 'label': 'Follow-up Date'},
            {'key': 'follow_up_time', 'label': 'Time'},
            {'key': 'follow_up_type', 'label': 'Type'},
            {'key': 'discussion_notes', 'label': 'Notes'},
            {'key': 'next_follow_up_date', 'label': 'Next Follow-up'},
            {'key': 'created_by', 'label': 'Created By'},
        ]

        if export_format == 'pdf':
            content = export_to_pdf(data, columns, 'Follow-up Report')
            response = HttpResponse(content, content_type='application/pdf')
            response['Content-Disposition'] = 'attachment; filename="FollowUp_Report.pdf"'
            return response
        else:
            content = export_to_excel(data, columns, 'Follow-ups')
            response = HttpResponse(
                content,
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            )
            response['Content-Disposition'] = 'attachment; filename="FollowUp_Report.xlsx"'
            return response


class CallLogViewSet(viewsets.ModelViewSet):
    """
    ViewSet for Call Logs — synced from Android mobile app.

    POST   /api/lead/call-logs/                        — sync a call log
    GET    /api/lead/call-logs/                        — list (filter by ?phone_number=, ?call_type=, ?from_date=, ?to_date=)
    GET    /api/lead/call-logs/{id}/                   — retrieve single
    PATCH  /api/lead/call-logs/{id}/                   — update
    GET    /api/lead/call-logs/summary/                — call count per phone number
    """
    serializer_class = CallLogSerializer
    permission_classes = [permissions.IsAuthenticated]
    http_method_names = ['get', 'post', 'patch', 'head', 'options']
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_fields = ['call_type', 'device_platform']
    ordering_fields = ['called_at', 'created_at', 'duration_secs']
    ordering = ['-called_at']

    def get_queryset(self):
        user = self.request.user
        qs = CallLog.objects.select_related('lead', 'called_by')

        if not user.is_superuser and not user.is_staff and not getattr(user, 'is_admin', False):
            qs = qs.filter(called_by=user)

        # Filter by phone number
        phone = self.request.query_params.get('phone_number')
        if phone:
            qs = qs.filter(phone_number=phone)

        # Date range filters
        from_date = self.request.query_params.get('from_date')
        to_date = self.request.query_params.get('to_date')
        if from_date:
            qs = qs.filter(called_at__date__gte=from_date)
        if to_date:
            qs = qs.filter(called_at__date__lte=to_date)

        return qs.order_by('-called_at')

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        instance = serializer.save()

        out = self.get_serializer(instance)
        from rest_framework.response import Response
        from rest_framework import status as drf_status
        existing_before = getattr(serializer, '_was_existing', False)
        status_code = drf_status.HTTP_200_OK if existing_before else drf_status.HTTP_201_CREATED
        return Response(out.data, status=status_code)

    @action(detail=False, methods=['get'])
    def summary(self, request):
        """
        Returns call count per phone number for the current user.
        GET /api/lead/call-logs/summary/
        """
        from django.db.models import Count, Max
        user = request.user
        qs = CallLog.objects.all()
        if not user.is_superuser and not user.is_staff and not getattr(user, 'is_admin', False):
            qs = qs.filter(called_by=user)

        phone = request.query_params.get('phone_number')
        if phone:
            qs = qs.filter(phone_number=phone)

        data = list(
            qs.values('phone_number')
            .annotate(
                call_count=Count('id'),
                last_called_at=Max('called_at'),
            )
            .order_by('-call_count')
        )
        return Response({'count': len(data), 'results': data})


class PublicLeadCreateView(generics.CreateAPIView):
    """
    Public endpoint for lead creation from website contact forms.
    No authentication required.
    """
    serializer_class = PublicLeadSerializer
    permission_classes = [permissions.AllowAny]
    authentication_classes = []  # No auth needed

    def perform_create(self, serializer):
        serializer.save(
            lead_source='WEBSITE',
            status='ONGOING',
            bucket='NEW_LEAD',
            created_by_type='Website',
            created_by_identifier='public_form',
        )


class PhoneCommentViewSet(viewsets.ModelViewSet):
    """
    Phone number comments — one comment per phone per user (upserted).

    POST   /api/lead/phone-comments/            — create or update comment
    GET    /api/lead/phone-comments/            — list (?phone_number=, ?from_date=, ?to_date=)
    GET    /api/lead/phone-comments/?phone_number=xxx — get comment for a number
    GET    /api/lead/phone-comments/{id}/       — get single
    PATCH  /api/lead/phone-comments/{id}/       — update comment text
    DELETE /api/lead/phone-comments/{id}/       — delete
    """
    serializer_class = PhoneCommentSerializer
    permission_classes = [permissions.IsAuthenticated]
    http_method_names = ['get', 'post', 'patch', 'delete', 'head', 'options']
    filter_backends = [filters.OrderingFilter]
    ordering_fields = ['updated_at', 'created_at']
    ordering = ['-updated_at']

    def get_queryset(self):
        user = self.request.user
        qs = PhoneComment.objects.select_related('lead', 'commented_by')

        if not user.is_superuser and not user.is_staff and not getattr(user, 'is_admin', False):
            qs = qs.filter(commented_by=user)

        phone = self.request.query_params.get('phone_number')
        if phone:
            qs = qs.filter(phone_number=phone)

        from_date = self.request.query_params.get('from_date')
        to_date = self.request.query_params.get('to_date')
        if from_date:
            qs = qs.filter(updated_at__date__gte=from_date)
        if to_date:
            qs = qs.filter(updated_at__date__lte=to_date)

        return qs.order_by('-updated_at')
