"""Read an OnWin ingest body, including one the proxy would otherwise reject.

The nginx in front of the API refuses a plain JSON body over 1 MB.
A full prematch catalogue is larger than that. The same bytes gzip to
a few kilobytes, which the proxy allows. The endpoint reads the raw
body so gzip is decoded before the snapshot parser sees it.
"""

from __future__ import annotations

import gzip
import json


class IngestBodyError(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def decode_ingest_body(raw: bytes, content_encoding: str = "") -> dict:
    data = raw or b""
    if "gzip" in (content_encoding or "").lower():
        try:
            data = gzip.decompress(data)
        except Exception as exc:
            raise IngestBodyError("gzip body could not be read") from exc
    try:
        body = json.loads(data.decode("utf-8"))
    except Exception as exc:
        raise IngestBodyError("body is not json") from exc
    if not isinstance(body, dict):
        raise IngestBodyError("body must be an object")
    return body
