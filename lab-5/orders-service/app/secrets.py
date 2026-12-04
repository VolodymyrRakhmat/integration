"""Docker secrets are mounted as files under /run/secrets/."""

import os
from pathlib import Path

# Overridable only for the location of the directory (e.g. local tests),
# never for the secret value itself.
SECRETS_DIR = Path(os.getenv("SECRETS_DIR", "/run/secrets"))


def read_secret(name: str) -> str:
    """Read a secret file and strip trailing whitespace.

    Fails fast with an explicit error when the secret is not mounted.
    """
    path = SECRETS_DIR / name
    try:
        return path.read_text().strip()
    except OSError as exc:
        raise RuntimeError(
            f"Secret '{name}' is not mounted at {path}; refusing to start."
        ) from exc
