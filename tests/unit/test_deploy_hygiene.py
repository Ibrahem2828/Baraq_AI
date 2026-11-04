"""Image/ops hygiene: dev-only code stays out of production, the reverse proxy
exposes only the liveness probe, and the compose file splits worker concerns."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]

BLOCKER = """
import importlib.abc, sys

BLOCKED = ("app.lab", "app.application", "app.evals", "app.api.v1.lab")

class Blocker(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path, target=None):
        if name in BLOCKED or name.startswith(tuple(b + "." for b in BLOCKED)):
            raise ImportError("blocked dev-only module: " + name)
        return None

sys.meta_path.insert(0, Blocker())
"""


def _python(code: str, **env: str) -> subprocess.CompletedProcess[str]:
    full_env = {**os.environ, "PYTHONIOENCODING": "utf-8", "BARAQ_RUNTIME_MODE": "service"}
    full_env.pop("ENABLE_AI_LAB", None)
    full_env.update(env)
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        env=full_env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


# ----------------------------------------------------------------- lab


def test_production_style_startup_never_imports_the_lab() -> None:
    result = _python(
        "import sys\n"
        "import app.main, app.workers.celery_app, app.workers.tasks\n"
        "leaked = [m for m in sys.modules if m.startswith(('app.lab', 'app.application', "
        "'app.evals', 'app.api.v1.lab'))]\n"
        "print('LEAKED', leaked)\n"
        "assert not leaked, leaked\n"
    )
    assert result.returncode == 0, result.stderr
    assert "LEAKED []" in result.stdout


def test_the_app_and_worker_import_with_every_dev_only_module_removed() -> None:
    """What the production image looks like once .dockerignore drops them."""
    result = _python(BLOCKER + "\nimport app.main, app.workers.celery_app, app.workers.tasks\n")
    assert result.returncode == 0, result.stderr


def test_the_lab_router_is_mounted_only_when_enabled_outside_production() -> None:
    # Without the `with` block no lifespan runs, so the Lab never touches disk:
    # a mounted handler fails (500) for want of app state, an unmounted path is 404.
    probe = (
        "from fastapi.testclient import TestClient\n"
        "import app.main as m\n"
        "client = TestClient(m.app, base_url='http://localhost', raise_server_exceptions=False)\n"
        "print('STATUS', client.get('/lab/health').status_code)\n"
    )
    off = _python(probe)
    assert off.returncode == 0, off.stderr
    assert "STATUS 404" in off.stdout
    on = _python(probe, ENABLE_AI_LAB="true", APP_ENV="development")
    assert on.returncode == 0, on.stderr
    assert "STATUS " in on.stdout and "STATUS 404" not in on.stdout


# -------------------------------------------------------- docker context


def _ignore_patterns() -> list[str]:
    lines = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.startswith("#")]


def test_dockerignore_keeps_every_runtime_input_in_the_build_context() -> None:
    ignored = set(_ignore_patterns())
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    copied = [
        part
        for line in dockerfile.splitlines()
        if line.startswith("COPY ")
        for part in line.split()[1:-1]
    ]
    assert {"app", "config", "alembic", "alembic.ini", "pyproject.toml"} <= set(copied)
    for source in copied:
        assert source not in ignored, f"{source} is COPY'd but .dockerignore excludes it"
        assert (ROOT / source).exists(), source
    # Files the app loads at runtime from inside those directories.
    for runtime_file in ("config/model_routing.yaml", "config/pricing.yaml"):
        assert (ROOT / runtime_file).exists()
    assert list((ROOT / "app" / "prompts" / "templates").glob("*.yaml"))
    assert "app/training" not in ignored  # imported by feedback_service in production


def test_dockerignore_excludes_secrets_vcs_tests_and_dev_only_code() -> None:
    ignored = set(_ignore_patterns())
    for required in (
        ".env",
        ".env.*",
        ".git",
        "tests",
        "evals",
        "docs",
        ".venv",
        "__pycache__",
        "app/lab",
        "app/application",
        "app/evals",
        "app/api/v1/lab.py",
    ):
        assert required in ignored, required


# ----------------------------------------------------------------- nginx


def _nginx_blocks() -> dict[str, str]:
    text = (ROOT / "deploy" / "nginx_baraq_ai.conf").read_text(encoding="utf-8")
    blocks: dict[str, str] = {}
    for match in re.finditer(r"location\s+((?:=\s+)?\S+)\s*\{(.*?)\n    \}", text, re.S):
        blocks[match.group(1).replace("= ", "=")] = match.group(2)
    return blocks


def test_nginx_exposes_only_the_ai_liveness_probe() -> None:
    blocks = _nginx_blocks()
    assert set(blocks) == {"=/api/ai/v1/health/live", "/api/ai/", "/api/"}
    assert "proxy_pass http://baraq_ai_service;" in blocks["=/api/ai/v1/health/live"]
    closed = blocks["/api/ai/"]
    assert "return 404;" in closed and "proxy_pass" not in closed
    assert "baraq_django_backend" in blocks["/api/"]


def test_nginx_never_proxies_anything_else_to_the_ai_service() -> None:
    text = (ROOT / "deploy" / "nginx_baraq_ai.conf").read_text(encoding="utf-8")
    assert text.count("proxy_pass http://baraq_ai_service") == 1
    header = text.split("upstream", 1)[0].lower()
    assert "ai api must stay private" in header
    assert "/api/ai/v1/health/live" in header


# --------------------------------------------------------------- compose


def _compose() -> dict[str, dict[str, object]]:
    loaded = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services: dict[str, dict[str, object]] = loaded["services"]
    return services


def _queues(service: dict[str, object]) -> set[str]:
    match = re.search(r"--queues=(\S+)", str(service["command"]))
    assert match
    return set(match.group(1).split(","))


def test_compose_splits_the_audio_worker_from_everything_else() -> None:
    services = _compose()
    general, audio = services["ai-worker"], services["ai-worker-audio"]

    assert _queues(general) == {"ai_interactive", "ai_ingestion", "ai_background"}
    assert _queues(audio) == {"ai_audio"}
    assert "--concurrency=1" in str(audio["command"])
    assert re.search(r"--max-tasks-per-child=\d+", str(audio["command"]))
    assert re.search(r"--max-tasks-per-child=\d+", str(general["command"]))
    for worker in (general, audio):
        assert re.fullmatch(r"\d+m", str(worker["mem_limit"]))
        assert "--hostname=" in str(worker["command"])
    assert int(str(audio["mem_limit"])[:-1]) > int(str(general["mem_limit"])[:-1]) // 2
    hostnames = {
        match.group(1)
        for worker in (general, audio)
        if (match := re.search(r"--hostname=(\S+)", str(worker["command"])))
    }
    assert len(hostnames) == 2


def test_every_celery_queue_in_the_app_has_a_consumer_in_compose() -> None:
    from app.models.enums import TASK_QUEUE
    from app.workers.celery_app import celery_app

    services = _compose()
    consumed = _queues(services["ai-worker"]) | _queues(services["ai-worker-audio"])
    needed = {str(queue) for queue in TASK_QUEUE.values()} | {
        route["queue"] for route in celery_app.conf.task_routes.values()
    }
    assert needed <= consumed


def test_compose_shares_one_prometheus_multiprocess_volume() -> None:
    loaded = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = loaded["services"]
    mount = "baraq_ai_prometheus:/var/run/prometheus_multiproc"
    for name in ("ai-api", "ai-worker", "ai-worker-audio"):
        assert services[name]["environment"]["PROMETHEUS_MULTIPROC_DIR"] == (
            "/var/run/prometheus_multiproc"
        )
        assert mount in services[name]["volumes"]
    assert "baraq_ai_prometheus" in loaded["volumes"]
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "/var/run/prometheus_multiproc" in dockerfile and "chown appuser" in dockerfile
