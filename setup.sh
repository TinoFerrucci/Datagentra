#!/usr/bin/env bash
# =============================================================================
# Datagentra — Setup Script
# Configures .env files and creates the local SQLite database
# =============================================================================

set -euo pipefail

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

ask() {
    local varname="$1" prompt="$2" default="$3" input
    if [[ -n "$default" ]]; then
        read -rp "$(echo -e "${CYAN}${prompt}${NC} [${YELLOW}${default}${NC}]: ")" input
        input="${input:-$default}"
    else
        read -rp "$(echo -e "${CYAN}${prompt}${NC}: ")" input
    fi
    printf -v "$varname" '%s' "$input"
}


banner() {
    echo -e "${BOLD}"
    echo "╔══════════════════════════════════════════════════════╗"
    echo "║          Datagentra — Autonomous Data Analyst        ║"
    echo "║                    Setup Wizard                      ║"
    echo "╚══════════════════════════════════════════════════════╝"
    echo -e "${NC}"
}

section() {
    echo
    echo -e "${BOLD}${GREEN}▶ $1${NC}"
    echo "────────────────────────────────────────"
}

success() { echo -e "${GREEN}✓ $1${NC}"; }
# %s keeps the backslashes of saved paths as written.
warn()    { printf '%b⚠ %s%b\n' "$YELLOW" "$1" "$NC"; }
info()    { echo -e "${CYAN}ℹ $1${NC}"; }
error()   { echo -e "${RED}✗ $1${NC}" >&2; }

read_backend_config() {
    local remaining line first_line prefix key value suffix is_quoted
    local assignment_re="^[[:blank:]]*(export[[:blank:]]+)?('[^']+'|[^=#[:space:]]+)[[:blank:]]*=[[:blank:]]*"
    local quoted_re="^('([^'\\\\]|\\\\.)*'|\"([^\"\\\\]|\\\\.)*\")"
    local comment_re='[[:blank:]]+#.*$'

    # The sentinel keeps command substitution from stripping trailing newlines.
    backend_config=$(cat "$BACKEND_ENV" && printf '.')
    backend_config=${backend_config%.}
    backend_config_eol=$'\n'
    if [[ $backend_config == *$'\n'* ]]; then
        first_line=${backend_config%%$'\n'*}
        if [[ $first_line == *$'\r' ]]; then
            backend_config_eol=$'\r\n'
        fi
    fi
    remaining=$backend_config
    while [[ -n "$remaining" ]]; do
        line=${remaining%%$'\n'*}
        line=${line%$'\r'}
        if [[ $line =~ $assignment_re ]]; then
            prefix=${BASH_REMATCH[0]}
            key=${BASH_REMATCH[2]}
            key=${key#\'}
            key=${key%\'}
            if [[ $key =~ ^[a-zA-Z_][a-zA-Z0-9_]*$ ]]; then
                existing_keys+="$key "
            fi

            value=${line#"$prefix"}
            suffix=${remaining#"$prefix"}
            is_quoted=false
            # A quoted value can span multiple lines, including lines that look like settings.
            if [[ $suffix =~ $quoted_re ]]; then
                value=${BASH_REMATCH[0]}
                remaining=${suffix#"$value"}
                is_quoted=true
            elif [[ $value =~ $comment_re ]]; then
                value=${value%"${BASH_REMATCH[0]}"}
            fi

            if [[ $key == MAX_UPLOAD_SIZE_MB ]]; then
                upload_before=${backend_config%"$suffix"}
                upload_raw=${value%"${value##*[![:blank:]]}"}
                upload_after=${suffix#"$upload_raw"}
                upload_default=$upload_raw
                upload_quote=
                if [[ $is_quoted == true && $upload_raw == \'* ]]; then
                    upload_quote="'"
                    upload_default=${upload_raw#\'}
                    upload_default=${upload_default%\'}
                elif [[ $is_quoted == true ]]; then
                    upload_quote='"'
                    upload_default=${upload_raw#\"}
                    upload_default=${upload_default%\"}
                fi
            elif [[ $key == SQLITE_DB_PATH ]]; then
                saved_sqlite_db_path=${value%"${value##*[![:blank:]]}"}
                if [[ $is_quoted == true && $saved_sqlite_db_path == \'* ]]; then
                    saved_sqlite_db_path=${saved_sqlite_db_path#\'}
                    saved_sqlite_db_path=${saved_sqlite_db_path%\'}
                elif [[ $is_quoted == true ]]; then
                    saved_sqlite_db_path=${saved_sqlite_db_path#\"}
                    saved_sqlite_db_path=${saved_sqlite_db_path%\"}
                fi
            fi
        fi
        if [[ $remaining == *$'\n'* ]]; then
            remaining=${remaining#*$'\n'}
        else
            break
        fi
    done
}

# Expands ${NAME} and ${NAME:-default} as python-dotenv does for the backend.
# Fails on a name that only the file defines.
expand_backend_value() {
    local rest=$1 ref name default ref_re='\$\{([^}:]*)(:-([^}]*))?\}'
    expanded_value=
    while [[ $rest =~ $ref_re ]]; do
        ref=${BASH_REMATCH[0]}
        name=${BASH_REMATCH[1]}
        default=${BASH_REMATCH[3]}
        expanded_value+=${rest%%"$ref"*}
        rest=${rest#*"$ref"}
        if [[ $name == PWD ]]; then
            expanded_value+="${SCRIPT_DIR}/backend"
        elif printenv "$name" >/dev/null; then
            expanded_value+=$(printenv "$name")
        elif [[ $existing_keys != *" $name "* ]]; then
            expanded_value+=$default
        else
            return 1
        fi
    done
    expanded_value+=$rest
}

save_backend_config() (
    local temp_env
    temp_env=$(mktemp "${BACKEND_ENV}.XXXXXX")
    trap 'rm -f "$temp_env"' EXIT
    cp -p "$BACKEND_ENV" "$temp_env"
    printf '%s' "$updated_config" > "$temp_env"
    if ! cmp -s "$BACKEND_ENV" <(printf '%s' "$backend_config"); then
        error "backend/.env changed during setup. Run ./setup.sh again."
        exit 1
    fi
    if [[ -L "$BACKEND_ENV" ]]; then
        cat "$temp_env" > "$BACKEND_ENV"
    else
        mv -f "$temp_env" "$BACKEND_ENV"
    fi
)

# ─────────────────────────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────────────────────────

banner

SQLITE_DB_PATH="${SCRIPT_DIR}/db/datagentra.db"
BACKEND_ENV="${SCRIPT_DIR}/backend/.env"
backend_env_exists=false
saved_sqlite_db_path=
backend_config_eol=$'\n'
upload_default=50
# Space-delimited, not an associative array: macOS ships bash 3.2.
existing_keys=" "
if [[ -f "$BACKEND_ENV" ]]; then
    backend_env_exists=true
    read_backend_config
fi

# ── App config ────────────────────────────────────────────────────────────────
section "General configuration"
ask MAX_UPLOAD_SIZE_MB "Maximum upload file size (MB)" "${upload_default:-50}"
ask VITE_API_URL       "Backend URL (for the frontend)" "http://localhost:8000"

# ── Write backend/.env ────────────────────────────────────────────────────────
section "Writing .env files"

default_config=$(cat <<EOF
# SQLite database
SQLITE_DB_PATH=${SQLITE_DB_PATH}

# LLM Provider — configured from the UI on first launch
LLM_PROVIDER=openai
OPENAI_API_KEY=
OPENAI_MODEL=gpt-4o-mini
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_MODEL=qwen2.5:7b

# App config
MAX_UPLOAD_SIZE_MB=${MAX_UPLOAD_SIZE_MB}
EOF
)

if [[ $backend_env_exists == true ]]; then
    updated_config=$backend_config
    if [[ $existing_keys == *" MAX_UPLOAD_SIZE_MB "* && $MAX_UPLOAD_SIZE_MB != "$upload_default" ]]; then
        updated_config="${upload_before}${upload_quote}${MAX_UPLOAD_SIZE_MB}${upload_quote}${upload_after}"
    fi
    while IFS= read -r setting; do
        if [[ $setting == *=* && $existing_keys != *" ${setting%%=*} "* ]]; then
            if [[ -n $updated_config && $updated_config != *$'\n' ]]; then
                updated_config+=$backend_config_eol
            fi
            updated_config+="$setting"$backend_config_eol
        fi
    done <<< "$default_config"
    if [[ $updated_config != "$backend_config" ]]; then
        save_backend_config
    fi
    success "backend/.env configuration saved"
else
    (
        set -o noclobber
        printf '%s\n' "$default_config" > "$BACKEND_ENV"
    )
    success "backend/.env created"
fi

cat > "${SCRIPT_DIR}/frontend/.env" <<EOF
VITE_API_URL=${VITE_API_URL}
EOF

success "frontend/.env created"

# ── Create SQLite database ────────────────────────────────────────────────────
section "Creating SQLite database"

backend_db_path=$SQLITE_DB_PATH
db_note=
if [[ $existing_keys == *" SQLITE_DB_PATH "* ]]; then
    if ! expand_backend_value "$saved_sqlite_db_path"; then
        backend_db_path=$saved_sqlite_db_path
        db_note=" (the backend may not use it)"
        warn "Setup cannot check SQLITE_DB_PATH=${saved_sqlite_db_path}; make sure it points to ${SQLITE_DB_PATH}"
    elif [[ -z $expanded_value ]]; then
        backend_db_path="in memory (lost when the backend stops)"
        db_note=" (not used by the backend)"
        warn "SQLITE_DB_PATH is empty in backend/.env, but setup prepares ${SQLITE_DB_PATH}"
    else
        saved_db_file=$expanded_value
        # The backend starts in backend/, so relative paths are resolved from there.
        if [[ $saved_db_file != /* && $saved_db_file != [a-zA-Z]:* ]]; then
            saved_db_file="${SCRIPT_DIR}/backend/${saved_db_file}"
        fi
        # -ef compares files through symlinks. A database not created yet is matched by folder and name.
        if [[ ! "$saved_db_file" -ef "$SQLITE_DB_PATH" ]] &&
            ! [[ "${saved_db_file##*/}" == "${SQLITE_DB_PATH##*/}" && "${saved_db_file%/*}" -ef "${SQLITE_DB_PATH%/*}" ]]; then
            backend_db_path=$saved_db_file
            db_note=" (not used by the backend)"
            warn "backend/.env sets SQLITE_DB_PATH=${saved_sqlite_db_path}, but setup prepares ${SQLITE_DB_PATH}"
        fi
    fi
fi

if [[ -f "$SQLITE_DB_PATH" ]]; then
    warn "Database already exists at: ${SQLITE_DB_PATH}${db_note}"
    ask RESEED "Recreate it${db_note}? (this will delete all data) [y/N]" "N"
    if [[ "$RESEED" == [yY] ]]; then
        rm -f "$SQLITE_DB_PATH"
        info "Database deleted, recreating..."
    else
        success "Keeping existing database"
    fi
fi

if [[ ! -f "$SQLITE_DB_PATH" ]]; then
    # Try uv first, then python3
    SEED_SCRIPT="${SCRIPT_DIR}/db/seed_sqlite.py"
    if command -v uv &>/dev/null; then
        (cd "${SCRIPT_DIR}/backend" && SQLITE_DB_PATH="$SQLITE_DB_PATH" uv run python "${SEED_SCRIPT}")
    elif command -v python3 &>/dev/null; then
        SQLITE_DB_PATH="$SQLITE_DB_PATH" python3 "${SEED_SCRIPT}"
    else
        error "Neither 'uv' nor 'python3' found. Install Python 3.12+ to create the database."
        exit 1
    fi
    success "Database created: ${SQLITE_DB_PATH}${db_note}"
fi

# ── Summary ───────────────────────────────────────────────────────────────────
section "Setup complete"

echo
echo -e "${BOLD}Configuration saved:${NC}"
printf '  Database:  %b%s%b\n' "$YELLOW" "$backend_db_path" "$NC"
echo -e "  Frontend:  ${YELLOW}http://localhost:5173${NC}"
echo -e "  Backend:   ${YELLOW}http://localhost:8000${NC}"
echo -e "  LLM:       ${CYAN}configurable from the UI on first launch${NC}"
echo

# ── Check dependencies ────────────────────────────────────────────────────────
section "Checking dependencies"

if ! command -v uv &>/dev/null; then
    error "'uv' is not installed. Install it with: curl -LsSf https://astral.sh/uv/install.sh | sh"
    exit 1
fi
success "uv $(uv --version 2>&1 | head -1)"

if ! command -v npm &>/dev/null; then
    error "'npm' is not installed. Install Node.js from https://nodejs.org/"
    exit 1
fi
success "npm $(npm --version)"

# ── Install frontend deps if needed ───────────────────────────────────────────
# npm ls fails when a package is missing or older than package.json asks for.
if ! (cd "${SCRIPT_DIR}/frontend" && npm ls --depth=0) &>/dev/null; then
    info "Installing frontend dependencies..."
    if ! (cd "${SCRIPT_DIR}/frontend" && npm install --silent); then
        error "Could not install the frontend dependencies. Run 'npm install' in frontend/ to see why."
        exit 1
    fi
    success "Frontend dependencies installed"
fi

# ── Launch ────────────────────────────────────────────────────────────────────
section "Starting the application"

# Kill any existing processes on these ports
for port in 8000 5173; do
    pid=$(lsof -ti tcp:"$port" 2>/dev/null || true)
    if [[ -n "$pid" ]]; then
        warn "Port $port in use (PID $pid) — stopping..."
        kill -9 $pid 2>/dev/null || true
        sleep 0.5
    fi
done

mkdir -p "${SCRIPT_DIR}/logs/backend" "${SCRIPT_DIR}/logs/frontend"
BACKEND_LOG="${SCRIPT_DIR}/logs/backend/startup.log"
FRONTEND_LOG="${SCRIPT_DIR}/logs/frontend/startup.log"

info "Starting backend  → startup logs in logs/backend/startup.log | app logs in logs/backend/app.log"
(cd "${SCRIPT_DIR}/backend" && uv run uvicorn app.main:app --port 8000) > "$BACKEND_LOG" 2>&1 &
BACKEND_PID=$!

info "Starting frontend → startup logs in logs/frontend/startup.log | client logs in logs/frontend/client.log"
(cd "${SCRIPT_DIR}/frontend" && npm run dev) > "$FRONTEND_LOG" 2>&1 &
FRONTEND_PID=$!

# Wait for backend to be ready
info "Waiting for backend to be ready..."
for i in $(seq 1 30); do
    if curl -sf http://localhost:8000/health &>/dev/null; then
        break
    fi
    if ! kill -0 "$BACKEND_PID" 2>/dev/null; then
        error "Backend failed to start. Check logs/backend/startup.log:"
        tail -20 "$BACKEND_LOG"
        kill "$FRONTEND_PID" 2>/dev/null || true
        exit 1
    fi
    sleep 1
done

if ! curl -sf http://localhost:8000/health &>/dev/null; then
    error "Backend did not respond in time. Check logs/backend/startup.log:"
    tail -20 "$BACKEND_LOG"
    kill "$BACKEND_PID" "$FRONTEND_PID" 2>/dev/null || true
    exit 1
fi

success "Backend ready at http://localhost:8000"

# Wait for frontend to be ready
info "Waiting for frontend to be ready..."
for i in $(seq 1 30); do
    if curl -sf http://localhost:5173 &>/dev/null; then
        break
    fi
    if ! kill -0 "$FRONTEND_PID" 2>/dev/null; then
        error "Frontend failed to start. Check logs/frontend/startup.log:"
        tail -20 "$FRONTEND_LOG"
        break
    fi
    sleep 1
done

success "Frontend ready at http://localhost:5173"

echo
echo -e "${BOLD}${GREEN}╔══════════════════════════════════════════════════════╗${NC}"
echo -e "${BOLD}${GREEN}║   Datagentra running at http://localhost:5173        ║${NC}"
echo -e "${BOLD}${GREEN}╚══════════════════════════════════════════════════════╝${NC}"
echo
echo -e "  Backend PID:  ${YELLOW}${BACKEND_PID}${NC}   (startup: logs/backend/startup.log | app: logs/backend/app.log)"
echo -e "  Frontend PID: ${YELLOW}${FRONTEND_PID}${NC}  (startup: logs/frontend/startup.log | client: logs/frontend/client.log)"
echo
echo -e "  To stop: ${CYAN}kill ${BACKEND_PID} ${FRONTEND_PID}${NC}"
echo

# Keep script alive so Ctrl+C stops both processes
cleanup() {
    echo
    warn "Stopping services..."
    kill "$BACKEND_PID" "$FRONTEND_PID" 2>/dev/null || true
    success "Services stopped."
}
trap cleanup EXIT INT TERM

wait "$BACKEND_PID" "$FRONTEND_PID"
