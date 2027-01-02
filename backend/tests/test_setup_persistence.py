"""The LLM chosen in the page survives a restart, also when the environment says something else."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from dotenv import dotenv_values

REPO = Path(__file__).resolve().parents[2]
LLM_VARIABLES = ("LLM_PROVIDER", "OPENAI_API_KEY", "OPENAI_MODEL", "OLLAMA_MODEL", "LLM_SETTINGS_PATH")

CLIENT = """
import json, os, sys
from fastapi.testclient import TestClient
from app.main import app

client = TestClient(app)
info = client.get("/api/llm-info").json()
print(json.dumps([info["provider"], info["model"], os.getenv("OPENAI_API_KEY")]))
choice = json.loads(sys.argv[1])
if choice:
    client.post("/api/setup", json=choice).raise_for_status()
"""


@pytest.fixture
def start_backend(tmp_path):
    """Starts a new process on a copy of the app with its own .env. Returns the LLM it starts with, then saves."""
    root = tmp_path / "backend"
    shutil.copytree(REPO / "backend" / "app", root / "app", ignore=shutil.ignore_patterns("__pycache__"))
    base = {k: v for k, v in os.environ.items() if k not in LLM_VARIABLES}
    base["SQLITE_DB_PATH"] = str(tmp_path / "data.db")
    base["CONVERSATIONS_DB_PATH"] = str(tmp_path / "conversations.db")

    def start(env: dict[str, str], save: dict | None = None) -> list:
        result = subprocess.run(
            [sys.executable, "-c", CLIENT, json.dumps(save)],
            cwd=root, env=base | env, capture_output=True, text=True, timeout=120,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(next(line for line in result.stdout.splitlines() if line.startswith("[")))

    return start


# Each start imports the whole app (several seconds), so one test follows the restarts in a row.
def test_choice_made_in_the_page_wins_over_the_environment_after_each_restart(start_backend, tmp_path):
    (tmp_path / "volume").mkdir()
    env = {
        "LLM_PROVIDER": "openai",
        "OPENAI_API_KEY": "sk-from-env-file",
        "OPENAI_MODEL": "gpt-4o-mini",
        "OLLAMA_MODEL": "qwen2.5:7b",
        "LLM_SETTINGS_PATH": str(tmp_path / "volume" / "llm.env"),
    }

    first = start_backend(env, save={"provider": "ollama", "model": "qwen3:8b"})
    assert first == ["openai", "gpt-4o-mini", "sk-from-env-file"]

    second = start_backend(env, save={"provider": "openai", "model": "gpt-4o", "api_key": "sk-from-page"})
    assert second == ["ollama", "qwen3:8b", "sk-from-env-file"]

    assert start_backend(env) == ["openai", "gpt-4o", "sk-from-page"]
    # A rebuilt container loses /app/.env: nothing may depend on it.
    assert not (tmp_path / "backend" / ".env").exists()


def test_without_settings_path_backend_env_is_used_and_the_environment_wins(start_backend, tmp_path):
    env_file = tmp_path / "backend" / ".env"
    env_file.write_text("LLM_PROVIDER=openai\nOPENAI_MODEL=gpt-4o\nOPENAI_API_KEY=sk-local\n")

    started = start_backend(
        {"OPENAI_API_KEY": "sk-from-environment"}, save={"provider": "ollama", "model": "qwen3:8b"},
    )

    assert started == ["openai", "gpt-4o", "sk-from-environment"]
    assert dotenv_values(env_file) == {
        "LLM_PROVIDER": "ollama",
        "OPENAI_MODEL": "gpt-4o",
        "OPENAI_API_KEY": "sk-local",
        "OLLAMA_MODEL": "qwen3:8b",
    }


def test_docker_keeps_the_choice_in_the_mounted_folder_and_out_of_git():
    compose = yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))
    backend = compose["services"]["backend"]

    assert "./db:/app/db" in backend["volumes"]
    assert backend["environment"]["LLM_SETTINGS_PATH"] == "/app/db/llm.env"
    assert "db/llm.env" in (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
