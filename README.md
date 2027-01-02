<p align="center">
  <img src="frontend/statics/datagentra.png" alt="Datagentra" width="360"/>
</p>

<p align="center">
  Ask questions in plain English. Get read-only SQL, interactive charts, and clear insights — locally with Ollama or in the cloud with OpenAI.
</p>

<p align="center">
  <a href="https://github.com/TinoFerrucci/Datagentra/actions/workflows/ci.yml"><img src="https://github.com/TinoFerrucci/Datagentra/actions/workflows/ci.yml/badge.svg" alt="CI"/></a>
  <img src="https://img.shields.io/badge/Python-3.12+-3776AB?logo=python&logoColor=white" alt="Python 3.12+"/>
  <img src="https://img.shields.io/badge/FastAPI-0.115+-009688?logo=fastapi&logoColor=white" alt="FastAPI"/>
  <img src="https://img.shields.io/badge/React-18.3-61DAFB?logo=react&logoColor=black" alt="React"/>
  <img src="https://img.shields.io/badge/TypeScript-5.6-3178C6?logo=typescript&logoColor=white" alt="TypeScript"/>
  <img src="https://img.shields.io/badge/License-MIT-lightgrey" alt="MIT License"/>
</p>

<p align="center">
  <a href="#features">Features</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="#docker">Docker</a> ·
  <a href="#configuration">Configuration</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#development">Development</a>
</p>

<p align="center">
  <img src="docs/screenshots/multi_query.png" alt="Datagentra chat interface with contextual follow-up query and automatic chart" width="100%"/>
</p>

## Why Datagentra

- **Question to insight in one chat** — streams query plan, SQL, rows, analytical summary, and chart progressively into a single interface.
- **Query any data source** — starts with a seeded e-commerce SQLite database, accepts CSV/Excel/SQLite uploads, and connects to PostgreSQL or MySQL.
- **Local or cloud LLMs** — run privately with Ollama or use OpenAI, switchable anytime from the UI.
- **Read-only by design** — blocks write operations at both the agent and SQLAlchemy execution layers across all supported databases.

## Features

| Area | Capabilities |
|---|---|
| **Ask** | 6-step NDJSON streaming pipeline, up to 2 automatic SQL retries on error, 6-turn contextual follow-up memory, persistent SQLite chat history, schema-aware query suggestions, and an SQL History panel. |
| **Visualize** | Automatic chart selection (bar, line, area, pie, scatter, KPI card, or data table), paginated data tables (25 rows/page) sortable by clicking column headers, Schema Explorer, and light/dark themes. |
| **Connect** | Built-in e-commerce SQLite sample DB (15 tables), CSV / Excel (`.xlsx`, `.xls`) / SQLite uploads with inline column rename/drop and natural-language fixes, plus live PostgreSQL and MySQL connections. |
| **Export** | Download query results as CSV, save charts as 2x PNG (preserving light/dark backgrounds), export full conversations to Markdown, and copy generated SQL in one click. |
| **Safety** | Read-only SQL enforcement (`INSERT`, `UPDATE`, `DELETE`, `DROP`, etc. blocked across SQLite, PostgreSQL, and MySQL), per-IP rate limiting (10/min ask, 5/min suggest), configurable `MAX_ROWS` limit, and local-only Ollama mode. |

<details>
<summary>More screenshots</summary>

<table>
  <tr>
    <td width="50%" align="center">
      <img src="docs/screenshots/bar.png" alt="Bar chart" width="100%"/><br/>
      <sub>Ranking query rendered as a horizontal bar chart</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/screenshots/timeline.png" alt="Time series chart" width="100%"/><br/>
      <sub>Date-based trend rendered as a time series</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <img src="docs/screenshots/pie.png" alt="Pie chart" width="100%"/><br/>
      <sub>Category distribution rendered as a pie chart</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/screenshots/kpi.png" alt="KPI card" width="100%"/><br/>
      <sub>Single-metric query rendered as a KPI card</sub>
    </td>
  </tr>
  <tr>
    <td colspan="2" align="center">
      <img src="docs/screenshots/multi_query_sql.png" alt="Generated SQL view" width="80%"/><br/>
      <sub>Generated SQL query inspectable and copyable on demand</sub>
    </td>
  </tr>
</table>

</details>

## Quick start

| Prerequisite | Requirement | Install |
|---|---|---|
| Python | 3.12+ | [python.org/downloads](https://www.python.org/downloads/) |
| uv | Latest | [docs.astral.sh/uv](https://docs.astral.sh/uv/) |
| Node.js | 24+ (includes npm) | [nodejs.org](https://nodejs.org/en/download) |
| LLM | OpenAI API key or Ollama | [OpenAI keys](https://platform.openai.com/api-keys) / [Ollama](https://ollama.com/download) |

1. Clone the repository:
   ```bash
   git clone https://github.com/TinoFerrucci/Datagentra.git && cd Datagentra
   ```
2. Run the setup and launcher script (creates `.env` files, seeds the sample SQLite DB, installs frontend dependencies, and starts backend `:8000` and frontend `:5173`):
   ```bash
   chmod +x setup.sh && ./setup.sh
   ```
3. Open **[http://localhost:5173](http://localhost:5173)** and complete the first-launch wizard to pick OpenAI or Ollama (changeable anytime from the gear icon in the sidebar).

## Docker

Run Datagentra without installing Python or Node.js locally:

```bash
cp backend/.env.example backend/.env
cp frontend/.env.example frontend/.env
# Edit backend/.env with your OPENAI_API_KEY or Ollama settings
docker compose up --build
```

Docker Compose runs `db-init` (seeds `db/datagentra.db` if missing), `backend` on `:8000` (with `/health` check), and `frontend` on `:5173`. Open **[http://localhost:5173](http://localhost:5173)** once healthy.

**Using host Ollama with Docker:** set `OLLAMA_BASE_URL=http://host.docker.internal:11434` in `backend/.env` and ensure Ollama listens on all interfaces on the host (e.g. `OLLAMA_HOST=0.0.0.0`).

**Changing the model with Docker:** what you choose in the wizard or in Settings is saved in `db/llm.env`, API key included, and from then on it wins over `LLM_PROVIDER`, `OPENAI_API_KEY`, `OPENAI_MODEL`, and `OLLAMA_MODEL` in `backend/.env`. To go back to `backend/.env`, delete `db/llm.env` and run `docker compose up -d --force-recreate backend`.

### Access from another machine

By default only this machine can use Datagentra: Docker publishes both ports on `127.0.0.1`, the frontend started by `setup.sh` listens only there, and the backend rejects any request whose `Origin` or `Host` is not local.

> **Warning:** there is no authentication. Once opened, anyone who can reach port `8000` can query your data, read and delete conversations, and change the model settings. Do it only on a network you trust.

To open it on purpose with Docker, for a machine whose address is `192.168.1.20`:

1. In `docker-compose.yml`, change the ports to `"8000:8000"` and `"5173:5173"`.
2. In `backend/.env`, add the address of the page and the name of the server:
   ```bash
   ALLOWED_ORIGINS=http://192.168.1.20:5173
   ALLOWED_HOSTS=192.168.1.20
   ```
3. In `frontend/.env`, set `VITE_API_URL=http://192.168.1.20:8000`.
4. Run `docker compose up --build` and open `http://192.168.1.20:5173`.

Without Docker, set the same two variables in `backend/.env`, add `--host 0.0.0.0` to the `uvicorn` command in `setup.sh` and `-- --host 0.0.0.0` to its `npm run dev`, and answer `http://192.168.1.20:8000` when it asks for the backend URL.

## Configuration

| Variable | File | Default | Description |
|---|---|---|---|
| `SQLITE_DB_PATH` | `backend/.env` | `../db/datagentra.db` | Path to the default SQLite database (overridden in Docker). |
| `CONVERSATIONS_DB_PATH` | `backend/.env` | `../db/conversations.db` | Path to the conversation history SQLite database. |
| `LLM_PROVIDER` | `backend/.env` | `openai` | Active LLM provider: `openai` or `ollama`. |
| `OPENAI_API_KEY` | `backend/.env` | — | OpenAI API key (required when `LLM_PROVIDER=openai`). |
| `OPENAI_MODEL` | `backend/.env` | `gpt-4o-mini` | OpenAI model used for planning, SQL, summaries, and charts. |
| `OLLAMA_BASE_URL` | `backend/.env` | `http://localhost:11434` | Ollama server URL. |
| `OLLAMA_MODEL` | `backend/.env` | `qwen2.5:7b` | Local Ollama model name. |
| `LLM_SETTINGS_PATH` | `docker-compose.yml` | — | File where the page saves the LLM choice, which wins over the environment. Without it, the choice is saved in `backend/.env`. |
| `MAX_UPLOAD_SIZE_MB` | `backend/.env` | `50` | Maximum allowed file upload size in MB. |
| `MAX_ROWS` | `backend/.env` | `500` | Maximum rows returned by a query for non-extensive plans. |
| `MAX_QUERIES` | `backend/.env` | `5` | Maximum queries per question, excluding SQL corrections. Invalid values or values below 1 default to 5. |
| `SUGGEST_CACHE_TTL_SECONDS` | `backend/.env` | `600` | Cache lifetime in seconds for suggested questions (`0` disables caching). |
| `ALLOWED_ORIGINS` | `backend/.env` | — | Comma-separated page addresses that can call the API, besides `http://localhost:5173` and `http://127.0.0.1:5173`. Write them as the browser sends them: scheme, host and port, without a final slash. |
| `ALLOWED_HOSTS` | `backend/.env` | — | Comma-separated host names or IPs, without port, that the backend answers to, besides `localhost` and `127.0.0.1`. |
| `VITE_API_URL` | `frontend/.env` | `http://localhost:8000` | Backend API base URL accessed from the browser. |

### LLM choice

- **OpenAI (cloud)** — defaults to `gpt-4o-mini` for fast, accurate multi-table SQL with no local hardware requirements.
- **Ollama (local)** — free and fully private; no query data leaves your machine. A solid starting model is `qwen3:8b` (`ollama pull qwen3:8b`). Browse other models in the [Ollama Library](https://ollama.com/library).

## Architecture

Each question runs through a 6-step streaming pipeline (`/api/ask/stream`) that emits NDJSON events as each stage completes:

```mermaid
flowchart LR
  Q["Question"] --> P["1. Plan"]
  P --> S["2. SQL"]
  S --> E["3. Execute"]
  E -->|"error (retry <= 2)"| F["Fix SQL"]
  F --> E
  E --> M["4. Summary"]
  M --> C["5. Chart"]
  C --> R["6. Response"]
```

```mermaid
flowchart LR
  UI["Browser (React + Vite :5173)"] --> API["FastAPI Backend (:8000)"]
  API --> SQLite["SQLite (default + history)"]
  API --> ExtDB["PostgreSQL / MySQL"]
  API --> OpenAI["OpenAI API"]
  API --> Ollama["Ollama (:11434)"]
```

<details>
<summary>API endpoints</summary>

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/health` | Health check used by Docker and `setup.sh` |
| `POST` | `/api/ask` | Full pipeline (blocking JSON response) |
| `POST` | `/api/ask/stream` | Full pipeline streamed progressively as NDJSON events |
| `GET` | `/api/suggest` | Schema-based question suggestions (cached) |
| `GET` | `/api/schema` | Active data source tables, columns, and relationships |
| `GET` | `/api/datasource` | List available data sources and the active source |
| `PUT` | `/api/datasource` | Switch the active data source |
| `GET` | `/api/llm-info` | Active LLM provider and model |
| `GET` | `/api/setup/status` | Check whether the LLM provider is configured |
| `POST` | `/api/setup` | Persist provider, model, and API key to `backend/.env` (`db/llm.env` with Docker) |
| `GET` | `/api/openai/models/current` | List OpenAI GPT models using the stored key |
| `POST` | `/api/openai/models` | Validate an OpenAI API key and list available GPT models |
| `GET` | `/api/ollama/models` | List models available in the local Ollama instance |
| `POST` | `/api/upload` | Upload a CSV, Excel (`.xlsx`/`.xls`), or SQLite `.db` file; optional CSV query parameters: `separator` and `skip_blank_header` |
| `POST` | `/api/upload/fix` | Apply a natural-language correction to an uploaded CSV |
| `POST` | `/api/upload/rename-column` | Rename a column in the upload preview |
| `POST` | `/api/upload/drop-column` | Drop a column from the upload preview |
| `POST` | `/api/upload/confirm` | Activate an uploaded file as the current data source |
| `DELETE` | `/api/upload/{session_id}` | Remove an uploaded file and its temporary copy |
| `POST` | `/api/database/connect` | Connect to an external PostgreSQL or MySQL database |
| `GET` | `/api/database/connections` | List active external database connections |
| `DELETE` | `/api/database/connections/{conn_id}` | Remove an external database connection |
| `GET` | `/api/conversations` | List saved conversations |
| `POST` | `/api/conversations` | Create a new conversation |
| `GET` | `/api/conversations/{conv_id}` | Retrieve a conversation and its messages |
| `DELETE` | `/api/conversations/{conv_id}` | Delete a conversation |
| `PATCH` | `/api/conversations/{conv_id}` | Rename a conversation |
| `POST` | `/api/logs` | Receive browser log entries for unified backend logging |

### Ambiguous CSV uploads

Send the file as the multipart `file` field. Without `separator`, `/api/upload` loads the file (HTTP 200) when:

- a single separator (comma, semicolon or tab) gives two columns or more with every sampled row as wide as the header. The comma also needs that no other separator splits both the header and a row, except a semicolon that fills no row, with a header of three columns or more and no wider than the comma one, when the rows are numbered 1, 2, 3… in the first column and no row, read by semicolon, has a first value that is a decimal comma, alone or with a unit (`1,5`, `2,5 m2`, `1,5 m3/s`, `1,5 g/100ml`). The semicolon does not load on its own if the comma gives a wider header, splits every row, fills some and, in the sampled rows, has no value beyond that header and no quote left open (the column limit and the rows after the sample are not checked here, so the upload can ask for a choice even if the comma cannot load the file);
- the comma and the semicolon both split the header and the tab does not, the semicolon fills every row but one shorter one (two full rows at least) and the comma splits at most one row without filling it: it loads by semicolon;
- no separator splits the header and at most one sampled row below it is split. A single column loads as numbers (or booleans) when every value is one; it stays text when a value has a leading zero, a decimal comma, a word like `NA` or a number beyond ±9007199254740991.

If no separator splits the first line but one splits two sampled rows or more, the first line may be a report title. The upload asks for a choice. Delete the lines above the column names and upload again to load the table. For a single column of decimal amounts like `1,50` and `2,75`, quote each value to keep it as text automatically or choose semicolon to load numbers.

A leading blank line with tabs may be a TSV header, so that file also needs the separator unless comma or semicolon is clear and has two columns or more and data rows. When the separator is not clear, nothing is loaded and `/api/upload` returns HTTP 422 with `detail` and `options`: for each separator that can read the sample, its `columns`, first 5 `rows` with the values as they would be loaded (as written in the file when it cannot be loaded that way, or is over about 1 MB: then the rest of the file is only checked after choosing), `mismatched_rows` (sampled rows whose width differs from the header), `problem` (why the file cannot be loaded that way, or `null`) and `converted` (`false` when `rows` are shown as written in the file instead of as loaded), the best fit first. Retry the same `.csv` file with `?separator=comma`, `?separator=semicolon`, or `?separator=tab`. A file with a clear separator that cannot be loaded (too many columns, say), with a quote that no reading can close, or with an unclosed header quote when no separator splits the header, gets a 422 with only `detail`.

To replace an uploaded source, upload the new file and confirm it with `/api/upload/confirm` and `{"source_id": "<new>", "replaces": "<old>"}`.

`separator=tab` keeps a leading line with tabs as the header, even if its columns have no names. Use `?separator=tab&skip_blank_header=true` if the tab-separated file instead has a named header after the blank lines.

</details>

## Development

**Backend** (from `backend/`):

```bash
uv run pytest -m "not integration"
uv run ruff check app tests
```

The tests run in four processes. Add `-n 0` to run them in one, for example to debug a single test.

**Frontend** (from `frontend/`):

```bash
npm run lint
npm test
npm run build
```

<details>
<summary>Troubleshooting</summary>

| Problem | Fix |
|---|---|
| `Connection refused` to Ollama from Docker | Set `OLLAMA_BASE_URL=http://host.docker.internal:11434` and configure host Ollama with `OLLAMA_HOST=0.0.0.0`. |
| `Permission denied` on `backend/.venv` | Run with a separate local env: `UV_PROJECT_ENVIRONMENT=.venv_local uv run ...`. |
| Browser CORS or API connection errors | Confirm `VITE_API_URL=http://localhost:8000` in `frontend/.env` and verify `curl http://localhost:8000/health` returns `{"status":"ok"}`. |
| `403 Origin not allowed` or `400 Invalid host header` | The page or the API is open at an address that is not allowed. Add it to `ALLOWED_ORIGINS` or `ALLOWED_HOSTS` in `backend/.env` and restart the backend. The "Try it out" button of `/docs` needs `http://localhost:8000` in `ALLOWED_ORIGINS`. |
| Port `8000` or `5173` already in use | `setup.sh` stops conflicting processes automatically; in Docker run `docker compose down` first. |
| External DB connection gone after restart | External PostgreSQL/MySQL connections are stored in memory; reconnect from the UI after restarting the backend. |
| Inspecting local logs | Check `logs/backend/startup.log`, `logs/backend/app.log`, `logs/frontend/startup.log`, and `logs/frontend/client.log`. |

</details>

## License

[MIT](LICENSE) © Tino Ferrucci
