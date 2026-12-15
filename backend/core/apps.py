import os
import sys
import threading
import time
from django.apps import AppConfig


def _start_daily_status_scheduler():
    """Run refresh_payment_statuses periodically in a background daemon thread."""
    def _worker():
        from django.db import close_old_connections
        from core.services import refresh_payment_statuses

        while True:
            try:
                close_old_connections()
                refresh_payment_statuses()
            except Exception:
                pass
            finally:
                close_old_connections()
            # Re-check every hour so date rollovers at midnight (Asia/Kolkata) are caught promptly
            time.sleep(3600)

    thread = threading.Thread(target=_worker, name='payment-status-scheduler', daemon=True)
    thread.start()


class CoreConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'core'

    def ready(self):
        # Only start background scheduler when running the server (avoid running during migrate/test/check)
        if 'runserver' in sys.argv:
            # In Django's autoreloader, RUN_MAIN is 'true' in the actual serving process
            if os.environ.get('RUN_MAIN') == 'true' or '--noreload' in sys.argv:
                _start_daily_status_scheduler()
