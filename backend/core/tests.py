from datetime import timedelta
from decimal import Decimal
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import Customer, Loan, Payment, PaymentTransaction
from core.services import record_installment_payment, refresh_payment_statuses


class LoanPaymentAutomationTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username='admin_test',
            password='StrongPassword123!',
            is_staff=True,
            is_superuser=True,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.admin)

        self.customer = Customer.objects.create(
            customer_id='CUST-001',
            full_name='Ravi Kumar',
            phone='9876543210',
            email='ravi@example.com',
        )
        self.today = timezone.localdate()

    def test_01_full_installment_payment_marks_paid(self):
        loan = Loan.objects.create(
            customer=self.customer,
            loan_number='LN-M-001',
            principal_amount=Decimal('12000.00'),
            annual_interest_rate=Decimal('0.00'),
            term_months=12,
            repayment_frequency='monthly',
            start_date=self.today,
        )
        payments = loan.generate_schedule()
        first = payments[0]

        res = self.client.post(
            f'/api/payments/{first.id}/record-payment/',
            {'amount': '1000.00', 'reference': 'TXN-FULL-1'},
            format='json',
        )
        self.assertEqual(res.status_code, 200)
        first.refresh_from_db()
        self.assertEqual(first.status, 'paid')
        self.assertEqual(first.paid_amount, Decimal('1000.00'))
        self.assertEqual(first.remaining_amount, Decimal('0.00'))
        self.assertEqual(first.overdue_days, 0)
        self.assertEqual(PaymentTransaction.objects.filter(payment=first).count(), 1)

    def test_02_unpaid_before_due_date_is_pending(self):
        loan = Loan.objects.create(
            customer=self.customer,
            loan_number='LN-M-002',
            principal_amount=Decimal('6000.00'),
            annual_interest_rate=Decimal('0.00'),
            term_months=6,
            repayment_frequency='monthly',
            start_date=self.today,
        )
        payments = loan.generate_schedule()
        for p in payments:
            self.assertEqual(p.status, 'pending')
            self.assertEqual(p.overdue_days, 0)

    def test_03_due_date_passes_without_payment_becomes_overdue(self):
        past_start = self.today - timedelta(days=45)
        loan = Loan.objects.create(
            customer=self.customer,
            loan_number='LN-M-003',
            principal_amount=Decimal('10000.00'),
            annual_interest_rate=Decimal('0.00'),
            term_months=5,
            repayment_frequency='monthly',
            start_date=past_start,
        )
        payments = loan.generate_schedule()
        refresh_payment_statuses(today=self.today)
        first = Payment.objects.get(pk=payments[0].pk)
        loan.refresh_from_db()

        self.assertEqual(first.status, 'overdue')
        self.assertGreater(first.overdue_days, 0)
        self.assertEqual(loan.status, 'overdue')

    def test_04_pay_after_becoming_overdue_marks_paid(self):
        past_start = self.today - timedelta(days=45)
        loan = Loan.objects.create(
            customer=self.customer,
            loan_number='LN-M-004',
            principal_amount=Decimal('5000.00'),
            annual_interest_rate=Decimal('0.00'),
            term_months=5,
            repayment_frequency='monthly',
            start_date=past_start,
        )
        payments = loan.generate_schedule()
        first = payments[0]
        self.assertEqual(first.status, 'overdue')
        self.assertGreater(first.overdue_days, 0)

        record_installment_payment(first.id, Decimal('1000.00'), reference='TXN-LATE-1')
        first.refresh_from_db()
        self.assertEqual(first.status, 'paid')
        self.assertEqual(first.overdue_days, 0)

    def test_05_and_06_partial_payment_then_remaining_balance_marks_paid(self):
        loan = Loan.objects.create(
            customer=self.customer,
            loan_number='LN-M-005',
            principal_amount=Decimal('3000.00'),
            annual_interest_rate=Decimal('0.00'),
            term_months=3,
            repayment_frequency='monthly',
            start_date=self.today,
        )
        payments = loan.generate_schedule()
        first = payments[0]

        # Partial payment
        res1 = self.client.post(
            f'/api/payments/{first.id}/record-payment/',
            {'amount': '400.00', 'reference': 'TXN-PART-1'},
            format='json',
        )
        self.assertEqual(res1.status_code, 200)
        first.refresh_from_db()
        self.assertEqual(first.status, 'partially_paid')
        self.assertEqual(first.paid_amount, Decimal('400.00'))
        self.assertEqual(first.remaining_amount, Decimal('600.00'))

        # Duplicate reference rejected
        dup = self.client.post(
            f'/api/payments/{first.id}/record-payment/',
            {'amount': '100.00', 'reference': 'TXN-PART-1'},
            format='json',
        )
        self.assertEqual(dup.status_code, 400)

        # Overpayment rejected
        overpay = self.client.post(
            f'/api/payments/{first.id}/record-payment/',
            {'amount': '700.00', 'reference': 'TXN-OVER-1'},
            format='json',
        )
        self.assertEqual(overpay.status_code, 400)

        # Remaining balance paid
        res2 = self.client.post(
            f'/api/payments/{first.id}/record-payment/',
            {'amount': '600.00', 'reference': 'TXN-PART-2'},
            format='json',
        )
        self.assertEqual(res2.status_code, 200)
        first.refresh_from_db()
        self.assertEqual(first.status, 'paid')
        self.assertEqual(first.paid_amount, Decimal('1000.00'))
        self.assertEqual(first.remaining_amount, Decimal('0.00'))
        self.assertEqual(PaymentTransaction.objects.filter(payment=first).count(), 2)

    def test_07_weekly_installment_tracking(self):
        res = self.client.post(
            '/api/loans/',
            {
                'customer': self.customer.id,
                'loan_number': 'LN-W-001',
                'loan_type': 'Business Finance',
                'principal_amount': '10000.00',
                'annual_interest_rate': '12.00',
                'term_months': 3,
                'repayment_frequency': 'weekly',
                'start_date': (self.today - timedelta(days=10)).isoformat(),
            },
            format='json',
        )
        self.assertEqual(res.status_code, 201)
        loan = Loan.objects.get(loan_number='LN-W-001')
        payments = list(loan.payments.order_by('installment_number'))
        self.assertEqual(len(payments), loan.installment_count)
        # First installment was 7 days after start_date (3 days ago -> overdue)
        self.assertEqual(payments[0].due_date, loan.start_date + timedelta(days=7))
        self.assertEqual(payments[1].due_date, loan.start_date + timedelta(days=14))
        self.assertEqual(payments[0].status, 'overdue')
        self.assertEqual(payments[0].overdue_days, 3)
        self.assertEqual(payments[1].status, 'pending')
        self.assertEqual(sum(p.amount for p in payments), loan.total_payable)

    def test_08_monthly_installment_tracking(self):
        res = self.client.post(
            '/api/loans/',
            {
                'customer': self.customer.id,
                'loan_number': 'LN-M-008',
                'loan_type': 'Personal Loan',
                'principal_amount': '12000.00',
                'annual_interest_rate': '10.00',
                'term_months': 6,
                'repayment_frequency': 'monthly',
                'start_date': self.today.isoformat(),
            },
            format='json',
        )
        self.assertEqual(res.status_code, 201)
        loan = Loan.objects.get(loan_number='LN-M-008')
        payments = list(loan.payments.order_by('installment_number'))
        self.assertEqual(len(payments), 6)
        self.assertEqual(sum(p.amount for p in payments), loan.total_payable)
        self.assertTrue(all(p.status == 'pending' for p in payments))

    def test_09_dashboard_totals_and_management_command(self):
        # Create one loan with 1st installment overdue and 2nd pending
        past_start = self.today - timedelta(days=10)
        loan = Loan.objects.create(
            customer=self.customer,
            loan_number='LN-DASH-1',
            principal_amount=Decimal('2000.00'),
            annual_interest_rate=Decimal('0.00'),
            term_months=1,
            repayment_frequency='weekly',
            start_date=past_start,
        )
        payments = loan.generate_schedule()
        # 5 weekly installments of 400.00 each; #1 is overdue, #2-#5 are pending
        dash1 = self.client.get('/api/dashboard/').json()
        self.assertEqual(dash1['total_customers'], 1)
        self.assertEqual(Decimal(dash1['total_loan_amount']), Decimal('2000.00'))
        self.assertEqual(Decimal(dash1['total_amount_collected']), Decimal('0.00'))
        self.assertEqual(Decimal(dash1['total_overdue_amount']), Decimal('400.00'))
        self.assertEqual(Decimal(dash1['total_pending_amount']), Decimal('1600.00'))
        self.assertEqual(dash1['total_overdue_installments'], 1)
        self.assertEqual(dash1['total_pending_installments'], 4)
        self.assertEqual(dash1['total_paid_installments'], 0)

        # Pay overdue installment and partial on second
        record_installment_payment(payments[0].id, Decimal('400.00'), reference='DASH-1')
        record_installment_payment(payments[1].id, Decimal('150.00'), reference='DASH-2')

        call_command('update_payment_statuses')

        dash2 = self.client.get('/api/dashboard/').json()
        self.assertEqual(Decimal(dash2['total_amount_collected']), Decimal('550.00'))
        self.assertEqual(Decimal(dash2['total_overdue_amount']), Decimal('0.00'))
        self.assertEqual(Decimal(dash2['total_pending_amount']), Decimal('1450.00'))
        self.assertEqual(dash2['total_paid_installments'], 1)
        self.assertEqual(dash2['total_partially_paid_installments'], 1)
        self.assertEqual(dash2['total_pending_installments'], 3)
        self.assertEqual(dash2['total_overdue_installments'], 0)


class DuplicatePreventionTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username='admin_dup_test',
            password='StrongPassword123!',
            is_staff=True,
            is_superuser=True,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.admin)
        self.customer = Customer.objects.create(
            customer_id='CUST-DUP-1',
            full_name='Asha Devi',
            phone='9876500001',
        )
        self.today = timezone.localdate()

    def test_01_loan_creation_idempotency_returns_single_loan(self):
        payload = {
            'customer': self.customer.id,
            'loan_number': 'LN-IDEM-001',
            'loan_type': 'Personal Loan',
            'principal_amount': '12000.00',
            'annual_interest_rate': '0.00',
            'term_months': 6,
            'repayment_frequency': 'monthly',
            'start_date': self.today.isoformat(),
            'idempotency_key': 'loan-idem-key-1',
        }
        res1 = self.client.post('/api/loans/', payload, format='json')
        self.assertEqual(res1.status_code, 201)

        # Retry / duplicate POST with same idempotency_key
        res2 = self.client.post('/api/loans/', payload, format='json')
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res1.json()['id'], res2.json()['id'])
        self.assertEqual(Loan.objects.filter(customer=self.customer).count(), 1)
        self.assertEqual(Payment.objects.filter(loan_id=res1.json()['id']).count(), 6)

    def test_02_legitimate_multiple_loans_allowed_for_same_customer(self):
        res1 = self.client.post(
            '/api/loans/',
            {
                'customer': self.customer.id,
                'loan_number': 'LN-MULTI-1',
                'principal_amount': '5000.00',
                'term_months': 5,
                'repayment_frequency': 'monthly',
                'start_date': self.today.isoformat(),
                'idempotency_key': 'loan-multi-key-1',
            },
            format='json',
        )
        res2 = self.client.post(
            '/api/loans/',
            {
                'customer': self.customer.id,
                'loan_number': 'LN-MULTI-2',
                'principal_amount': '8000.00',
                'term_months': 4,
                'repayment_frequency': 'monthly',
                'start_date': self.today.isoformat(),
                'idempotency_key': 'loan-multi-key-2',
            },
            format='json',
        )
        self.assertEqual(res1.status_code, 201)
        self.assertEqual(res2.status_code, 201)
        self.assertEqual(Loan.objects.filter(customer=self.customer).count(), 2)

    def test_03_payment_idempotency_and_dashboard_consistency(self):
        loan = Loan.objects.create(
            customer=self.customer,
            loan_number='LN-PAY-IDEM-1',
            principal_amount=Decimal('2000.00'),
            annual_interest_rate=Decimal('0.00'),
            term_months=1,
            repayment_frequency='monthly',
            start_date=self.today,
        )
        installment = loan.generate_schedule()[0]

        payload = {
            'amount': '2000.00',
            'payment_date': self.today.isoformat(),
            'reference': 'UPI-999',
            'idempotency_key': 'pay-idem-key-2000',
        }
        res1 = self.client.post(f'/api/payments/{installment.id}/record-payment/', payload, format='json')
        self.assertEqual(res1.status_code, 200)

        # Retry same payment request after simulated network timeout
        res2 = self.client.post(f'/api/payments/{installment.id}/record-payment/', payload, format='json')
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res1.json()['transaction']['id'], res2.json()['transaction']['id'])
        self.assertEqual(
            res1.json()['transaction']['transaction_id'],
            res2.json()['transaction']['transaction_id'],
        )

        installment.refresh_from_db()
        self.assertEqual(PaymentTransaction.objects.filter(payment=installment).count(), 1)
        self.assertEqual(installment.paid_amount, Decimal('2000.00'))
        self.assertEqual(installment.remaining_amount, Decimal('0.00'))
        self.assertEqual(installment.status, 'paid')

        dash = self.client.get('/api/dashboard/').json()
        self.assertEqual(Decimal(dash['total_amount_collected']), Decimal('2000.00'))

    def test_04_two_legitimate_partial_payments_and_retry_protection(self):
        loan = Loan.objects.create(
            customer=self.customer,
            loan_number='LN-PARTIAL-1',
            principal_amount=Decimal('2000.00'),
            annual_interest_rate=Decimal('0.00'),
            term_months=1,
            repayment_frequency='monthly',
            start_date=self.today,
        )
        installment = loan.generate_schedule()[0]

        # First partial payment (and retry)
        p1_payload = {'amount': '800.00', 'idempotency_key': 'part-key-1'}
        r1 = self.client.post(f'/api/payments/{installment.id}/record-payment/', p1_payload, format='json')
        r1_retry = self.client.post(f'/api/payments/{installment.id}/record-payment/', p1_payload, format='json')
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1_retry.status_code, 200)
        self.assertEqual(r1.json()['transaction']['id'], r1_retry.json()['transaction']['id'])

        installment.refresh_from_db()
        self.assertEqual(installment.paid_amount, Decimal('800.00'))
        self.assertEqual(installment.remaining_amount, Decimal('1200.00'))
        self.assertEqual(installment.status, 'partially_paid')

        # Second legitimate partial payment (same or different amount with new key)
        p2_payload = {'amount': '1200.00', 'idempotency_key': 'part-key-2'}
        r2 = self.client.post(f'/api/payments/{installment.id}/record-payment/', p2_payload, format='json')
        self.assertEqual(r2.status_code, 200)

        installment.refresh_from_db()
        self.assertEqual(PaymentTransaction.objects.filter(payment=installment).count(), 2)
        self.assertEqual(installment.paid_amount, Decimal('2000.00'))
        self.assertEqual(installment.remaining_amount, Decimal('0.00'))
        self.assertEqual(installment.status, 'paid')

    def test_05_same_amount_two_installments_with_different_keys(self):
        loan = Loan.objects.create(
            customer=self.customer,
            loan_number='LN-SAMEAMT-1',
            principal_amount=Decimal('4000.00'),
            annual_interest_rate=Decimal('0.00'),
            term_months=2,
            repayment_frequency='monthly',
            start_date=self.today,
        )
        inst1, inst2 = loan.generate_schedule()
        r1 = self.client.post(
            f'/api/payments/{inst1.id}/record-payment/',
            {'amount': '2000.00', 'idempotency_key': 'sameamt-1'},
            format='json',
        )
        r2 = self.client.post(
            f'/api/payments/{inst2.id}/record-payment/',
            {'amount': '2000.00', 'idempotency_key': 'sameamt-2'},
            format='json',
        )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(PaymentTransaction.objects.filter(loan=loan).count(), 2)

    def test_06_editing_unpaid_loan_terms_regenerates_schedule(self):
        res = self.client.post(
            '/api/loans/',
            {
                'customer': self.customer.id,
                'loan_number': 'LN-EDIT-1',
                'principal_amount': '10000.00',
                'annual_interest_rate': '50.00',
                'term_months': 4,
                'repayment_frequency': 'weekly',
                'start_date': self.today.isoformat(),
                'idempotency_key': 'loan-edit-key-1',
            },
            format='json',
        )
        self.assertEqual(res.status_code, 201)
        loan_id = res.json()['id']
        self.assertEqual(Payment.objects.filter(loan_id=loan_id).count(), 18)

        # Edit loan to 2 months -> should regenerate schedule to 9 weeks
        patch_res = self.client.patch(
            f'/api/loans/{loan_id}/',
            {'term_months': 2},
            format='json',
        )
        self.assertEqual(patch_res.status_code, 200)
        self.assertEqual(Payment.objects.filter(loan_id=loan_id).count(), 9)

    def test_07_decimal_term_months_supported(self):
        res1 = self.client.post(
            '/api/loans/',
            {
                'customer': self.customer.id,
                'loan_number': 'LN-DEC-45',
                'principal_amount': '10000.00',
                'annual_interest_rate': '12.00',
                'term_months': '4.5',
                'repayment_frequency': 'weekly',
                'start_date': self.today.isoformat(),
                'idempotency_key': 'loan-dec-45',
            },
            format='json',
        )
        self.assertEqual(res1.status_code, 201)
        loan1 = Loan.objects.get(pk=res1.json()['id'])
        # 4.5 * 52 / 12 = 19.5 -> 20 weekly installments; interest = 10000 * 12 * 4.5 / 1200 = 450.00
        self.assertEqual(loan1.total_interest, Decimal('450.00'))
        self.assertEqual(loan1.installment_count, 20)
        self.assertEqual(loan1.payments.count(), 20)

        res2 = self.client.post(
            '/api/loans/',
            {
                'customer': self.customer.id,
                'loan_number': 'LN-DEC-55',
                'principal_amount': '10000.00',
                'annual_interest_rate': '12.00',
                'term_months': '5.5',
                'repayment_frequency': 'weekly',
                'start_date': self.today.isoformat(),
                'idempotency_key': 'loan-dec-55',
            },
            format='json',
        )
        self.assertEqual(res2.status_code, 201)
        loan2 = Loan.objects.get(pk=res2.json()['id'])
        # 5.5 * 52 / 12 = 23.833... -> 24 weekly installments; interest = 10000 * 12 * 5.5 / 1200 = 550.00
        self.assertEqual(loan2.total_interest, Decimal('550.00'))
        self.assertEqual(loan2.installment_count, 24)
        self.assertEqual(loan2.payments.count(), 24)



