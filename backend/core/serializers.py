from decimal import Decimal
from django.contrib.auth.models import User
from django.utils import timezone
from rest_framework import serializers
from .models import Customer, Loan, Payment, PaymentTransaction, SiteContent
from .services import get_customer_loan_summary


def _build_photo_url(request, photo):
    if not photo:
        return None
    return request.build_absolute_uri(photo.url) if request else photo.url


class CustomerSerializer(serializers.ModelSerializer):
    photo_url = serializers.SerializerMethodField()
    loan_summary = serializers.SerializerMethodField()

    class Meta:
        model = Customer
        fields = '__all__'
        read_only_fields = ('created_at',)

    def get_photo_url(self, obj):
        return _build_photo_url(self.context.get('request'), obj.photo)

    def get_loan_summary(self, obj):
        summary = get_customer_loan_summary(obj)
        return {
            'loan_amount': str(summary['loan_amount']),
            'finance_type': summary['finance_type'],
            'total_payable_amount': str(summary['total_payable_amount']),
            'installment_amount': str(summary['installment_amount']),
            'total_amount_paid': str(summary['total_amount_paid']),
            'remaining_balance': str(summary['remaining_balance']),
            'next_due_date': summary['next_due_date'].isoformat() if summary['next_due_date'] else None,
            'payment_status': summary['payment_status'],
            'overdue_days': summary['overdue_days'],
            'overdue_amount': str(summary['overdue_amount']),
            'active_loan_count': summary['active_loan_count'],
        }


class LoanSerializer(serializers.ModelSerializer):
    customer_name = serializers.CharField(source='customer.full_name', read_only=True)
    customer_code = serializers.CharField(source='customer.customer_id', read_only=True)
    customer_phone = serializers.CharField(source='customer.phone', read_only=True)
    customer_photo_url = serializers.SerializerMethodField()
    total_interest = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    total_payable = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    installment_count = serializers.IntegerField(read_only=True)
    installment_amount = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    total_paid = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    remaining_balance = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    next_due_date = serializers.SerializerMethodField()
    overdue_days = serializers.SerializerMethodField()
    overdue_amount = serializers.SerializerMethodField()
    paid_installments = serializers.SerializerMethodField()
    total_installments = serializers.SerializerMethodField()

    class Meta:
        model = Loan
        fields = '__all__'
        read_only_fields = ('created_at',)
        extra_kwargs = {
            'idempotency_key': {'validators': [], 'required': False, 'allow_null': True, 'allow_blank': True},
        }

    def validate_idempotency_key(self, value):
        cleaned = (value or '').strip()
        return cleaned or None

    def validate_term_months(self, value):
        if value <= Decimal('0.00'):
            raise serializers.ValidationError('Loan term must be greater than zero.')
        return value

    def get_customer_photo_url(self, obj):
        return _build_photo_url(self.context.get('request'), obj.customer.photo)

    def get_next_due_date(self, obj):
        dates = [p.due_date for p in obj.payments.all() if p.status != 'paid' and p.due_date]
        return min(dates).isoformat() if dates else None

    def get_overdue_days(self, obj):
        return max((p.overdue_days for p in obj.payments.all()), default=0)

    def get_overdue_amount(self, obj):
        total = sum(
            (p.remaining_amount for p in obj.payments.all() if p.status == 'overdue' or (p.overdue_days > 0 and p.remaining_amount > 0)),
            Decimal('0.00'),
        )
        return str(total)

    def get_paid_installments(self, obj):
        return sum(1 for p in obj.payments.all() if p.status == 'paid')

    def get_total_installments(self, obj):
        return obj.payments.count()


class PaymentSerializer(serializers.ModelSerializer):
    loan_number = serializers.CharField(source='loan.loan_number', read_only=True)
    repayment_frequency = serializers.CharField(source='loan.repayment_frequency', read_only=True)
    customer_id = serializers.IntegerField(source='loan.customer.id', read_only=True)
    customer_code = serializers.CharField(source='loan.customer.customer_id', read_only=True)
    customer_name = serializers.CharField(source='loan.customer.full_name', read_only=True)
    customer_phone = serializers.CharField(source='loan.customer.phone', read_only=True)
    customer_photo_url = serializers.SerializerMethodField()
    remaining_amount = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)

    class Meta:
        model = Payment
        fields = '__all__'
        read_only_fields = ('created_at', 'updated_at', 'overdue_days')
        extra_kwargs = {
            'idempotency_key': {'validators': [], 'required': False, 'allow_null': True, 'allow_blank': True},
        }

    def validate_idempotency_key(self, value):
        cleaned = (value or '').strip()
        return cleaned or None

    def get_customer_photo_url(self, obj):
        return _build_photo_url(self.context.get('request'), obj.loan.customer.photo)

    def validate(self, attrs):
        amount = attrs.get('amount', getattr(self.instance, 'amount', Decimal('0.00')))
        paid_amount = attrs.get('paid_amount', getattr(self.instance, 'paid_amount', Decimal('0.00')))
        paid_date = attrs.get('paid_date', getattr(self.instance, 'paid_date', None))
        due_date = attrs.get('due_date', getattr(self.instance, 'due_date', None))

        if amount is not None and amount <= Decimal('0.00'):
            raise serializers.ValidationError({'amount': 'Installment amount must be greater than zero.'})
        if paid_amount is not None and paid_amount < Decimal('0.00'):
            raise serializers.ValidationError({'paid_amount': 'Paid amount cannot be negative.'})

        # Legacy support: if paid_date is set without explicit paid_amount, treat as fully paid
        if paid_date and (paid_amount is None or paid_amount == Decimal('0.00')) and 'paid_amount' not in attrs:
            paid_amount = amount
            attrs['paid_amount'] = amount

        if paid_amount is not None and amount is not None and paid_amount > amount:
            raise serializers.ValidationError({'paid_amount': 'Paid amount cannot exceed scheduled installment amount.'})

        today = timezone.localdate()
        if amount and paid_amount >= amount:
            attrs['status'] = 'paid'
            attrs['overdue_days'] = 0
            if not paid_date:
                attrs['paid_date'] = today
        elif paid_amount and paid_amount > Decimal('0.00'):
            attrs['status'] = 'partially_paid'
            attrs['overdue_days'] = max(0, (today - due_date).days) if due_date and due_date < today else 0
        elif due_date and due_date < today:
            attrs['status'] = 'overdue'
            attrs['overdue_days'] = (today - due_date).days
        else:
            attrs['status'] = 'pending'
            attrs['overdue_days'] = 0

        return attrs


class PaymentTransactionSerializer(serializers.ModelSerializer):
    loan_number = serializers.CharField(source='loan.loan_number', read_only=True)
    repayment_frequency = serializers.CharField(source='loan.repayment_frequency', read_only=True)
    customer_id = serializers.IntegerField(source='loan.customer.id', read_only=True)
    customer_code = serializers.CharField(source='loan.customer.customer_id', read_only=True)
    customer_name = serializers.CharField(source='loan.customer.full_name', read_only=True)
    installment_number = serializers.IntegerField(source='payment.installment_number', read_only=True)
    installment_status = serializers.CharField(source='payment.status', read_only=True)
    payment_due_date = serializers.DateField(source='payment.due_date', read_only=True)

    class Meta:
        model = PaymentTransaction
        fields = '__all__'
        read_only_fields = ('created_at',)


class RecordPaymentSerializer(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=14, decimal_places=2)
    payment_date = serializers.DateField(required=False, default=timezone.localdate)
    reference = serializers.CharField(max_length=80, required=False, allow_blank=True, default='')
    notes = serializers.CharField(required=False, allow_blank=True, default='')
    idempotency_key = serializers.CharField(max_length=64, required=False, allow_blank=True, default='')

    def validate_amount(self, value):
        if value <= Decimal('0.00'):
            raise serializers.ValidationError('Payment amount must be greater than zero.')
        return value


class SiteContentSerializer(serializers.ModelSerializer):
    class Meta:
        model = SiteContent
        fields = '__all__'
        read_only_fields = ('updated_at',)


class AdminUserSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, required=False, min_length=10)

    class Meta:
        model = User
        fields = ('id', 'username', 'email', 'first_name', 'last_name', 'is_active', 'password')

    def create(self, validated_data):
        password = validated_data.pop('password')
        user = User(**validated_data, is_staff=True)
        user.set_password(password)
        user.save()
        return user

    def update(self, instance, validated_data):
        password = validated_data.pop('password', None)
        for key, value in validated_data.items():
            setattr(instance, key, value)
        if password:
            instance.set_password(password)
        instance.is_staff = True
        instance.save()
        return instance
