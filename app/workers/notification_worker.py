"""The notification worker: sends (or dry-runs) due notification jobs. Several copies can run safely."""
import logging
import sys

from app.config import MYSQL_SETTINGS, get_settings
from app.workers.runner import run_forever
from app.wiring import notification_sender


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = get_settings()
    missing = [] if settings.glixify_mysql_url else [MYSQL_SETTINGS]  # needed for re-checks
    if settings.whatsapp_sending_enabled:
        missing += settings.missing_sending_settings()
    if missing:
        sys.exit(f"Notification worker not started; set: {', '.join(missing)}")
    sender = notification_sender()
    log = logging.getLogger(__name__)
    if not settings.whatsapp_sending_enabled:
        log.warning("WHATSAPP_SENDING_ENABLED=false: dry run, nothing is sent to Meta")
    if settings.whatsapp_restrict_to_test_recipients:
        log.warning("Only the %d number(s) in WHATSAPP_TEST_RECIPIENTS can receive messages",
                    len(settings.test_recipient_digits))
    run_forever("notification worker", sender.run_once, settings.worker_idle_seconds)


if __name__ == "__main__":
    main()
