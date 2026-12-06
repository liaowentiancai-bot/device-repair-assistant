"""Controlled account provisioning and Demo manual import."""

import argparse
import getpass
import os
import sys
import warnings
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb
from pydantic import TypeAdapter, ValidationError

from database import check_schema, connect
from schemas import ManualCreate, Username
from security import hash_password


DEFAULT_MANUALS = Path(__file__).resolve().parent / "data" / "manuals.json"
ROLES = ("employee", "technician", "supervisor")
MANUAL_CONTENT_FIELDS = ("id", "title", "model", "version", "url", "alarms")


class AdminError(Exception):
    pass


def _username(value: str) -> str:
    return TypeAdapter(Username).validate_python(value)


def _read_password(variable: str | None) -> str:
    if variable is None:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                password = getpass.getpass("密码：")
                confirmation = getpass.getpass("确认密码：")
            except (EOFError, getpass.GetPassWarning) as exc:
                raise AdminError("当前终端无法隐式读取密码，请使用 --password-env") from exc
        if password != confirmation:
            raise AdminError("两次输入的密码不一致")
    else:
        password = os.environ.get(variable, "")
    if not 1 <= len(password) <= 128:
        raise AdminError("密码长度必须为 1–128 字符")
    return password


def create_user(database_url: str, username: str, display_name: str, role: str, password: str) -> str:
    username = _username(username)
    display_name = display_name.strip()
    if not 1 <= len(display_name) <= 100 or "\x00" in display_name:
        raise AdminError("显示名必须为 1–100 个有效字符")
    password_hash = hash_password(password)
    with connect(database_url) as connection:
        row = connection.execute(
            """INSERT INTO users (username, display_name, password_hash, role)
               VALUES (%s, %s, %s, %s)
               ON CONFLICT (username) DO NOTHING
               RETURNING id""",
            (username, display_name, password_hash, role),
        ).fetchone()
        if row is None:
            raise AdminError(f"用户名 {username} 已存在")
    return str(row["id"])


def update_user(
    database_url: str, username: str, *, role: str | None, is_active: bool | None,
) -> str:
    username = _username(username)
    if role is None and is_active is None:
        raise AdminError("至少指定 --role 或 --active")
    with connect(database_url) as connection:
        row = connection.execute(
            """UPDATE users
               SET role = COALESCE(%s, role), is_active = COALESCE(%s, is_active), updated_at = clock_timestamp()
               WHERE username = %s
               RETURNING id""",
            (role, is_active, username),
        ).fetchone()
        if row is None:
            raise AdminError(f"用户名 {username} 不存在")
    return str(row["id"])


def import_manuals(database_url: str, actor_username: str, source_path: Path) -> tuple[int, int, int]:
    actor_username = _username(actor_username)
    manuals = TypeAdapter(list[ManualCreate]).validate_json(source_path.read_bytes())
    if len({manual.id for manual in manuals}) != len(manuals):
        raise AdminError("手册源中存在重复 ID")

    created = 0
    published = 0
    unchanged = 0
    with connect(database_url) as connection:
        actor = connection.execute(
            "SELECT id, role, is_active FROM users WHERE username = %s FOR SHARE",
            (actor_username,),
        ).fetchone()
        if actor is None or actor["role"] != "supervisor" or not actor["is_active"]:
            raise AdminError("手册导入需要指定启用的主管账号")

        for manual in sorted(manuals, key=lambda item: item.id):
            content = manual.model_dump(mode="json")
            inserted = connection.execute(
                """INSERT INTO manuals (id, title, model, version, url, alarms, created_by_id, status)
                   VALUES (%(id)s, %(title)s, %(model)s, %(version)s, %(url)s, %(alarms)s, %(actor_id)s, 'published')
                   ON CONFLICT (id) DO NOTHING
                   RETURNING id""",
                {**content, "alarms": Jsonb(content["alarms"]), "actor_id": actor["id"]},
            ).fetchone()
            if inserted is not None:
                created += 1
                continue

            current = connection.execute(
                "SELECT id, title, model, version, url, alarms, status FROM manuals WHERE id = %s FOR UPDATE",
                (manual.id,),
            ).fetchone()
            if current is None:
                raise AdminError(f"无法核对手册 {manual.id}，请重试")
            current_manual = ManualCreate.model_validate({field: current[field] for field in MANUAL_CONTENT_FIELDS})
            if current_manual.model_dump(mode="json") != content:
                raise AdminError(f"手册 {manual.id} 已存在且内容不同，整批导入已回滚")
            if current["status"] == "draft":
                connection.execute(
                    "UPDATE manuals SET status = 'published', updated_at = clock_timestamp() WHERE id = %s",
                    (manual.id,),
                )
                published += 1
            else:
                unchanged += 1

    return created, published, unchanged


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="模块一运维命令")
    subparsers = parser.add_subparsers(dest="command", required=True)

    create = subparsers.add_parser("user-create", help="创建账号")
    create.add_argument("--username", required=True)
    create.add_argument("--display-name", required=True)
    create.add_argument("--role", choices=ROLES, required=True)
    create.add_argument("--password-env", help="存放初始密码的环境变量名称")

    update = subparsers.add_parser("user-update", help="停用、启用或更改账号角色")
    update.add_argument("--username", required=True)
    update.add_argument("--role", choices=ROLES)
    update.add_argument("--active", choices=("true", "false"))

    load = subparsers.add_parser("import-manuals", help="校验并发布手册目录")
    load.add_argument("--actor", required=True, help="启用的主管账号")
    load.add_argument("--source", type=Path, default=DEFAULT_MANUALS)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    database_url = os.environ.get("REPAIR_ADMIN_DATABASE_URL") or os.environ.get("REPAIR_DATABASE_URL")
    if not database_url:
        print("请设置 REPAIR_ADMIN_DATABASE_URL 或 REPAIR_DATABASE_URL", file=sys.stderr)
        return 1

    try:
        check_schema(database_url)
        if args.command == "user-create":
            password = _read_password(args.password_env)
            user_id = create_user(database_url, args.username, args.display_name, args.role, password)
            print(f"已创建账号 {user_id}")
        elif args.command == "user-update":
            is_active = None if args.active is None else args.active == "true"
            user_id = update_user(database_url, args.username, role=args.role, is_active=is_active)
            print(f"已更新账号 {user_id}")
        else:
            created, published, unchanged = import_manuals(database_url, args.actor, args.source)
            print(f"已导入并发布 {created} 份手册，发布 {published} 份已有草稿，保留 {unchanged} 份现有手册")
    except ValidationError as exc:
        for issue in exc.errors(include_input=False, include_url=False):
            location = ".".join(map(str, issue["loc"])) or "输入"
            print(f"{location}：{issue['msg']}", file=sys.stderr)
        return 1
    except (AdminError, RuntimeError, ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except psycopg.Error:
        print("数据库操作失败，请检查连接、结构版本和运维账号权限", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
