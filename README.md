# Videx

A personal video catalog: a desktop collector identifies local video files by fingerprint, and a server keeps the catalog, served to the collector over a JSON API and to the browser as HTML pages.

## Documentation

- [Design](docs/DESIGN.md): agreed product behavior; takes precedence over the other documents.
- [Database schema](docs/SCHEMA.md)
- [API contracts](docs/API.md)
- [Deployment notes](docs/DEPLOYMENT.md)

## Repository layout

One [uv workspace](https://docs.astral.sh/uv/concepts/projects/workspaces/) with three packages and a single lockfile:

| Path | Package | Contents |
|---|---|---|
| `packages/contracts` | `videx-contracts` | Pydantic request/response models, enums, error codes, identity-tag parsing. Depends only on Pydantic. |
| `packages/server` | `videx-server` | FastAPI JSON API, browser catalog (Jinja + HTMX), services, SQLAlchemy models, Alembic migrations, receipts, preview tokens, naming. |
| `packages/collector` | `videx-collector` | PySide6 desktop app: hashing, media inspection, API client, rename flow, credential storage. |
| `fixtures/` | — | Language-neutral JSON test cases (canonicalization digests, contract examples, filename parsing) shared by all packages. |

Import boundaries are enforced by `lint-imports`: contracts imports neither application, and the server and collector never import each other. Database models stay inside the server.

## Development

Requires [uv](https://docs.astral.sh/uv/) and Python 3.15.

```sh
uv sync                # create .venv with all three packages and dev tools
uv run ruff check
uv run ruff format --check
uv run pyrefly check
uv run lint-imports
uv run pytest
```

Run the applications with `uv run videx-server` and `uv run videx-collector`.
