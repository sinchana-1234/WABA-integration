"""Worker 1: reads new Glixify alerts from the configured source and creates jobs."""
import logging
import sys

from app.config import get_settings
from app.integrations.alert_source import build_alert_source
from app.workers.runner import run_forever
from app.wiring import alert_processor


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = get_settings()
    missing = settings.missing_alert_settings()
    if missing:
        sys.exit(f"Alert fetcher not started; set: {', '.join(missing)}")
    source = build_alert_source(settings)
    processor = alert_processor()
    def step() -> int:
        processor.run_once(source)  # drains everything after the checkpoint
        return 0                    # then always wait for the next poll

    run_forever("alert fetcher", step, settings.alert_poll_seconds)


if __name__ == "__main__":
    main()
