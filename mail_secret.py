"""Prints one value from a Hermes ``.env`` file: the command himalaya runs to sign in (#340).

    python -I mail_secret.py /path/to/.hermes/.env CEDRIC_MAIL_BRAD_EXAMPLE_COM_PASSWORD

``mail.py`` writes this command into ``~/.config/himalaya/config.toml`` as ``backend.auth.cmd``,
so the toml names the secret instead of holding it. It reads the file the way Hermes does
(python-dotenv, which Hermes's own Python has), else a plain ``KEY=value`` reader. It prints
nothing and exits 1 when the key isn't there, and never prints anything but the value.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional


def read(path, key: str) -> Optional[str]:
    path = Path(path)
    if not path.is_file():
        return None
    try:
        from dotenv import dotenv_values

        value = dotenv_values(path).get(key)
        return value if value else None
    except ImportError:
        pass
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        name, sep, value = line.partition("=")
        if sep and name.strip() == key:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            return value or None
    return None


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        sys.stderr.write("usage: mail_secret.py <.env path> <KEY>\n")
        return 2
    value = read(argv[1], argv[2])
    if value is None:
        sys.stderr.write(f"{argv[2]} isn't in {argv[1]}: add the inbox again in the Cedric app\n")
        return 1
    sys.stdout.write(value)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
