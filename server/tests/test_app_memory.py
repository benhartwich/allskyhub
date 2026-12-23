"""An app that is done with goes from memory (app.py healthz)."""

from __future__ import annotations

import gc
import weakref

from allskyhub_server.app import create_app
from allskyhub_server.settings import Settings


def test_nothing_keeps_a_finished_app(settings: Settings) -> None:
    """Each kept app is some 6 MB; after 900 tests one garbage collection stopped the
    loop for 17 s, and tests that wait for a camera failed on slow machines."""
    app = weakref.ref(create_app(settings))
    gc.collect()
    assert app() is None
