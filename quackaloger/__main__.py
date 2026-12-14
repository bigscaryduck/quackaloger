"""Entry point: ``python -m quackaloger`` or ``quackaloger`` starts the web server."""

from __future__ import annotations


def main() -> None:
    import uvicorn

    from quackaloger.config import get_settings

    settings = get_settings()
    uvicorn.run(
        "quackaloger.web.app:create_app",
        factory=True,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        proxy_headers=True,
    )


if __name__ == "__main__":
    main()
