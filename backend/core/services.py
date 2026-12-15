from decimal import Decimal
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from .models import Loan, Payment, PaymentTransaction


def refresh_payment_statuses(today=None):
    """Recalculate status and overdue_days for all non-paid installments and update loan statuses."""
    today = today or timezone.localdate()
    updated_payments = 0

    # Sync any legacy paid records where paid_date is set but paid_amount is 0
    for payment in Payment.objects.select_related('loan').exclude(status='paid'):
        old_status = payment.status
        old_overdue = payment.overdue_days
        payment.recompute_status(today=today)
        if payment.status != old_status or payment.overdue_days != old_overdue:
            Payment.objects.filter(pk=payment.pk).update(
                status=payment.status,
                overdue_days=payment.overdue_days,
                paid_amount=payment.paid_amount,
                paid_date=payment.paid_date,
            )
            updated_payments += 1

    # Also ensure any payment marked paid has overdue_days = 0
    Payment.objects.filter(status='paid').exclude(overdue_days=0).update(overdue_days=0)

    updated_loans = 0
    for loan in Loan.objects.prefetch_related('payments').all():
        old_status = loan.status
        new_status = loan.refresh_status(today=today)
        if new_status != old_status:
            updated_loans += 1

    return {'updated_payments': updated_payments, 'updated_loans': updated_loans, 'date': str(today)}


def _validate_idempotent_replay(existing_tx, payment_id, amount):
    """Ensure an idempotency key replay matches the original installment and amount."""
    if existing_tx.payment_id != int(payment_id):
        raise ValidationError('Idempotency key already used for a different installment.')
    if existing_tx.amount != amount:
        raise ValidationError('Idempotency key already used with a different payment amount.')


def record_installment_payment(
    payment_id,
    amount,
    payment_date=None,
    reference='',
    notes='',
    idempotency_key=None,
):
    """Record a full or partial payment against an installment with idempotent retry and lock protection."""
    amount = Decimal(str(amount))
    if amount <= Decimal('0.00'):
        raise ValidationError('Payment amount must be greater than zero.')

    payment_date = payment_date or timezone.localdate()
    reference = (reference or '').strip()
    notes = (notes or '').strip()
    idempotency_key = (idempotency_key or '').strip() or None

    with transaction.atomic():
        payment = Payment.objects.select_for_update().select_related('loan').get(pk=payment_id)

        if idempotency_key:
            existing_tx = (
                PaymentTransaction.objects.select_for_update()
                .select_related('payment', 'loan')
                .filter(idempotency_key=idempotency_key)
                .first()
            )
            if existing_tx:
                _validate_idempotent_replay(existing_tx, payment.id, amount)
                return existing_tx.payment, existing_tx

        if payment.status == 'paid' or payment.remaining_amount <= Decimal('0.00'):
            raise ValidationError('This installment is already fully paid.')

        if amount > payment.remaining_amount:
            raise ValidationError(
                f'Payment amount ({amount}) exceeds remaining installment balance ({payment.remaining_amount}).'
            )

        if reference and PaymentTransaction.objects.filter(payment=payment, reference=reference).exists():
            raise ValidationError(f'Duplicate payment reference "{reference}" for this installment.')

        try:
            with transaction.atomic():
                tx = PaymentTransaction.objects.create(
                    payment=payment,
                    loan=payment.loan,
                    amount=amount,
                    payment_date=payment_date,
                    reference=reference,
                    notes=notes,
                    idempotency_key=idempotency_key,
                )
        except IntegrityError:
            if idempotency_key:
                existing_tx = (
                    PaymentTransaction.objects.select_related('payment', 'loan')
                    .filter(idempotency_key=idempotency_key)
                    .first()
                )
                if existing_tx:
                    _validate_idempotent_replay(existing_tx, payment.id, amount)
                    return existing_tx.payment, existing_tx
            raise ValidationError('Duplicate payment transaction detected.')

        payment.paid_amount = (payment.paid_amount or Decimal('0.00')) + amount
        payment.paid_date = payment_date
        if reference and not payment.reference:
            payment.reference = reference
        if notes:
            payment.notes = f'{payment.notes}\n{notes}'.strip() if payment.notes else notes
        payment.recompute_status(today=timezone.localdate())
        payment.save()

        payment.loan.refresh_status(today=timezone.localdate())

    return payment, tx


def get_customer_loan_summary(customer, today=None):
    """Compute aggregated loan and payment status metrics for a customer."""
    today = today or timezone.localdate()
    loans = list(customer.loans.prefetch_related('payments').all())

    if not loans:
        return {
            'loan_amount': Decimal('0.00'),
            'finance_type': 'None',
            'total_payable_amount': Decimal('0.00'),
            'installment_amount': Decimal('0.00'),
            'total_amount_paid': Decimal('0.00'),
            'remaining_balance': Decimal('0.00'),
            'next_due_date': None,
            'payment_status': 'NO LOAN',
            'overdue_days': 0,
            'overdue_amount': Decimal('0.00'),
            'active_loan_count': 0,
        }

    loan_amount = sum((l.principal_amount for l in loans), Decimal('0.00'))
    total_payable = sum((l.total_payable for l in loans), Decimal('0.00'))
    freqs = {l.get_repayment_frequency_display() for l in loans}
    finance_type = ' / '.join(sorted(freqs))

    all_payments = []
    for l in loans:
        all_payments.extend(list(l.payments.all()))

    if all_payments:
        total_paid = sum((p.paid_amount for p in all_payments), Decimal('0.00'))
        overdue_payments = [p for p in all_payments if p.status == 'overdue' or (p.overdue_days > 0 and p.remaining_amount > 0)]
        partial_payments = [p for p in all_payments if p.status == 'partially_paid']
        pending_payments = [p for p in all_payments if p.status in ('pending', 'partially_paid', 'overdue')]
        overdue_days = max((p.overdue_days for p in all_payments), default=0)
        overdue_amount = sum((p.remaining_amount for p in overdue_payments), Decimal('0.00'))
        next_due_dates = [p.due_date for p in pending_payments if p.due_date]
        next_due_date = min(next_due_dates) if next_due_dates else None

        if all(p.status == 'paid' for p in all_payments):
            payment_status = 'PAID'
        elif any(p.status == 'overdue' for p in all_payments):
            payment_status = 'OVERDUE'
        elif partial_payments:
            payment_status = 'PARTIALLY PAID'
        else:
            payment_status = 'PENDING'
    else:
        total_paid = Decimal('0.00')
        overdue_days = 0
        overdue_amount = Decimal('0.00')
        next_due_date = None
        payment_status = 'PENDING'

    remaining_balance = max(Decimal('0.00'), total_payable - total_paid)
    active_loans = [l for l in loans if l.status != 'closed'] or loans
    installment_amount = sum((l.installment_amount for l in active_loans), Decimal('0.00'))

    return {
        'loan_amount': loan_amount,
        'finance_type': finance_type,
        'total_payable_amount': total_payable,
        'installment_amount': installment_amount,
        'total_amount_paid': total_paid,
        'remaining_balance': remaining_balance,
        'next_due_date': next_due_date,
        'payment_status': payment_status,
        'overdue_days': overdue_days,
        'overdue_amount': overdue_amount,
        'active_loan_count': len([l for l in loans if l.status != 'closed']),
    }
