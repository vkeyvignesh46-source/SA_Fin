from decimal import Decimal
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from rest_framework import status as http_status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Customer, Loan, Payment, PaymentTransaction, SiteContent
from .permissions import IsFinanceAdmin
from .serializers import (
    AdminUserSerializer,
    CustomerSerializer,
    LoanSerializer,
    PaymentSerializer,
    PaymentTransactionSerializer,
    RecordPaymentSerializer,
    SiteContentSerializer,
)
from .services import record_installment_payment, refresh_payment_statuses


def _extract_idempotency_key(request):
    raw = request.data.get('idempotency_key') if hasattr(request, 'data') and isinstance(request.data, dict) else None
    if not raw:
        raw = request.headers.get('Idempotency-Key', '')
    cleaned = str(raw or '').strip()
    return cleaned[:64] if cleaned else None


class AdminViewSet(viewsets.ModelViewSet):
    permission_classes = [IsFinanceAdmin]


class CustomerViewSet(AdminViewSet):
    queryset = Customer.objects.all().order_by('-created_at')
    serializer_class = CustomerSerializer

    def get_queryset(self):
        refresh_payment_statuses()
        qs = Customer.objects.prefetch_related('loans__payments').all().order_by('-created_at')
        search = self.request.query_params.get('search', '').strip()
        if search:
            qs = qs.filter(
                Q(customer_id__icontains=search)
                | Q(full_name__icontains=search)
                | Q(phone__icontains=search)
                | Q(email__icontains=search)
            )
        frequency = self.request.query_params.get('frequency', '').strip().lower()
        if frequency in ('monthly', 'weekly'):
            qs = qs.filter(loans__repayment_frequency=frequency).distinct()
        return qs

    @action(detail=True, methods=['get'], url_path='details')
    def details(self, request, pk=None):
        refresh_payment_statuses()
        customer = self.get_object()
        customer_data = CustomerSerializer(customer, context={'request': request}).data
        loans = Loan.objects.filter(customer=customer).prefetch_related('payments').order_by('-created_at')
        payments = Payment.objects.filter(loan__customer=customer).select_related('loan', 'loan__customer').order_by('due_date', 'installment_number')
        transactions = PaymentTransaction.objects.filter(loan__customer=customer).select_related('loan', 'payment').order_by('-payment_date', '-created_at')
        return Response({
            'customer': customer_data,
            'loans': LoanSerializer(loans, many=True, context={'request': request}).data,
            'payments': PaymentSerializer(payments, many=True, context={'request': request}).data,
            'transactions': PaymentTransactionSerializer(transactions, many=True, context={'request': request}).data,
        })


class LoanViewSet(AdminViewSet):
    queryset = Loan.objects.select_related('customer').prefetch_related('payments').all().order_by('-created_at')
    serializer_class = LoanSerializer

    def get_queryset(self):
        refresh_payment_statuses()
        qs = Loan.objects.select_related('customer').prefetch_related('payments').all().order_by('-created_at')
        frequency = self.request.query_params.get('frequency', '').strip().lower()
        if frequency in ('monthly', 'weekly'):
            qs = qs.filter(repayment_frequency=frequency)
        loan_status = self.request.query_params.get('status', '').strip().lower()
        if loan_status:
            qs = qs.filter(status=loan_status)
        customer_id = self.request.query_params.get('customer')
        if customer_id:
            qs = qs.filter(customer_id=customer_id)
        return qs

    def create(self, request, *args, **kwargs):
        idempotency_key = _extract_idempotency_key(request)
        if idempotency_key:
            existing = (
                Loan.objects.select_related('customer')
                .prefetch_related('payments')
                .filter(idempotency_key=idempotency_key)
                .first()
            )
            if existing:
                return Response(self.get_serializer(existing).data, status=http_status.HTTP_200_OK)

        data = request.data.copy() if hasattr(request.data, 'copy') else dict(request.data)
        if idempotency_key and not data.get('idempotency_key'):
            data['idempotency_key'] = idempotency_key

        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)

        try:
            with transaction.atomic():
                loan = serializer.save()
                loan.generate_schedule()
        except IntegrityError:
            if idempotency_key:
                existing = (
                    Loan.objects.select_related('customer')
                    .prefetch_related('payments')
                    .filter(idempotency_key=idempotency_key)
                    .first()
                )
                if existing:
                    return Response(self.get_serializer(existing).data, status=http_status.HTTP_200_OK)
            return Response(
                {'detail': 'Duplicate loan detected. Please check the loan number.'},
                status=http_status.HTTP_400_BAD_REQUEST,
            )

        headers = self.get_success_headers(serializer.data)
        return Response(self.get_serializer(loan).data, status=http_status.HTTP_201_CREATED, headers=headers)

    def perform_update(self, serializer):
        schedule_fields = ('principal_amount', 'annual_interest_rate', 'term_months', 'repayment_frequency', 'start_date')
        old_values = {f: getattr(serializer.instance, f) for f in schedule_fields}
        with transaction.atomic():
            loan = serializer.save()
            terms_changed = any(getattr(loan, f) != old_values[f] for f in schedule_fields)
            has_recorded_payments = (
                loan.payments.filter(paid_amount__gt=0).exists()
                or loan.transactions.exists()
            )
            if terms_changed and not has_recorded_payments:
                loan.generate_schedule(overwrite=True)

    @action(detail=True, methods=['post'], url_path='generate-schedule')
    def generate_schedule(self, request, pk=None):
        try:
            with transaction.atomic():
                loan = Loan.objects.select_for_update().get(pk=pk)
                if loan.payments.exists():
                    return Response(
                        {'detail': 'Installment schedule already exists for this loan.'},
                        status=http_status.HTTP_400_BAD_REQUEST,
                    )
                payments = loan.generate_schedule()
        except Loan.DoesNotExist:
            return Response({'detail': 'Loan not found.'}, status=http_status.HTTP_404_NOT_FOUND)
        return Response(
            PaymentSerializer(payments, many=True, context={'request': request}).data,
            status=http_status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=['get'], url_path='installments')
    def installments(self, request, pk=None):
        refresh_payment_statuses()
        loan = self.get_object()
        payments = loan.payments.select_related('loan', 'loan__customer').order_by('installment_number', 'due_date')
        return Response(PaymentSerializer(payments, many=True, context={'request': request}).data)


class PaymentViewSet(AdminViewSet):
    serializer_class = PaymentSerializer

    def get_queryset(self):
        refresh_payment_statuses()
        qs = Payment.objects.select_related('loan', 'loan__customer').all().order_by('due_date', 'installment_number')
        frequency = self.request.query_params.get('frequency', '').strip().lower()
        if frequency in ('monthly', 'weekly'):
            qs = qs.filter(loan__repayment_frequency=frequency)
        payment_status = self.request.query_params.get('status', '').strip().lower()
        if payment_status:
            qs = qs.filter(status=payment_status)
        loan_id = self.request.query_params.get('loan')
        if loan_id:
            qs = qs.filter(loan_id=loan_id)
        customer_id = self.request.query_params.get('customer')
        if customer_id:
            qs = qs.filter(loan__customer_id=customer_id)
        return qs

    def create(self, request, *args, **kwargs):
        idempotency_key = _extract_idempotency_key(request)
        if idempotency_key:
            existing = (
                Payment.objects.select_related('loan', 'loan__customer')
                .filter(idempotency_key=idempotency_key)
                .first()
            )
            if existing:
                return Response(self.get_serializer(existing).data, status=http_status.HTTP_200_OK)

        data = request.data.copy() if hasattr(request.data, 'copy') else dict(request.data)
        if idempotency_key and not data.get('idempotency_key'):
            data['idempotency_key'] = idempotency_key

        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)

        try:
            with transaction.atomic():
                payment = serializer.save()
                payment.loan.refresh_status()
        except IntegrityError:
            if idempotency_key:
                existing = (
                    Payment.objects.select_related('loan', 'loan__customer')
                    .filter(idempotency_key=idempotency_key)
                    .first()
                )
                if existing:
                    return Response(self.get_serializer(existing).data, status=http_status.HTTP_200_OK)
            return Response(
                {'detail': 'Duplicate payment record detected.'},
                status=http_status.HTTP_400_BAD_REQUEST,
            )

        return Response(self.get_serializer(payment).data, status=http_status.HTTP_201_CREATED)

    def perform_update(self, serializer):
        with transaction.atomic():
            payment = serializer.save()
            payment.loan.refresh_status()

    @action(detail=True, methods=['post'], url_path='record-payment')
    def record_payment(self, request, pk=None):
        serializer = RecordPaymentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        idempotency_key = data.get('idempotency_key') or _extract_idempotency_key(request) or ''
        try:
            payment, tx = record_installment_payment(
                payment_id=pk,
                amount=data['amount'],
                payment_date=data.get('payment_date'),
                reference=data.get('reference', ''),
                notes=data.get('notes', ''),
                idempotency_key=idempotency_key,
            )
        except Payment.DoesNotExist:
            return Response({'detail': 'Installment not found.'}, status=http_status.HTTP_404_NOT_FOUND)
        except DjangoValidationError as exc:
            msg = exc.messages[0] if hasattr(exc, 'messages') and exc.messages else str(exc)
            return Response({'detail': msg}, status=http_status.HTTP_400_BAD_REQUEST)

        return Response({
            'payment': PaymentSerializer(payment, context={'request': request}).data,
            'transaction': PaymentTransactionSerializer(tx, context={'request': request}).data,
        }, status=http_status.HTTP_200_OK)


class PaymentTransactionViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsFinanceAdmin]
    serializer_class = PaymentTransactionSerializer

    def get_queryset(self):
        qs = PaymentTransaction.objects.select_related('loan', 'loan__customer', 'payment').all().order_by('-payment_date', '-created_at')
        loan_id = self.request.query_params.get('loan')
        if loan_id:
            qs = qs.filter(loan_id=loan_id)
        customer_id = self.request.query_params.get('customer')
        if customer_id:
            qs = qs.filter(loan__customer_id=customer_id)
        frequency = self.request.query_params.get('frequency', '').strip().lower()
        if frequency in ('monthly', 'weekly'):
            qs = qs.filter(loan__repayment_frequency=frequency)
        return qs


class SiteContentViewSet(viewsets.ModelViewSet):
    queryset = SiteContent.objects.all()
    serializer_class = SiteContentSerializer

    def get_permissions(self):
        if self.action in ['list', 'retrieve']:
            return [AllowAny()]
        return [IsFinanceAdmin()]


class AdminUserViewSet(AdminViewSet):
    queryset = User.objects.filter(is_staff=True).order_by('username')
    serializer_class = AdminUserSerializer

    def perform_destroy(self, instance):
        instance.is_active = False
        instance.save()


class DashboardView(APIView):
    permission_classes = [IsFinanceAdmin]

    def get(self, request):
        refresh_payment_statuses()
        loans = list(Loan.objects.prefetch_related('payments').all())
        payments = list(Payment.objects.select_related('loan', 'loan__customer').all())

        total_customers = Customer.objects.count()
        active_loans = sum(1 for l in loans if l.status in ('active', 'overdue'))
        total_loan_amount = sum((l.principal_amount for l in loans), Decimal('0.00'))
        total_payable_amount = sum((l.total_payable for l in loans), Decimal('0.00'))
        loan_portfolio = sum((l.principal_amount for l in loans if l.status in ('active', 'pending', 'overdue')), Decimal('0.00'))

        total_amount_collected = sum((p.paid_amount for p in payments), Decimal('0.00'))
        total_overdue_amount = sum(
            (p.remaining_amount for p in payments if p.status == 'overdue' or (p.overdue_days > 0 and p.remaining_amount > 0)),
            Decimal('0.00'),
        )
        total_pending_amount = sum(
            (p.remaining_amount for p in payments if p.status in ('pending', 'partially_paid') and p.overdue_days == 0),
            Decimal('0.00'),
        )

        total_paid_installments = sum(1 for p in payments if p.status == 'paid')
        total_pending_installments = sum(1 for p in payments if p.status == 'pending')
        total_partially_paid_installments = sum(1 for p in payments if p.status == 'partially_paid')
        total_overdue_installments = sum(1 for p in payments if p.status == 'overdue')

        overdue_items = [
            p for p in payments
            if p.status == 'overdue' or (p.overdue_days > 0 and p.remaining_amount > 0)
        ]
        overdue_items.sort(key=lambda p: (-p.overdue_days, p.due_date))

        return Response({
            'customers': total_customers,
            'total_customers': total_customers,
            'active_loans': active_loans,
            'loan_portfolio': str(loan_portfolio),
            'total_loan_amount': str(total_loan_amount),
            'total_payable_amount': str(total_payable_amount),
            'total_amount_collected': str(total_amount_collected),
            'total_pending_amount': str(total_pending_amount),
            'total_overdue_amount': str(total_overdue_amount),
            'total_paid_installments': total_paid_installments,
            'total_pending_installments': total_pending_installments,
            'total_partially_paid_installments': total_partially_paid_installments,
            'total_overdue_installments': total_overdue_installments,
            'pending_payments': total_pending_installments + total_overdue_installments + total_partially_paid_installments,
            'overdue_payments': total_overdue_installments,
            'overdue_installments': PaymentSerializer(overdue_items[:20], many=True, context={'request': request}).data,
        })
