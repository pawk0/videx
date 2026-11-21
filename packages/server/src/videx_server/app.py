"""Application factory and command-line entry point."""

from fastapi import FastAPI

from videx_contracts import API_PREFIX


def create_app() -> FastAPI:
    return FastAPI(title="Videx", openapi_url=f"{API_PREFIX}/openapi.json")


def main() -> None:
    import uvicorn

    uvicorn.run("videx_server.app:create_app", factory=True)
