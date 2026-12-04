"""Build the deployment image and prove it includes sibling Go package files.

Run with Python 3 and Docker, without credentials or running services.
Only base image pulls and dependency installation need network access.
"""

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

BACKEND = Path(__file__).resolve().parents[1] / "backend"


def verify_package_run():
    readiness_requested = threading.Event()

    class FakeReadiness(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/readyz":
                self.send_error(404)
                return
            readiness_requested.set()
            self.send_response(200)
            self.end_headers()

        def log_message(self, format, *args):
            pass

    with (
        tempfile.TemporaryDirectory(prefix="icomic-entrypoint-") as directory,
        ThreadingHTTPServer(("127.0.0.1", 0), FakeReadiness) as ai,
    ):
        thread = threading.Thread(target=ai.serve_forever, daemon=True)
        thread.start()
        try:
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            environment = {
                "PATH": os.environ["PATH"],
                "HOME": str(Path.home()),
                "GOPROXY": "off",
                "GOSUMDB": "off",
                "PORT": str(port),
                "MEDIA_DIR": directory,
                "PYTHON_AI_URL": f"http://127.0.0.1:{ai.server_port}",
            }
            log_path = Path(directory) / "server.log"
            with log_path.open("w+") as logfile:
                process = subprocess.Popen(
                    ["go", "run", "./cmd/server"],
                    cwd=BACKEND,
                    env=environment,
                    stdout=logfile,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                try:
                    deadline = time.monotonic() + 45
                    opener = build_opener(ProxyHandler({}))
                    while time.monotonic() < deadline and process.poll() is None:
                        try:
                            with opener.open(
                                f"http://127.0.0.1:{port}/readyz", timeout=1
                            ) as response:
                                ready = json.load(response)
                        except OSError:
                            time.sleep(0.1)
                            continue
                        if readiness_requested.is_set() and ready == {
                            "status": "ready",
                            "checks": {"database": "ok", "ai": "ok"},
                        }:
                            print(
                                "Go server package launched and reached the local AI readiness fake."
                            )
                            return
                        raise RuntimeError(f"Unexpected readiness response: {ready}")
                    logfile.seek(0)
                    raise RuntimeError(
                        f"Go server package did not start:\n{logfile.read()}"
                    )
                finally:
                    # go run starts a child binary, so stop the complete process group.
                    for sig in (signal.SIGTERM, signal.SIGKILL):
                        try:
                            os.killpg(process.pid, sig)
                        except ProcessLookupError:
                            break
                        try:
                            process.wait(timeout=5)
                            break
                        except subprocess.TimeoutExpired:
                            continue
        finally:
            ai.shutdown()
            thread.join()


def verify_image_package():
    identity = uuid.uuid4().hex
    image = f"icomic-backend-build-check:{identity}"
    container = f"icomic-backend-build-check-{identity}"
    marker = "ICOMIC_SERVER_PACKAGE_PROBE"
    with tempfile.TemporaryDirectory(prefix="icomic-backend-build-") as directory:
        context = Path(directory) / "backend"
        shutil.copytree(BACKEND, context, ignore=shutil.ignore_patterns(".env*"))
        # An init in a new sibling file detects even a file-list build that
        # happens to name all of today's production files successfully.
        (context / "cmd/server/container_build_probe.go").write_text(
            'package main\nimport ("fmt"; "os")\n'
            f'func init() {{ if os.Getenv("{marker}") == "1" {{ '
            f'fmt.Println("{marker}"); os.Exit(0) }} }}\n',
            encoding="utf-8",
        )
        try:
            subprocess.run(
                [
                    "docker",
                    "build",
                    "--file",
                    str(context / "Dockerfile"),
                    "--tag",
                    image,
                    str(context),
                ],
                check=True,
            )
            result = subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--name",
                    container,
                    "--network",
                    "none",
                    "--env",
                    f"{marker}=1",
                    image,
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=15,
            )
            if result.stdout.strip() != marker:
                raise RuntimeError("backend image omitted a server package file")
            print("Backend deployment image includes sibling server package files.")
        finally:
            subprocess.run(
                ["docker", "container", "rm", "--force", container],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            subprocess.run(
                ["docker", "image", "rm", image],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--launch-only", action="store_true")
    if parser.parse_args().launch_only:
        verify_package_run()
    else:
        verify_image_package()
