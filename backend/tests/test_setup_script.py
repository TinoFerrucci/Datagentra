import errno
import os
import re
import select
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt", reason="setup.sh uses Unix shell commands and a pseudo-terminal")


@pytest.fixture
def setup_copy(tmp_path):
    script = Path(__file__).resolve().parents[2] / "setup.sh"
    shutil.copyfile(script, tmp_path / script.name)
    (tmp_path / "backend").mkdir()
    (tmp_path / "frontend" / "node_modules").mkdir(parents=True)
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "datagentra.db").touch()
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    # The test directory may be on a noexec mount. Run the system binary through symlinks.
    noop = shutil.which("true", path=os.defpath)
    assert noop is not None, "The setup test requires the system true executable"
    for name in ("uv", "npm", "curl", "lsof"):
        (stub_dir / name).symlink_to(noop)
    return tmp_path


def run_setup(setup_copy, answers="\n\n\n", *, terminal=False):
    env = {**os.environ, "BASH_COMPAT": "3.2", "PATH": f"{setup_copy / 'bin'}:{os.environ['PATH']}"}
    command = ["bash", "setup.sh"]
    if not terminal:
        result = subprocess.run(
            command, cwd=setup_copy, env=env, input=answers, capture_output=True, text=True, timeout=10
        )
    else:
        reader, writer = os.openpty()
        try:
            os.write(reader, answers.encode())
            result = subprocess.run(
                command, cwd=setup_copy, env=env, stdin=writer, capture_output=True, text=True, timeout=10
            )
        finally:
            os.close(reader)
            os.close(writer)

    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    return output


def test_restart_keeps_saved_settings_and_only_adds_missing_defaults(setup_copy):
    env_file = setup_copy / "backend" / ".env"
    existing = (
        b"# Model selected in Settings\n"
        b"LLM_PROVIDER='ollama'\n"
        b"OLLAMA_MODEL='otro'\n"
        b"OPENAI_API_KEY='fixture-only'\n"
        b"# OPENAI_MODEL=old-model\n"
        b"MAX_ROWS=50\n"
        b"MAX_QUERIES=3\n"
        b"CONVERSATIONS_DB_PATH=custom.db\n"
        b"SUGGEST_CACHE_TTL_SECONDS=0\n"
        b"\n"
        b"CUSTOM_TEXT='first line\n"
        b"OLLAMA_BASE_URL=part of the custom value\n"
        b"last line'"
    )
    env_file.write_bytes(existing)

    output = run_setup(setup_copy)

    updated = env_file.read_bytes()
    assert updated.startswith(existing)
    assert updated[len(existing):].startswith(b"\n")
    assert set(updated[len(existing) + 1:].splitlines()) == {
        b"MAX_UPLOAD_SIZE_MB=50",
        f"SQLITE_DB_PATH={setup_copy}/db/datagentra.db".encode(),
        b"OPENAI_MODEL=gpt-4o-mini",
        b"OLLAMA_BASE_URL=http://localhost:11434",
    }
    assert b"\r" not in updated
    assert "fixture-only" not in output
    run_setup(setup_copy)
    assert env_file.read_bytes() == updated


def test_restart_shows_existing_upload_limit_and_saves_new_answer(setup_copy):
    env_file = setup_copy / "backend" / ".env"
    existing = (
        "# Configuración — non-ASCII text ahead of the upload limit\n"
        f"SQLITE_DB_PATH={setup_copy}/custom.db\n"
        "LLM_PROVIDER='openai'\n"
        "OPENAI_MODEL='custom-model'\n"
        "OPENAI_API_KEY=''\n"
        "OLLAMA_BASE_URL=http://local-ollama:11434\n"
        "OLLAMA_MODEL=other-model\n"
        "MAX_UPLOAD_SIZE_MB=60\n"
        "export MAX_UPLOAD_SIZE_MB = '125' # custom limit\n"
        "# End of settings"
    ).encode()
    env_file.write_bytes(existing)
    env_file.chmod(0o640)

    run_setup(setup_copy)
    assert env_file.read_bytes() == existing

    output = run_setup(setup_copy, "80\n\n\n", terminal=True)

    assert "Maximum upload file size (MB) [125]" in re.sub(r"\x1b\[[0-9;]*m", "", output)
    assert env_file.read_bytes() == existing.replace(b"'125'", b"'80'")
    assert (env_file.stat().st_mode & 0o777) == 0o640

    double_quoted = existing.replace(b"'125'", b'"125"')
    env_file.write_bytes(double_quoted)
    output = run_setup(setup_copy, "80\n\n\n", terminal=True)

    assert "Maximum upload file size (MB) [125]" in re.sub(r"\x1b\[[0-9;]*m", "", output)
    assert env_file.read_bytes() == double_quoted.replace(b'"125"', b'"80"')

    unclosed_escaped = existing.replace(b"'125'", b"'125\\'")
    env_file.write_bytes(unclosed_escaped)
    run_setup(setup_copy, "80\n\n\n")
    assert env_file.read_bytes() == unclosed_escaped.replace(b"'125\\'", b"80")


def test_restart_aborts_without_overwriting_if_env_changes_during_prompts(setup_copy):
    env_file = setup_copy / "backend" / ".env"
    env_file.write_bytes(b"LLM_PROVIDER='openai'\nMAX_UPLOAD_SIZE_MB='50'\n")
    concurrent = b"LLM_PROVIDER='ollama'\nOLLAMA_MODEL='otro'\nMAX_UPLOAD_SIZE_MB='50'\n"
    env = {**os.environ, "BASH_COMPAT": "3.2", "PATH": f"{setup_copy / 'bin'}:{os.environ['PATH']}"}

    master, slave = os.openpty()
    proc = None
    chunks = []
    try:
        proc = subprocess.Popen(
            ["bash", "setup.sh"],
            cwd=setup_copy,
            env=env,
            stdin=slave,
            stdout=slave,
            stderr=slave,
        )
        os.close(slave)
        slave = -1

        prompt_seen = False
        while not prompt_seen:
            ready, _, _ = select.select([master], [], [], 5)
            assert ready, "Timed out waiting for setup.sh upload limit prompt"
            data = os.read(master, 4096)
            assert data, "setup.sh exited before prompting"
            chunks.append(data)
            if b"Maximum upload file size (MB)" in b"".join(chunks):
                prompt_seen = True

        env_file.write_bytes(concurrent)
        os.write(master, b"80\n\n\n")
        proc.wait(timeout=10)

        while True:
            ready, _, _ = select.select([master], [], [], 0.2)
            if not ready:
                break
            try:
                data = os.read(master, 4096)
            except OSError as exc:
                if exc.errno == errno.EIO:
                    break
                raise
            if not data:
                break
            chunks.append(data)
    finally:
        if slave != -1:
            os.close(slave)
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        os.close(master)

    output = b"".join(chunks).decode("utf-8", errors="replace")
    assert proc.returncode == 1, output
    assert "backend/.env changed during setup" in output
    assert env_file.read_bytes() == concurrent


def test_setup_script_avoids_syntax_missing_from_macos_bash():
    # Bash 3.2 is not available to run the script, so look for bash 4 constructs and offset slices instead.
    script = (Path(__file__).resolve().parents[2] / "setup.sh").read_text(encoding="utf-8")
    bash4 = (
        r"(declare|local|typeset) +-[a-zA-Z]*A"
        r"|\$\{\w+(,,?|\^\^?)\}"
        r"|\$\{\w+:[^-=?+]"
        r"|\|&|&>>|\b(readarray|mapfile|coproc)\b"
    )

    assert re.search(bash4, script) is None


@pytest.mark.parametrize(("answer", "kept"), [("", True), ("n", True), ("y", False), ("Y", False)])
def test_database_is_only_recreated_on_yes(setup_copy, answer, kept):
    run_setup(setup_copy, f"\n\n{answer}\n")

    # The uv stand-in does not seed, so a deleted database stays absent.
    assert (setup_copy / "db" / "datagentra.db").exists() is kept


def test_first_setup_writes_original_defaults(setup_copy):
    run_setup(setup_copy)

    assert (setup_copy / "backend" / ".env").read_bytes() == (
        "# SQLite database\n"
        f"SQLITE_DB_PATH={setup_copy}/db/datagentra.db\n"
        "\n"
        "# LLM Provider — configured from the UI on first launch\n"
        "LLM_PROVIDER=openai\n"
        "OPENAI_API_KEY=\n"
        "OPENAI_MODEL=gpt-4o-mini\n"
        "OLLAMA_BASE_URL=http://localhost:11434\n"
        "OLLAMA_MODEL=qwen2.5:7b\n"
        "\n"
        "# App config\n"
        "MAX_UPLOAD_SIZE_MB=50\n"
    ).encode()
