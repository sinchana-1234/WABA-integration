"""The campaign worker: sends (or dry-runs) campaign messages. Separate from the alert worker,
so a large campaign never delays an alert. Run one copy: the send rate applies per process."""
import logging
import sys

from app.config import get_settings
from app.wiring import campaign_sender
from app.workers.runner import run_forever


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = get_settings()
    log = logging.getLogger(__name__)
    try:
        sender = campaign_sender()
    except ValueError as exc:
        sys.exit(f"Campaign worker not started: {exc}")
    if not settings.whatsapp_sending_enabled:
        log.warning("WHATSAPP_SENDING_ENABLED=false: dry run, nothing is sent to Meta")
    if not settings.marketing_consent_type:
        log.warning("MARKETING_CONSENT_TYPE is not set: every recipient will be skipped")
    if settings.whatsapp_restrict_to_test_recipients:
        log.warning("Only the %d number(s) in WHATSAPP_TEST_RECIPIENTS can receive messages",
                    len(settings.test_recipient_digits))
    run_forever("campaign worker", sender.run_once, settings.worker_idle_seconds)


if __name__ == "__main__":
    main()