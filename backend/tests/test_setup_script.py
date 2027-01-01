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
def setup_copy(tmp_path, monkeypatch):
    # The tests expect these to be unset, so an exported value must not reach setup.sh.
    for name in ("UNSET_DB_ROOT", "UNSET_DB_DIR", "UNSET_DOT", "UNSET_DB_PATH", "DB_ROOT_FROM_FILE"):
        monkeypatch.delenv(name, raising=False)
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


def run_setup(setup_copy, answers="\n\n\n", *, terminal=False, returncode=0):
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
    assert result.returncode == returncode, output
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


def plain(output):
    return re.sub(r"\x1b\[[0-9;]*m", "", output)


@pytest.mark.parametrize(
    ("saved_path", "used_path"),
    [
        ("/data/mine.db", "/data/mine.db"),
        ("/old/project/db/datagentra.db", "/old/project/db/datagentra.db"),
        ("custom.db", "{project}/backend/custom.db"),
        ("C:/data/mine.db", "C:/data/mine.db"),
    ],
)
def test_restart_warns_when_saved_database_differs_from_prepared_one(setup_copy, saved_path, used_path):
    env_file = setup_copy / "backend" / ".env"
    existing = f"SQLITE_DB_PATH={saved_path}\nMAX_UPLOAD_SIZE_MB=50\n".encode()
    env_file.write_bytes(existing)
    prepared = setup_copy / "db" / "datagentra.db"
    summary = f"Database:  {used_path.format(project=setup_copy)}\n"

    output = plain(run_setup(setup_copy, terminal=True))

    assert f"SQLITE_DB_PATH={saved_path}, but setup prepares {prepared}" in output
    assert f"Database already exists at: {prepared} (not used by the backend)" in output
    assert "Recreate it (not used by the backend)?" in output
    assert summary in output

    prepared.unlink()
    output = plain(run_setup(setup_copy))

    assert f"Database created: {prepared} (not used by the backend)" in output
    assert summary in output
    assert env_file.read_bytes().startswith(existing)


@pytest.mark.parametrize(
    ("saved_path", "database_exists"),
    [
        (path, exists)
        for path in (
            "{project}/db/datagentra.db",
            "../db/datagentra.db",
            "'../db/datagentra.db'",
            '"../db/datagentra.db"',
            "${{PWD}}/../db/datagentra.db",
            "${{UNSET_DB_ROOT:-..}}/db/datagentra.db",
            "{project}/alias/db/datagentra.db",
            "{project}/${{UNSET_DB_DIR:-db}}/datagentra.db",
            "{project}/db/${{UNSET_DOT:-.}}/${{UNSET_DOT:-.}}/datagentra.db",
        )
        for exists in (True, False)
    ]
    # A link to the file itself can only be compared once the database exists.
    + [("{project}/link.db", True)],
)
def test_restart_does_not_warn_for_other_spellings_of_prepared_database(setup_copy, saved_path, database_exists):
    prepared = setup_copy / "db" / "datagentra.db"
    (setup_copy / "alias").symlink_to(setup_copy)
    (setup_copy / "link.db").symlink_to(prepared)
    if not database_exists:
        prepared.unlink()
    (setup_copy / "backend" / ".env").write_text(f"SQLITE_DB_PATH={saved_path.format(project=setup_copy)}\n")

    output = plain(run_setup(setup_copy, terminal=True))

    assert "but setup prepares" not in output
    assert "not used by the backend" not in output
    assert f"Database:  {prepared}\n" in output


@pytest.mark.parametrize("saved_path", [r"C:\data\new.db", r"C:\data\cache.db"])
def test_restart_shows_backslashes_of_saved_database_path_as_written(setup_copy, saved_path):
    (setup_copy / "backend" / ".env").write_text(f"SQLITE_DB_PATH={saved_path}\n")

    output = plain(run_setup(setup_copy))

    assert f"SQLITE_DB_PATH={saved_path}, but setup prepares {setup_copy / 'db' / 'datagentra.db'}\n" in output
    assert f"Database:  {saved_path}\n" in output


@pytest.mark.parametrize("saved_path", ["", "''", '""', "${UNSET_DB_PATH}"])
def test_restart_warns_that_empty_database_path_is_not_saved_to_disk(setup_copy, saved_path):
    (setup_copy / "backend" / ".env").write_text(f"SQLITE_DB_PATH={saved_path}\n")

    output = plain(run_setup(setup_copy))

    assert "SQLITE_DB_PATH is empty in backend/.env" in output
    assert "(not used by the backend)" in output
    assert "Database:  in memory (lost when the backend stops)\n" in output


def test_restart_expands_environment_variable_in_saved_database_path(setup_copy, monkeypatch):
    monkeypatch.setenv("DB_ROOT", str(setup_copy / "db"))
    # python-dotenv gives the environment precedence over the file.
    (setup_copy / "backend" / ".env").write_text("DB_ROOT=/elsewhere\nSQLITE_DB_PATH=${DB_ROOT}/datagentra.db\n")

    output = plain(run_setup(setup_copy))

    assert "but setup prepares" not in output
    assert f"Database:  {setup_copy / 'db' / 'datagentra.db'}\n" in output


def test_restart_says_when_it_cannot_expand_saved_database_path(setup_copy):
    saved_path = "${DB_ROOT_FROM_FILE}/datagentra.db"
    (setup_copy / "backend" / ".env").write_text(f"DB_ROOT_FROM_FILE=../db\nSQLITE_DB_PATH={saved_path}\n")

    prepared = setup_copy / "db" / "datagentra.db"

    output = plain(run_setup(setup_copy, terminal=True))

    assert f"Setup cannot check SQLITE_DB_PATH={saved_path}" in output
    assert "but setup prepares" not in output
    assert f"Database already exists at: {prepared} (the backend may not use it)" in output
    assert "Recreate it (the backend may not use it)?" in output
    assert f"Database:  {saved_path}\n" in output

    prepared.unlink()
    output = plain(run_setup(setup_copy))

    assert f"Database created: {prepared} (the backend may not use it)" in output


def test_restart_reads_and_writes_crlf_config_with_consistent_line_endings(setup_copy):
    env_file = setup_copy / "backend" / ".env"
    existing = (
        f"SQLITE_DB_PATH={setup_copy}/db/datagentra.db\r\n"
        "LLM_PROVIDER='openai'\r\n"
        "MAX_UPLOAD_SIZE_MB=60\r\n"
    ).encode()
    env_file.write_bytes(existing)

    output = re.sub(r"\x1b\[[0-9;]*m", "", run_setup(setup_copy, "80\n\n\n", terminal=True))

    assert "[60]" in output
    updated = env_file.read_bytes()
    assert updated.startswith(existing.replace(b"=60\r\n", b"=80\r\n"))
    assert b"OPENAI_MODEL=gpt-4o-mini\r\n" in updated
    assert b"\r\n" in updated
    assert b"\n" not in updated.replace(b"\r\n", b"")


@pytest.mark.parametrize("change_upload_limit", [False, True])
def test_restart_keeps_symlinked_env_file_in_place(setup_copy, change_upload_limit):
    shared_env = setup_copy / "shared.env"
    env_file = setup_copy / "backend" / ".env"
    if change_upload_limit:
        existing = (
            f"SQLITE_DB_PATH={setup_copy}/db/datagentra.db\n"
            "LLM_PROVIDER='openai'\n"
            "OPENAI_MODEL='custom-model'\n"
            "OPENAI_API_KEY=''\n"
            "OLLAMA_BASE_URL=http://localhost:11434\n"
            "OLLAMA_MODEL=qwen2.5:7b\n"
            "MAX_UPLOAD_SIZE_MB=50\n"
        ).encode()
    else:
        existing = (
            f"SQLITE_DB_PATH={setup_copy}/db/datagentra.db\n"
            "LLM_PROVIDER='openai'\n"
            "MAX_UPLOAD_SIZE_MB=50\n"
        ).encode()
    shared_env.write_bytes(existing)
    env_file.symlink_to("../shared.env")

    run_setup(setup_copy, "80\n\n\n" if change_upload_limit else "\n\n\n")

    assert env_file.is_symlink()
    assert env_file.resolve() == shared_env.resolve()
    updated = shared_env.read_bytes()
    if change_upload_limit:
        assert b"MAX_UPLOAD_SIZE_MB=80\n" in updated
    else:
        assert b"OPENAI_MODEL=gpt-4o-mini\n" in updated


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


@pytest.mark.parametrize(
    ("ls_status", "install_status", "returncode", "calls"),
    [
        (0, 0, 0, ["ls --depth=0", "run dev"]),
        (1, 0, 0, ["ls --depth=0", "install --silent", "run dev"]),
        (1, 1, 1, ["ls --depth=0", "install --silent"]),
    ],
    ids=["current", "outdated", "install-fails"],
)
def test_setup_installs_outdated_frontend_dependencies_before_launching(
    setup_copy, monkeypatch, ls_status, install_status, returncode, calls
):
    # A shell function stands in for npm: the test directory may not run new scripts.
    npm_log = setup_copy / "npm.log"
    stub = setup_copy / "npm.sh"
    stub.write_text(
        f'npm() {{ echo "$*" >> "{npm_log}"; case $1 in ls) return {ls_status};; install) return {install_status};; esac; }}\n'
    )
    monkeypatch.setenv("BASH_ENV", str(stub))

    output = run_setup(setup_copy, returncode=returncode)

    assert [call for call in npm_log.read_text().splitlines() if call != "--version"] == calls
    assert ("Could not install the frontend dependencies" in output) is bool(returncode)
