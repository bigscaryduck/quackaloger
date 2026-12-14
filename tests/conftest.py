from __future__ import annotations

import pytest

from tests.audio import make_mp3  # noqa: F401  (re-exported for tests)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Fresh config dir + database + a /data-like tree with downloads and media."""
    cfg = tmp_path / "config"
    data = tmp_path / "data"
    (data / "downloads" / "audiobooks").mkdir(parents=True)
    (data / "media").mkdir(parents=True)
    monkeypatch.setenv("QUACK_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("QUACK_BROWSE_ROOTS", str(data))
    monkeypatch.setenv("QUACK_BACKGROUND", "0")
    from quackaloger import config, db

    config.get_settings.cache_clear()
    db.reset_engine()
    db.migrate()
    from quackaloger.core import prefs
    from quackaloger.db import session_scope

    with session_scope() as s:
        prefs.set_many(s, {"settle_seconds": 0})
    yield {"data": data, "downloads": data / "downloads" / "audiobooks", "media": data / "media", "config": cfg}
    db.reset_engine()
    config.get_settings.cache_clear()


@pytest.fixture()
def no_network(monkeypatch):
    """Providers return nothing unless a test installs fakes."""
    from quackaloger.verticals.audiobooks import providers

    monkeypatch.setattr(providers.AudibleProvider, "search", lambda self, **kw: [])
    monkeypatch.setattr(providers.AudibleProvider, "get", lambda self, asin: None)
    monkeypatch.setattr(providers.AudnexusProvider, "get", lambda self, asin: None)
