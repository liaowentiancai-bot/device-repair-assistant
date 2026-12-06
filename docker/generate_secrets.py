"""Create missing Compose secret files without printing or replacing their values."""

import argparse
import os
from pathlib import Path
from secrets import token_urlsafe


DEFAULT_DIR = Path(__file__).resolve().parents[1] / ".runtime" / "compose-secrets"
SECRET_NAMES = ("postgres_password", "owner_password", "app_password", "jwt_secret", "redis_password")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--directory", type=Path, default=Path(os.environ.get("REPAIR_SECRET_DIR", DEFAULT_DIR)),
        help="directory for the Compose secret files",
    )
    directory = parser.parse_args().directory
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix" and directory.stat().st_mode & 0o077:
        raise SystemExit("Secret directory must only be accessible to its owner (chmod 700).")

    created = 0
    for name in SECRET_NAMES:
        path = directory / name
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o444)
        except FileExistsError:
            continue
        with os.fdopen(fd, "w", encoding="ascii", newline="\n") as file:
            file.write(token_urlsafe(48) + "\n")
        if os.name == "posix":
            # Compose mounts each file into only the services that need it.
            path.chmod(0o444)
        created += 1
    print(f"Created {created} Compose secret files in {directory}. Existing files were preserved.")


if __name__ == "__main__":
    main()
