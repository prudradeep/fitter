# Source Code Guide

This document maps the Dr Transition / Fitter FairImpact Platform source code. It is intended to help a developer find the right part of the repository before changing behavior. Installation, environment variables, API usage, and detailed release commands remain in the [README](../README.md), [API usage guide](API_USAGE_GUIDE.md), [backend sync deployment guide](BACKEND_SYNC_DEPLOYMENT.md), and [Windows installer guide](WINDOWS_DESKTOP_INSTALLER.md).

## 1. System at a glance

The application is a Python FastAPI service with a browser interface. The same application code supports two deployment modes:

- **Central server:** FastAPI and MySQL provide shared application and synchronization APIs.
- **Desktop/client:** a local FastAPI process serves the UI and uses SQLite plus local FAISS indexes. A Tauri launcher starts and supervises the local services.

In a synchronized desktop deployment, the client talks to the central server through authenticated sync APIs. It does not connect directly to the server's MySQL database.

```text
Browser or Tauri window
        │ HTTP / JSON
        ▼
FastAPI app (app/main.py)
   ├── HTML and static assets (app/templates, app/static)
   ├── Routes (app/routes)
   ├── Domain and workflow services (app/services)
   ├── SQLAlchemy models and database layer (app/models.py, app/db)
   └── LLM, embedding, retrieval and grounding providers
        │
        ├── MySQL in central-server mode
        └── SQLite and FAISS in desktop/client mode
```

The Windows desktop package adds a native Tauri shell and separately packaged Python services:

```text
DrTransition.exe (Tauri)
   ├── drtransition-backend.exe (FastAPI app)
   └── grounding service executable (reranker or NLI mode)
```

## 2. Repository map

| Path | Responsibility |
|---|---|
| `app/main.py` | Creates the FastAPI application, mounts static files/templates and routers, applies middleware, and owns startup/shutdown work. |
| `app/routes/` | HTTP endpoints and request/response handling. Routes call services for business logic. |
| `app/services/` | Application and domain logic: conversation workflow, hazard and mitigation operations, knowledge retrieval, sync, translations, reporting, and integrations. |
| `app/db/` | Database sessions, schema setup, migration execution, SQLite-specific migration support, and knowledge schema helpers. |
| `app/seed/` | Loading reference data and SQLite baseline data from checked-in sources. |
| `app/models.py` | SQLAlchemy ORM entities and relationships. |
| `app/schemas.py` | Pydantic request/response and validation models. |
| `app/auth.py`, `app/security.py` | Login/session handling, authorization dependencies, CSRF and response security helpers. |
| `app/config.py` | Settings model, environment loading, and runtime configuration. |
| `app/static/` | Browser JavaScript, CSS, images, map data, and vendored browser libraries. |
| `app/templates/` | Jinja HTML pages and Markdown response fragments used by the conversational UI. |
| `app/prompts/` | Prompt text loaded by prompt services for model-assisted tasks and workflow responses. |
| `app/grounding_servers/` | Model-backed reranking and natural-language-inference service implementations. |
| `kb/` | Knowledge source files used for retrieval and offline/reference seeding. |
| `data/` | Runtime and local state, such as the SQLite database, generated indexes, uploads, or caches. Treat this as deployment data, not source code. |
| `desktop/tauri/` | Tauri launcher source, Rust configuration, capability declarations, and its small UI shell. |
| `packaging/python/` | Entry points used to launch packaged backend and grounding processes. |
| `packaging/windows/` | PyInstaller specs, Inno Setup definitions, installer assets/configuration, and Windows build scripts. |
| `scripts/` | Explicit operational tasks, such as migrations, seed/import operations, and service start/stop helpers. |
| `config/` | Example client/server runtime configuration templates. |
| `docs/` | User, API, deployment, requirements, and developer documentation. |
| `tests/`, `testcases/` | Automated tests and data-driven regression cases; these are not part of the runtime application. |
| `pyproject.toml`, `uv.lock` | Python project metadata, dependencies, and resolved dependency lock. |
| `schema.sql` | Base SQL schema for database initialization. Incremental changes are also represented by migration files under `app/db/migrations/`. |

Generated or machine-specific directories such as `__pycache__/`, `.venv/`, `.pytest_cache/`, `.ruff_cache/`, `desktop/tauri/src-tauri/target/`, `dist/`, and intermediate contents of `build/` are not source modules. They can be recreated by the relevant tools/build scripts. The finished installer in `build/` is a release artifact, not source.

## 3. Application startup and request lifecycle

### Startup

`app/main.py` imports settings, configures logging, creates `FastAPI`, mounts `/static`, creates Jinja template support, and includes the routers for authentication, application APIs, read-only listings, and synchronization. It also configures middleware for request IDs, CSRF checks, security headers, metrics, access logging, and server-mode route restrictions.

The lifespan/startup logic in `app/main.py` prepares the selected database, runs the configured runtime schema checks/migrations, and initializes selected prompt and knowledge data. Startup behavior depends on settings: sync-only server mode deliberately avoids work not required for synchronization, while a local client may initialize local database and search assets.

`app/config.py` defines the settings consumed throughout the app. It supports environment-based configuration and recognizes the packaged Windows runtime location for its `.env` file and data paths. Use environment templates in `config/` as examples; actual secrets belong in deployment configuration, not source control.

### Request path

1. A browser or desktop webview requests an HTML page or `/api/...` endpoint.
2. Middleware assigns a request ID, enforces route availability and CSRF policy, records response timing/metrics, and applies security headers.
3. A router validates input and applies authentication/authorization dependencies.
4. The route calls a service for domain behavior and uses a database session where needed.
5. A response is returned as HTML, JSON, a file, or a generated report.

For the main application API, start with `app/routes/api.py`. It contains HTTP orchestration and calls the chat/session, knowledge, translation, hazard, policy, and reporting services. `app/routes/auth.py` owns authentication endpoints; `app/routes/readonly_listings.py` exposes the documented read-only listing API; `app/routes/sync.py` implements authenticated client/server sync operations.

## 4. Backend modules

### HTTP, models, and validation

- **`app/routes/`** maps external HTTP requests into application operations. Keep HTTP parsing, response status selection, and dependency declarations here; reusable domain behavior belongs in services.
- **`app/schemas.py`** contains Pydantic structures used to validate API input and shape API output.
- **`app/models.py`** defines persistent SQLAlchemy entities, including users, sessions/messages, reference entities, policies, knowledge records, and sync-related data.
- **`app/db/session.py`** owns the SQLAlchemy engine/session factory and request-scoped database dependency.
- **`app/auth.py`** supplies login/session helpers and dependencies such as current-user and admin checks.
- **`app/security.py`** supplies cross-cutting protections such as CSRF validation and security headers.
- **`app/observability.py`** centralizes logging configuration, request context, and process metrics.

### Conversation and workflow services

The conversational interface is coordinated by `app/services/chat_service.py` and state/session helpers in `chat_session.py` and `chat_persistence.py`. The workflow is split into smaller modules so that each step or domain operation can be maintained independently. Common families include:

- **Navigation and selection:** `chat_navigation_steps.py`, `chat_selection_steps.py`, `chat_options.py`, `chat_parsers.py`, and `conversational_selection.py`.
- **Hazard flow:** `chat_hazard_steps.py`, `chat_hazard_catalog.py`, `chat_hazard_generation.py`, `chat_hazard_creation.py`, `chat_custom_hazard_*.py`, `custom_hazard_*.py`, and hazard profile/matching helpers.
- **Mitigation flow:** `chat_mitigation_steps.py`, `chat_mitigation_creation.py`, and the `chat_mitigation_creation_*` modules for evaluation, evidence, implementation, policy, storage, system attributes, system inquiry, and workflow orchestration.
- **Formatting and persistence:** `chat_formatters.py`, `chat_json.py`, `message_renderer.py`, `chat_persistence.py`, and `chat_profile_rendering.py`.
- **Session state:** `chat_session.py` contains the active session coordination/store layer; database persistence is handled separately.

The user-facing sequence is coordinated through route calls into these services. When changing a workflow, trace both the route entry point and the relevant service step; response wording may also be defined in `app/templates/chat/` or prompts in `app/prompts/`.

### Knowledge, retrieval, and models

`app/services/knowledge_base.py` is the primary knowledge retrieval/indexing service. Supporting modules handle document ingestion and parsing, policy knowledge, sector prompts, source references, text normalization, language detection, coverage, and index bundles. Search-related data may be stored in SQL tables and FAISS indexes; the configured index paths are settings, and generated index files are runtime artifacts.

Model calls are made through an **Ollama-compatible hosted LLM server**. `app/llm.py` sends chat requests to the configured `OLLAMA_BASE_URL` using the Ollama chat API. `app/services/knowledge_base.py` sends embedding requests to the configured endpoint and model. The hosted server can run on another machine; it must be reachable from the application and provide the Ollama API endpoints expected by the code. A server with a different API requires an adapter.

Supporting model functionality is organized as follows:

- `app/services/grounding_models.py` and `app/grounding_servers/` support reranking and natural-language-inference checks.
- `app/services/*cache*.py` and translation/policy cache modules reduce repeated work and persist selected cache state.
- Prompt templates are stored in `app/prompts/`; prompt loading/database storage is handled by `prompt_loader.py` and `prompt_store.py`.

The hosted server URL, model names, and any required access configuration belong in runtime configuration. Do not put private access credentials in source files.

### Database and data loading

`app/db/session.py` chooses and configures the database connection. `app/models.py` describes ORM tables. The `app/db/migrations/` directory contains ordered SQL migrations; migration runners and database-specific helpers are in `app/db/migrations_runtime.py`, `versioned_migrations.py`, and `sqlite_migrations.py`. `schema.sql` is the baseline schema input for a fresh database.

Reference data is loaded explicitly rather than treating spreadsheets as runtime code:

- `app/seed/reference_data.py` loads reference records.
- `app/seed/sqlite_basic_data.py` prepares baseline SQLite client data.
- `app/seed/xlsx_readers.py` reads workbook sources.
- `app/seed_data.py` exposes seed orchestration used by setup/operations.
- `scripts/` contains explicit migration, seeding, and import utilities.

Inputs such as `mm.csv`, `hazards.xlsx`, `MM Target group.xlsx`, `sectoral_challenges.xlsx`, `additionalHazards.csv`, and `additionalHazardProfiles.csv` are source data for seeding/build packaging. Changing one may require reseeding a database or rebuilding a packaged installer. User databases, uploads, and generated indexes under `data/` should be backed up and handled according to the deployment, not overwritten with source files.

### Synchronization

The synchronization API is in `app/routes/sync.py`; reusable exchange, permissions, and payload logic are in `app/services/sync_service.py` and `sync_permissions.py`. The server validates a registered client token before accepting sync requests. Client and server retain their own databases; synchronization moves allowed application records through the API. Read [BACKEND_SYNC_DEPLOYMENT.md](BACKEND_SYNC_DEPLOYMENT.md) for provisioning and deployment operations.

### Reports and supporting capabilities

Services such as `report_export.py`, `coverage.py`, `hazard_ranking_service.py`, `hazard_salience.py`, `hazard_effect_size.py`, and `eurostat_service.py` implement reporting, statistical summaries, coverage, and hazard ranking behavior. Audit, rate limiting, retention cleanup, translations, and ingestion progress each have dedicated service modules. Look up the focused service before adding similar functionality to a route.

## 5. Browser interface

FastAPI serves the interface directly; there is no separate browser frontend build step. `app/templates/index.html` is the primary application shell, with login/signup pages in the same directory. JavaScript and CSS are served from `app/static/`.

- `app/static/js/app.js` is the main UI controller. Related modules handle auth, shared request/CSRF utilities, settings, icons, and session export.
- Other JavaScript modules implement feature areas such as policy context, policy summaries, methodology, and predictive-model visualizations.
- `app/static/css/` contains base styles and feature-specific styles. `responsive.css` handles responsive layout; `style.css` provides shared/legacy aggregation.
- `app/static/img/` contains visual assets. `mapdata/` and vendor directories contain supporting data and third-party browser assets.
- `app/templates/chat/` contains Markdown message/response templates used by the conversation renderer.

When changing visible behavior, check whether the relevant content is generated by JavaScript, returned by a route, or rendered from a chat template. The frontend calls the same FastAPI app; there is no separate API server for the UI.

## 6. Desktop and Windows packaging

`desktop/tauri/src-tauri/` contains the Rust launcher and Tauri configuration. Its process management code starts the bundled backend and grounding processes and opens the local app in a desktop window. `desktop/tauri/ui/index.html` is the small shell page used to satisfy the Tauri frontend build; it is not the application UI itself.

`packaging/python/` provides executable entry points for PyInstaller. `packaging/windows/pyinstaller/*.spec` defines the packaged Python service contents. Windows scripts under `packaging/windows/scripts/` coordinate service builds, launcher builds, payload assembly, and Inno Setup compilation. The main release entry point is `build-release.ps1`; the installer definition is `packaging/windows/DrTransition.iss`.

Build output is staged in `dist/` and `build/`. Those are generated directories. The release installer is the artifact to distribute for desktop deployment; end users do not need the source tree or Python/Rust build tools. See [WINDOWS_DESKTOP_INSTALLER.md](WINDOWS_DESKTOP_INSTALLER.md) for prerequisites, exact commands, output contents, and installer modes.

## 7. Operational scripts and configuration

Scripts are explicit tools, not automatically executed just because they exist:

- `scripts/apply_migrations.py` applies database migrations.
- `scripts/seed_database.ps1` orchestrates reference-data setup.
- `scripts/import_offline_kb.py` and `scripts/import_policy_chunks.py` support knowledge imports.
- `scripts/cleanup_retained_data.py` performs retention cleanup when scheduled or run by an operator.
- `scripts/start_grounding_services.ps1` and `stop_all_services.ps1` help manage local development services.
- `packaging/windows/scripts/` contains build and installer operations, not normal application request handling.

`config/client.env.example` and `config/server.env.example` describe deployment-specific settings. `.env.example` provides a root-level starting template. Local `.env` files can contain credentials and should remain private. Do not place production secrets in source control, build logs, or installer defaults.

## 8. Common change paths

| Change | Likely starting points |
|---|---|
| Add or modify an HTTP endpoint | `app/routes/`, then `app/schemas.py` and a service module as needed |
| Change login, session, CSRF, or permissions | `app/auth.py`, `app/security.py`, `app/routes/auth.py`, relevant middleware in `app/main.py` |
| Change a chat/workflow step | `app/routes/api.py`, `app/services/chat_service.py`, the matching `chat_*` service, and possibly `app/templates/chat/` or `app/prompts/` |
| Change persistent fields or schema | `app/models.py`, add a migration under `app/db/migrations/`, and update migration/seed behavior where needed |
| Change reference workbook/CSV data | Source workbook/CSV, matching reader/seed code under `app/seed/`, then reseed or rebuild relevant package data |
| Change UI behavior or layout | `app/static/js/`, `app/static/css/`, or `app/templates/` depending on how the UI is produced |
| Change retrieval/knowledge indexing | `app/services/knowledge_base.py` and adjacent ingestion/index modules, `app/seed/`, and source files under `kb/` |
| Change client/server synchronization | `app/routes/sync.py`, `app/services/sync_service.py`, permissions, and sync deployment docs |
| Change Windows desktop packaging | `desktop/tauri/`, `packaging/python/`, `packaging/windows/`, and `docs/WINDOWS_DESKTOP_INSTALLER.md` |
| Change runtime configuration | `app/config.py`, environment templates under `config/`, and the relevant deployment documentation |

For a schema change, consider both MySQL server and SQLite client migration paths. For a workflow or API change, check authorization and sync behavior if the affected records are shared. For a packaged desktop change, verify that the PyInstaller spec and payload assembly include every required runtime resource.

## 9. Build, test, and deployment references

Dependency metadata is in `pyproject.toml` and `uv.lock`. The README documents local development, server deployment, and the current Windows build commands. Windows source packaging is documented in [WINDOWS_DESKTOP_INSTALLER.md](WINDOWS_DESKTOP_INSTALLER.md). Central synchronization deployment is documented in [BACKEND_SYNC_DEPLOYMENT.md](BACKEND_SYNC_DEPLOYMENT.md) and [UBUNTU_SYNC_SERVER_AND_CLIENT_GUIDE.md](UBUNTU_SYNC_SERVER_AND_CLIENT_GUIDE.md).

Tests live under `tests/` and can help identify expected behavior, but test fixtures and caches are not runtime dependencies. Tests are intentionally not reproduced here; use the commands in the README and installer guide for the applicable release workflow.

## 10. Practical source-versus-runtime distinction

Keep source files and dependency definitions to rebuild the system. Deploy either the finished installer (desktop) or the application source/runtime dependencies (server), along with deliberate configuration and database provisioning. Do not treat these generated or local-only items as source requirements:

- `__pycache__/` and `.pyc` files: Python-generated bytecode cache.
- `.venv/`, `.uv-cache/`, and tool caches: local dependency/build caches.
- `build/`, `dist/`, Rust `target/`: generated build output (except when selecting the final installer artifact for release).
- `.env` and secret-bearing config: local/private deployment settings.
- `data/` databases, indexes, and uploads: deployment state that must be preserved/backed up, not used as disposable source.

