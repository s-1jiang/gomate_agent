"""Isolated PostgreSQL + real test RabbitMQ worker-process smoke; no external providers."""

import os
import subprocess
import sys
from pathlib import Path

from app.core.config import Settings
from eval.database import evaluation_database


def main():
    with evaluation_database(Settings(_env_file=None, database_url=""), "postgresql") as config:
        environment = os.environ.copy()
        environment["GOMATE_QUEUE_TEST_DATABASE_URL"] = config.database_url.get_secret_value()
        subprocess.run(
            [sys.executable, str(Path(__file__).with_name("smoke_queue.py"))],
            env=environment,
            check=True,
        )


if __name__ == "__main__":
    main()
