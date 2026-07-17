"""Ponto de entrada: sobe o serviço com um comando (`python -m llmops`)."""
from __future__ import annotations

from .app import create_app
from .config import get_settings


def main() -> None:
    import uvicorn

    settings = get_settings()
    app = create_app(settings)
    # log_config=None: mantém o log JSON que configuramos em configure_logging.
    uvicorn.run(app, host=settings.host, port=settings.port, log_config=None)


if __name__ == "__main__":
    main()
