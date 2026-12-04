"""Constants of the allskyhub integration (roadmap R3)."""

from __future__ import annotations

from datetime import timedelta

DOMAIN = "allskyhub"
DEFAULT_HUB = "https://allskyhub.org"
CONF_HUB = "hub"
CONF_KEY = "key"

# The camera sends a status about once a minute.
SCAN_INTERVAL = timedelta(seconds=60)
# Keogram and star trails change once a night.
PRODUCT_REFRESH = timedelta(minutes=10)
