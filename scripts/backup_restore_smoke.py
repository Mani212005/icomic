#!/usr/bin/env python3
"""Exercise backup, retention and restore in a fresh, networkless Compose project."""

import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

COMPOSE = """
services:
  storage:
    image: postgres:16-alpine
    network_mode: none
    environment:
      POSTGRES_HOST_AUTH_METHOD: trust
      POSTGRES_DB: smoke
      SMOKE_SETTING: ${SMOKE_SETTING}
    volumes:
      - database:/var/lib/postgresql/data
      - art:/art
    healthcheck:
      test:
        - CMD-SHELL
        - test "$$(cat /proc/1/comm)" = postgres && pg_isready -U postgres -d smoke
      interval: 1s
      timeout: 2s
      retries: 30
volumes:
  database:
  art:
"""


def main() -> None:
    with TemporaryDirectory(prefix="icomic-backup-") as directory:
        config = Path(directory) / "compose.yml"
        config.write_text(COMPOSE, encoding="utf-8")
        project = "icomic-backup-" + uuid4().hex
        command = [
            "docker",
            "compose",
            "--env-file",
            "/dev/null",
            "-p",
            project,
            "-f",
            str(config),
        ]
        environment = {**os.environ, "SMOKE_SETTING": "original"}

        def compose(*args, data=None, capture=False):
            result = subprocess.run(
                [*command, *args],
                check=True,
                input=data,
                env=environment,
                stdout=subprocess.PIPE if capture else None,
                timeout=60,
            )
            return result.stdout

        def inside(*args, data=None, capture=False):
            return compose("exec", "-T", "storage", *args, data=data, capture=capture)

        def query(database, sql):
            return inside(
                "psql",
                "-XAt",
                "-v",
                "ON_ERROR_STOP=1",
                "-U",
                "postgres",
                "-d",
                database,
                "-c",
                sql,
                capture=True,
            )

        def start():
            compose(
                "up",
                "-d",
                "--wait",
                "--wait-timeout",
                "40",
                "--pull",
                "never",
                "--no-build",
            )

        marker = uuid4().hex.encode()
        try:
            start()
            query("smoke", "CREATE TABLE marker (value text NOT NULL)")
            query("smoke", f"INSERT INTO marker VALUES ('{marker.decode()}')")
            inside("sh", "-c", "cat >/art/sentinel", data=marker)
            dump = inside("pg_dump", "-U", "postgres", "-Fc", "smoke", capture=True)
            archive = inside("tar", "-C", "/art", "-cf", "-", "sentinel", capture=True)

            environment["SMOKE_SETTING"] = "changed"
            compose("restart", "storage")
            assert inside("printenv", "SMOKE_SETTING", capture=True) == b"original\n"
            compose("down")
            start()
            assert inside("printenv", "SMOKE_SETTING", capture=True) == b"changed\n"
            assert query("smoke", "SELECT value FROM marker").strip() == marker
            assert inside("cat", "/art/sentinel", capture=True) == marker

            inside("createdb", "-U", "postgres", "restored")
            inside(
                "pg_restore",
                "-U",
                "postgres",
                "--exit-on-error",
                "-d",
                "restored",
                data=dump,
            )
            inside("mkdir", "/restored")
            inside("tar", "-C", "/restored", "-xf", "-", data=archive)
            assert query("restored", "SELECT value FROM marker").strip() == marker
            assert inside("cat", "/restored/sentinel", capture=True) == marker
        finally:
            compose("down", "--volumes")


if __name__ == "__main__":
    main()
