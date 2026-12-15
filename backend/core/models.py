import calendar
import uuid
from datetime import timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
from django.db import models, transaction
from django.utils import timezone
from django.contrib.auth.models import User


def generate_transaction_id():
    return f'TXN-{uuid.uuid4().hex[:16].upper()}'


def add_months(source_date, months):
    """Add calendar months to a date, clamping day to the target month's length."""
    month = source_date.month - 1 + months
    year = source_date.year + month // 12
    month = month % 12 + 1
    day = min(source_date.day, calendar.monthrange(year, month)[1])
    return source_date.replace(year=year, month=month, day=day)


class Customer(models.Model):
    customer_id = models.CharField(max_length=30, unique=True)
    full_name = models.CharField(max_length=150)
    phone = models.CharField(max_length=20)
    email = models.EmailField(blank=True)
    address = models.TextField(blank=True)
    photo = models.ImageField(upload_to='customers/', blank=True, null=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f'{self.customer_id} - {self.full_name}'


class Loan(models.Model):
    STATUS = [('pending', 'Pending'), ('active', 'Active'), ('closed', 'Closed'), ('overdue', 'Overdue')]
    FREQUENCY = [('monthly', 'Monthly'), ('weekly', 'Weekly')]

    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name='loans')
    loan_number = models.CharField(max_length=30, unique=True)
    loan_type = models.CharField(max_length=80, default='Personal Loan')
    principal_amount = models.DecimalField(max_digits=14, decimal_places=2)
    annual_interest_rate = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    term_months = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal('12.00'))
    repayment_frequency = models.CharField(max_length=10, choices=FREQUENCY, default='monthly')
    start_date = models.DateField()
    status = models.CharField(max_length=20, choices=STATUS, default='pending')
    notes = models.TextField(blank=True)
    idempotency_key = models.CharField(max_length=64, blank=True, null=True, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=['customer', 'created_at']),
        ]

    @property
    def total_interest(self):
        # Flat/simple interest: principal x annual rate x duration in years.
        term = Decimal(str(self.term_months or 0))
        return (self.principal_amount * self.annual_interest_rate * term / Decimal('1200')).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )

    @property
    def total_payable(self):
        return (self.principal_amount + self.total_interest).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    @property
    def installment_count(self):
        term = Decimal(str(self.term_months or 0))
        if self.repayment_frequency == 'weekly':
            return max(1, int(((term * Decimal('52')) / Decimal('12')).to_integral_value(rounding=ROUND_CEILING)))
        return max(1, int(term.to_integral_value(rounding=ROUND_CEILING)))

    @property
    def installment_amount(self):
        return (self.total_payable / self.installment_count).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    @property
    def total_paid(self):
        total = self.payments.aggregate(total=models.Sum('paid_amount'))['total']
        return total or Decimal('0.00')

    @property
    def remaining_balance(self):
        rem = self.total_payable - self.total_paid
        return rem if rem > Decimal('0.00') else Decimal('0.00')

    def generate_schedule(self, overwrite=False):
        """Generate monthly or weekly installment Payment records for this loan."""
        with transaction.atomic():
            locked_loan = Loan.objects.select_for_update().get(pk=self.pk)
            if locked_loan.payments.exists():
                if not overwrite:
                    return list(locked_loan.payments.all().order_by('installment_number', 'due_date'))
                locked_loan.payments.all().delete()

            count = locked_loan.installment_count
            total = locked_loan.total_payable
            base_amount = (total / count).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            created = []
            allocated = Decimal('0.00')

            for idx in range(1, count + 1):
                if idx < count:
                    inst_amount = base_amount
                    allocated += inst_amount
                else:
                    inst_amount = (total - allocated).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

                if locked_loan.repayment_frequency == 'weekly':
                    due_date = locked_loan.start_date + timedelta(days=7 * idx)
                else:
                    due_date = add_months(locked_loan.start_date, idx)

                payment = Payment.objects.create(
                    loan=locked_loan,
                    installment_number=idx,
                    amount=inst_amount,
                    paid_amount=Decimal('0.00'),
                    due_date=due_date,
                )
                created.append(payment)

            locked_loan.refresh_status()
            self.status = locked_loan.status
            return created

    def refresh_status(self, today=None):
        """Update loan status based on its installment statuses."""
        today = today or timezone.localdate()
        payments = list(self.payments.all())
        if not payments:
            new_status = 'active' if self.start_date <= today else 'pending'
        elif all(p.status == 'paid' for p in payments):
            new_status = 'closed'
        elif any(p.status == 'overdue' or p.overdue_days > 0 for p in payments):
            new_status = 'overdue'
        elif any(p.paid_amount > 0 for p in payments) or self.start_date <= today:
            new_status = 'active'
        else:
            new_status = 'pending'

        if self.status != new_status:
            self.status = new_status
            Loan.objects.filter(pk=self.pk).update(status=new_status)
        return new_status

    def __str__(self):
        return self.loan_number


class Payment(models.Model):
    STATUS = [
        ('paid', 'Paid'),
        ('partially_paid', 'Partially Paid'),
        ('pending', 'Pending'),
        ('overdue', 'Overdue'),
    ]

    loan = models.ForeignKey(Loan, on_delete=models.PROTECT, related_name='payments')
    installment_number = models.PositiveIntegerField(default=1)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    paid_amount = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    due_date = models.DateField()
    paid_date = models.DateField(blank=True, null=True)
    status = models.CharField(max_length=20, choices=STATUS, default='pending')
    overdue_days = models.PositiveIntegerField(default=0)
    reference = models.CharField(max_length=80, blank=True)
    notes = models.TextField(blank=True)
    idempotency_key = models.CharField(max_length=64, blank=True, null=True, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def remaining_amount(self):
        rem = (self.amount or Decimal('0.00')) - (self.paid_amount or Decimal('0.00'))
        return rem if rem > Decimal('0.00') else Decimal('0.00')

    def recompute_status(self, today=None):
        """Compute status and overdue_days from paid_amount, amount, and due_date."""
        today = today or timezone.localdate()
        scheduled = self.amount or Decimal('0.00')
        paid = self.paid_amount or Decimal('0.00')

        # Backwards compatibility for legacy records that only set paid_date
        if paid == Decimal('0.00') and self.paid_date and self.status == 'paid':
            paid = scheduled
            self.paid_amount = scheduled

        if scheduled > Decimal('0.00') and paid >= scheduled:
            self.status = 'paid'
            self.overdue_days = 0
            if not self.paid_date:
                self.paid_date = today
        elif paid > Decimal('0.00'):
            self.status = 'partially_paid'
            self.overdue_days = max(0, (today - self.due_date).days) if self.due_date and self.due_date < today else 0
        elif self.due_date and self.due_date < today:
            self.status = 'overdue'
            self.overdue_days = (today - self.due_date).days
        else:
            self.status = 'pending'
            self.overdue_days = 0

    def save(self, *args, **kwargs):
        self.recompute_status()
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.loan.loan_number} #{self.installment_number} - {self.amount}'


class PaymentTransaction(models.Model):
    payment = models.ForeignKey(Payment, on_delete=models.CASCADE, related_name='transactions')
    loan = models.ForeignKey(Loan, on_delete=models.CASCADE, related_name='transactions')
    transaction_id = models.CharField(max_length=36, unique=True, default=generate_transaction_id, editable=False)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    payment_date = models.DateField(default=timezone.localdate)
    reference = models.CharField(max_length=80, blank=True)
    notes = models.TextField(blank=True)
    idempotency_key = models.CharField(max_length=64, blank=True, null=True, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-payment_date', '-created_at']
        indexes = [
            models.Index(fields=['payment', 'reference']),
            models.Index(fields=['loan', 'payment_date']),
        ]

    def __str__(self):
        return f'{self.loan.loan_number} - {self.amount} on {self.payment_date}'


class SiteContent(models.Model):
    company_name = models.CharField(max_length=120, default='SA Finance')
    tagline = models.CharField(max_length=200, default='Your Growth | Our Priority')
    hero_title = models.CharField(max_length=220, default='Finance Solutions for Every Ambition.')
    hero_description = models.TextField(default='Reliable financial services for your needs.')
    phone = models.CharField(max_length=30, blank=True)
    email = models.EmailField(blank=True)
    address = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.company_name
