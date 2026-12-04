#!/usr/bin/env python3
"""Render the Compose files and check the promises a personal local run depends on.

`docker compose config` already rejects invalid YAML, unknown keys and unresolved
variables. This adds the invariants that are easy to lose in an edit and costly to
discover late: generated images and the spend ledger sit on a named volume, overlay
lettering and the spend cap default on, readiness gates startup, and the isolated E2E
overlay never claims a fixed container name or host port.

Usage: python3 scripts/check_compose.py   (needs the docker compose plugin, no daemon)
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
DEPLOY = REPO_ROOT / "deploy"
# Values the production overlay requires from its environment; any placeholder will do.
PROD_ENV = {
    "DATABASE_URL": "postgres://u:p@db:5432/icomic",
    "REDIS_URL": "redis://redis:6379/0",
    "PUBLIC_API_URL": "https://api.example.invalid",
}
QUOTA_OVERRIDE = {
    "ICOMIC_E2E_ISOLATED_STACK": "1",
    "ICOMIC_E2E_DAILY_IMAGES": "100",
    "ICOMIC_E2E_MONTHLY_IMAGES": "1000",
}
FAKE_ADAPTERS = ("LANGUAGE", "IMAGE", "VISION", "QUEUE", "CLOCK")


def render(files: list[str], env: dict[str, str] | None = None) -> dict:
    command = ["docker", "compose", "--env-file", "/dev/null"]
    for name in files:
        command += ["-f", str(DEPLOY / name)]
    command += ["config", "--format", "json"]
    full_env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(Path.home()), **(env or {})}
    done = subprocess.run(command, capture_output=True, text=True, env=full_env, check=False)
    if done.returncode:
        raise SystemExit(f"docker compose config failed for {files}:\n{done.stderr.strip()}")
    return json.loads(done.stdout)


def _named_volume_for(service: dict, config: dict, path: str) -> str | None:
    """The top-level named volume that holds `path` in this service, if any."""
    best = None
    for mount in service.get("volumes", []):
        target = mount["target"].rstrip("/")
        if mount["type"] == "volume" and (path == target or path.startswith(target + "/")):
            if best is None or len(target) > len(best[0]):
                best = (target, mount["source"])
    if best and best[1] in config.get("volumes", {}):
        return best[1]
    return None


def check_base(config: dict) -> list[str]:
    problems = []
    services = config.get("services", {})
    ai, backend = services.get("ai", {}), services.get("backend", {})
    env = ai.get("environment", {})
    if env.get("ADAPTER_STORAGE") != "local":
        problems.append("ai must default to ADAPTER_STORAGE=local so images survive restarts")
    for variable in ("LOCAL_STORAGE_DIR", "PROVIDER_COST_LEDGER_PATH"):
        path = env.get(variable, "")
        if not path or _named_volume_for(ai, config, path) is None:
            problems.append(f"ai {variable}={path!r} must sit on a named volume, or a restart loses it")
    if not env.get("PROVIDER_SPEND_CAP_USD"):
        problems.append("ai must default PROVIDER_SPEND_CAP_USD to a cap")
    for name, service in (("ai", ai), ("backend", backend)):
        if service.get("environment", {}).get("LETTERING_OVERLAY_ENABLED") != "true":
            problems.append(f"{name} must default LETTERING_OVERLAY_ENABLED to true")
        probe = " ".join(service.get("healthcheck", {}).get("test", []))
        if "/readyz" not in probe:
            problems.append(f"{name} health check must probe /readyz, not liveness: {probe!r}")
    depends = backend.get("depends_on", {})
    if depends.get("ai", {}).get("condition") != "service_healthy":
        problems.append("backend must wait for a healthy (ready) ai service")
    if depends.get("postgres", {}).get("condition") != "service_healthy":
        problems.append("backend must wait for a healthy postgres")
    return problems


def check_e2e_overlay(config: dict) -> list[str]:
    problems = []
    for name, service in config.get("services", {}).items():
        if service.get("container_name"):
            problems.append(f"{name}: the E2E overlay must not set a fixed container_name")
        for port in service.get("ports", []):
            if port.get("host_ip") not in ("127.0.0.1", "::1") or str(
                port.get("published", "")
            ).strip() not in ("", "0"):
                problems.append(f"{name}: the E2E overlay must publish only ephemeral loopback ports")
    return problems


def check_prod_overlay(config: dict) -> list[str]:
    env = config.get("services", {}).get("ai", {}).get("environment", {})
    if env.get("ADAPTER_STORAGE") != "local":
        return ["the production overlay must keep ADAPTER_STORAGE=local by default"]
    return []


def check_quota_defaults(migration: str) -> list[str]:
    expected = {"daily": "80", "monthly": "800"}
    for period, value in expected.items():
        updates = re.findall(
            rf"ALTER COLUMN max_{period}_images SET DEFAULT (\d+)\s*;", migration, re.I
        )
        if updates != [value]:
            return [f"migration 000006 must set the persistent {period} image default to {value}"]
    return []


def check_profile(config: dict, *, isolated: bool) -> list[str]:
    problems = []
    services = config["services"]
    backend = services["backend"]["environment"]
    ai = services["ai"]["environment"]
    browser = services["frontend"]["environment"]
    overrides = {name: backend[name] for name in QUOTA_OVERRIDE if name in backend}
    if overrides != (QUOTA_OVERRIDE if isolated else {}):
        problems.append("100/1000 quota overrides require the explicitly isolated E2E profile")
    if ai.get("META_API_KEY") or ai.get("ICOMIC_E2E_LIVE") != "0" or any(
        ai.get(f"ADAPTER_{adapter}") != "fake" for adapter in FAKE_ADAPTERS
    ):
        problems.append("default profile rendering must leave paid providers disabled")
    if urlsplit(backend.get("PYTHON_AI_URL", "")).hostname != "ai":
        problems.append("Go must dispatch to the Compose AI service")
    if any(
        urlsplit(value).hostname in {"backend", "frontend"}
        for value in ai.values()
        if isinstance(value, str)
    ):
        problems.append("AI configuration must not point back to Go or the frontend")
    if any(name.endswith(("KEY", "SECRET", "TOKEN", "PASSWORD")) for name in browser):
        problems.append("frontend environment must not contain server credentials")
    for name in ("backend", "ai"):
        service = services[name]
        if service.get("scale", 1) != 1 or service.get("deploy", {}).get("replicas", 1) != 1:
            problems.append(f"{name} must use one replica with process-local limits")
        if service.get("network_mode") or service.get("extra_hosts"):
            problems.append(f"{name} must use the direct Compose network")
    for name, path in (("postgres", "/var/lib/postgresql/data"), ("redis", "/data")):
        if not _named_volume_for(services[name], config, path):
            problems.append(f"{name} must retain data on a named volume")
    if backend.get("CORS_ALLOWED_ORIGIN"):
        ui = urlsplit(backend["CORS_ALLOWED_ORIGIN"])
        api = urlsplit(browser.get("PUBLIC_API_URL", ""))
        # These configured hosts are fixture domains under the reserved .invalid TLD;
        # hosted cookie behavior is verified separately at deployment.
        ui_domain = (ui.hostname or "").split(".")
        api_domain = (api.hostname or "").split(".")
        if (
            ui.scheme not in ("http", "https")
            or ui.scheme != api.scheme
            or not ui.hostname
            or ui.path
            or ui.query
            or ui.fragment
            or ui.username
            or (
                ui.hostname != api.hostname
                and (
                    len(ui_domain) < 3
                    or ui_domain[-1] != "invalid"
                    or ui_domain[-2:] != api_domain[-2:]
                )
            )
        ):
            problems.append("configured cookie authentication requires an exact same-site UI origin")
    return problems


def main() -> int:
    problems = check_quota_defaults(
        (DEPLOY / "migrations/000006_book_image_budget.up.sql").read_text()
    )
    base = render(["docker-compose.yml"])
    problems += check_base(base)
    problems += check_profile(base, isolated=False)
    e2e = render(["docker-compose.yml", "docker-compose.e2e.yml"])
    problems += check_e2e_overlay(e2e)
    problems += check_profile(e2e, isolated=True)
    prod = render(["docker-compose.yml", "docker-compose.prod.yml"], PROD_ENV)
    problems += check_prod_overlay(prod)
    problems += check_profile(prod, isolated=False)
    render(["docker-compose.realdb.yml"])
    off = render(["docker-compose.yml"], {"PROVIDER_SPEND_CAP_USD": ""})
    if off["services"]["ai"]["environment"].get("PROVIDER_SPEND_CAP_USD") != "":
        problems.append("setting PROVIDER_SPEND_CAP_USD empty must turn the cap off, not fall back to the default")
    if problems:
        print("Compose check failed:", *problems, sep="\n  - ", file=sys.stderr)
        return 1
    print("Compose files render and keep the personal-run invariants.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
