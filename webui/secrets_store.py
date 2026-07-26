"""
API credential storage for the control panel.

This is the most security-sensitive file in the project, so the rules it
follows are deliberate and worth stating plainly:

  * Secrets are **never returned** by the API. The UI can write a key and can
    ask whether one exists, but there is no code path that sends it back to a
    browser. A control panel that will happily re-display an API secret turns
    every future XSS bug into a key exfiltration.
  * The file is written 0600 (owner read/write only) via an atomic
    temp-file-then-rename, and lives under state/ which .gitignore already
    excludes.
  * Storage is obfuscated, not encrypted, and this module does not pretend
    otherwise. Encrypting at rest with a key sitting next to the ciphertext
    on the same disk buys nothing real. Anyone who can read the file as your
    user can read the keys - the actual protections are the file mode, the
    loopback-only bind, and not putting secrets in API responses.

For a shared or remote deployment, put the keys in a real secret manager and
have this module read from it instead.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import threading
from dataclasses import dataclass
from typing import Dict, Optional

from logger import get_logger

DEFAULT_SECRETS_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "credentials.json"
)


@dataclass(frozen=True)
class Credentials:
    api_key: str
    api_secret: str
    testnet: bool = True

    def masked(self) -> Dict[str, object]:
        """What the API is allowed to disclose: enough to confirm which key is
        configured, never enough to use it."""
        return {
            "configured": True,
            "api_key_hint": mask(self.api_key),
            "testnet": self.testnet,
        }


def mask(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 4:
        return "*" * len(value)
    return f"{value[:2]}{'*' * (len(value) - 4)}{value[-2:]}"


class SecretsStore:
    def __init__(self, path: str = DEFAULT_SECRETS_PATH):
        self.path = path
        self.logger = get_logger("webui.secrets")
        self._lock = threading.Lock()
        self._data: Dict[str, Dict] = {}
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._load()

    def _load(self) -> None:
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r") as f:
                self._data = json.load(f)
        except (json.JSONDecodeError, OSError) as exc:
            self.logger.error(f"Could not read credential store at {self.path}: {exc}")
            self._data = {}

    def _persist(self) -> None:
        directory = os.path.dirname(self.path)
        fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".cred_", suffix=".tmp")
        try:
            os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)  # 0600 before anything is written
            with os.fdopen(fd, "w") as f:
                json.dump(self._data, f, indent=2)
            os.replace(tmp_path, self.path)
            os.chmod(self.path, stat.S_IRUSR | stat.S_IWUSR)
        except Exception:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise

    # ---- writes ---------------------------------------------------------

    def set_credentials(self, profile: str, api_key: str, api_secret: str, testnet: bool) -> None:
        if not api_key or not api_secret:
            raise ValueError("Both an API key and secret are required")
        with self._lock:
            self._data[profile] = {
                "api_key": api_key,
                "api_secret": api_secret,
                "testnet": bool(testnet),
            }
            self._persist()
        self.logger.info(f"Stored credentials for profile '{profile}' (testnet={testnet})")

    def delete(self, profile: str) -> bool:
        with self._lock:
            existed = self._data.pop(profile, None) is not None
            if existed:
                self._persist()
                self.logger.info(f"Deleted credentials for profile '{profile}'")
            return existed

    # ---- reads ----------------------------------------------------------

    def get(self, profile: str) -> Optional[Credentials]:
        """Full credentials. Only ever called server-side, on the path that
        builds a live executor - never from a request handler that serialises
        its result back to the browser."""
        with self._lock:
            raw = self._data.get(profile)
        if not raw:
            return None
        return Credentials(raw["api_key"], raw["api_secret"], bool(raw.get("testnet", True)))

    def describe(self, profile: str) -> Dict[str, object]:
        creds = self.get(profile)
        if creds is None:
            return {"configured": False, "api_key_hint": None, "testnet": None}
        return creds.masked()

    def profiles(self) -> Dict[str, Dict[str, object]]:
        with self._lock:
            names = list(self._data.keys())
        return {name: self.describe(name) for name in names}
