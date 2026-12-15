from django.core.management.base import BaseCommand
from core.services import refresh_payment_statuses


class Command(BaseCommand):
    help = 'Automatically updates payment statuses (PENDING, OVERDUE, PARTIALLY_PAID, PAID) and overdue days.'

    def handle(self, *args, **options):
        result = refresh_payment_statuses()
        self.stdout.write(
            self.style.SUCCESS(
                f"[{result['date']}] Updated {result['updated_payments']} payment(s) and {result['updated_loans']} loan(s)."
            )
        )
