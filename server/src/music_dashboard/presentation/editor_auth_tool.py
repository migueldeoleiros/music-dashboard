"""Host-side setup/rotation of the editor passphrase (runs in the server image, not the API).

    python -m music_dashboard.presentation.editor_auth_tool {setup|rotate} --dir DIR [--chown U:G]

Prompts twice without echo, stores an Argon2id hash and an independent random signing key in DIR
(atomic replace, mode 0400). The passphrase is never accepted as an argument or environment value
and is never printed.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import os
import secrets
import sys
from pathlib import Path

from argon2 import PasswordHasher

from music_dashboard.editor_auth import HASH_FILE, KEY_FILE, MAX_PASSPHRASE_CHARS

MIN_PASSPHRASE_CHARS = 12


def _write_atomic(path: Path, data: bytes, owner: tuple[int, int] | None) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o400)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        if owner is not None:
            os.chown(tmp, *owner)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def store(directory: Path, passphrase: str, owner: tuple[int, int] | None = None) -> None:
    if not MIN_PASSPHRASE_CHARS <= len(passphrase) <= MAX_PASSPHRASE_CHARS:
        raise ValueError(
            f"Passphrase must be {MIN_PASSPHRASE_CHARS}-{MAX_PASSPHRASE_CHARS} characters"
        )
    key = base64.b64encode(secrets.token_bytes(32))
    _write_atomic(directory / KEY_FILE, key + b"\n", owner)
    # Hash last: it is what the API treats as the active credential.
    _write_atomic(directory / HASH_FILE, PasswordHasher().hash(passphrase).encode() + b"\n", owner)
    if owner is not None:
        os.chown(directory, *owner)
        directory.chmod(0o500)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("mode", choices=["setup", "rotate"])
    parser.add_argument("--dir", required=True, type=Path)
    parser.add_argument("--chown", help="UID:GID that the API runs as")
    args = parser.parse_args(argv)
    exists = (args.dir / HASH_FILE).exists()
    if args.mode == "setup" and exists:
        print("Already configured; use rotate to replace the passphrase.", file=sys.stderr)
        return 1
    if args.mode == "rotate" and not exists:
        print("Not configured; use setup first.", file=sys.stderr)
        return 1
    owner = tuple(int(part) for part in args.chown.split(":")) if args.chown else None
    first = getpass.getpass("Editor passphrase: ")
    if getpass.getpass("Confirm editor passphrase: ") != first:
        print("Passphrases differ; nothing changed.", file=sys.stderr)
        return 1
    try:
        store(args.dir, first, owner)  # type: ignore[arg-type]
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print("Editor passphrase stored. Restart the API to load it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
