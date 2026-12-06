"""Read mounted Compose secrets and launch the selected container command."""

import os
import sys
from pathlib import Path
from urllib.parse import quote


SECRET_ROOT = Path("/run/secrets")


def read_secret(name: str) -> str:
    try:
        secret = (SECRET_ROOT / name).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise SystemExit(f"Could not read the mounted {name} secret.") from exc
    if not secret:
        raise SystemExit(f"The mounted {name} secret is empty.")
    return secret


def main() -> None:
    role = os.environ.pop("REPAIR_CONTAINER_DB_ROLE", "")
    if role == "owner":
        os.environ["PGPASSWORD"] = read_secret("owner_password")
        url = "postgresql://repair_owner@db:5432/repair"
        os.environ["REPAIR_MIGRATION_DATABASE_URL"] = url
        os.environ["REPAIR_ADMIN_DATABASE_URL"] = url
    elif role == "app":
        os.environ["PGPASSWORD"] = read_secret("app_password")
        os.environ["REPAIR_DATABASE_URL"] = "postgresql://repair_app@db:5432/repair"
        os.environ["REPAIR_JWT_SECRET"] = read_secret("jwt_secret")
        if os.environ.get("REPAIR_CONTAINER_REDIS") == "1":
            password = quote(read_secret("redis_password"), safe="")
            os.environ["REPAIR_REDIS_URL"] = f"redis://:{password}@redis:6379/0"
    else:
        raise SystemExit("REPAIR_CONTAINER_DB_ROLE must be owner or app.")

    if len(sys.argv) < 2:
        raise SystemExit("Container command is required.")
    os.execvp(sys.argv[1], sys.argv[1:])


if __name__ == "__main__":
    main()
