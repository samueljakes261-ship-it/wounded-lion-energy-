"""Decrypt a GrandPasha `payload` with the captured WASM decryptor.

The call is the one already shown to work: base64-decode `payload`,
`wasm_alloc`, copy the bytes, `wasm_decrypt(ptr, len)`, read the UTF-8
result when the return code is 0. `timestamp` is not an argument.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

_DIR = Path(__file__).resolve().parent
_CLI = _DIR / "decrypt_cli.js"
_TIMEOUT_SECONDS = 20


class DecryptError(Exception):
    """The body was not a decryptable GrandPasha payload."""


class GrandpashaDecryptor:
    def decrypt(self, payload: str) -> str:
        if not isinstance(payload, str) or not payload.strip():
            raise DecryptError("empty payload")
        try:
            completed = subprocess.run(
                ["node", str(_CLI)],
                input=payload.strip(),
                capture_output=True,
                text=True,
                cwd=str(_DIR),
                timeout=_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DecryptError(type(exc).__name__) from exc
        if completed.returncode != 0 or not completed.stdout:
            detail = (completed.stderr or "").strip().splitlines()
            reason = detail[-1] if detail else f"exit {completed.returncode}"
            raise DecryptError(reason[:160])
        return completed.stdout
