"""Take secrets out of URLs before an error message is kept or shown.

Planetary Computer hands out signed download URLs, and GDAL quotes the whole URL
when a read fails. That message ends up in a run's receipts, so the signature has
to go before it is recorded. Stdlib only: the web process imports this.
"""
from __future__ import annotations

import re

# scheme://host/path, then a query string and/or fragment that gets dropped
_URL = re.compile(r"""(https?://[^\s?#'"<>]+)(?:[?#][^\s'"<>]*)""", re.IGNORECASE)
# a signature parameter outside a plain URL (percent-encoded, or a bare query)
_SIGNATURE = re.compile(
    r"""(?:\?|&|%3F|%26|(?<![A-Za-z]))(?:sig|signature|x-amz-signature)(?:=|%3D)[^&\s'"<>]+""",
    re.IGNORECASE)


def redact_urls(text) -> str:
    """`text` with every URL's query string removed, and any stray signature."""
    out = _URL.sub(r"\1", str(text))
    return _SIGNATURE.sub("", out)
