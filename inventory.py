import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from psycopg import Connection
from psycopg.types.json import Jsonb

from catalog import AlarmEntry, AlarmMatch, Catalog, Manual, Source, normalize_code
from errors import ApiError
from retrieval import resolve


logger = logging.getLogger(__name__)

DEVICE_ACTIONS = {
    "take_out_of_service": ({"operational"}, "out_of_service"),
    "restore": ({"out_of_service"}, "operational"),
    "retire": ({"operational", "out_of_service"}, "retired"),
}
MANUAL_ACTIONS = {
    "publish": ({"draft"}, "published"),
    "archive": ({"draft", "published"}, "archived"),
}
ORDER_DEVICE_STATES = {
    "submitted": "fault_reported",
    "assigned": "fault_reported",
    "in_progress": "under_maintenance",
    "resolved": "under_maintenance",
}

Row = dict[str, Any]
Database = Connection[Row]


def _timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _device(row: Row) -> Row:
    return {
        "id": str(row["id"]),
        "asset_code": row["asset_code"],
        "name": row["name"],
        "model": row["model"],
        "location": row["location"],
        "status": row["status"],
        "version": row["version"],
        "created_at": _timestamp(row["created_at"]),
        "updated_at": _timestamp(row["updated_at"]),
    }


def _manual(row: Row) -> Row:
    return {
        "id": row["id"],
        "title": row["title"],
        "model": row["model"],
        "version": row["version"],
        "url": row["url"],
        "status": row["status"],
        "created_at": _timestamp(row["created_at"]),
        "updated_at": _timestamp(row["updated_at"]),
    }


def list_devices(
    connection: Database, actor: Mapping[str, Any], filters: Mapping[str, Any],
    page: int, page_size: int,
) -> Row:
    params = {
        "supervisor": actor["role"] == "supervisor",
        "status": filters.get("status"),
        "model": filters.get("model"),
        "asset_code": filters.get("asset_code"),
    }
    where = """
        WHERE (%(supervisor)s OR status <> 'retired')
          AND (%(status)s::text IS NULL OR status = %(status)s)
          AND (%(model)s::text IS NULL OR model = %(model)s)
          AND (%(asset_code)s::text IS NULL OR asset_code = %(asset_code)s)
    """
    total = connection.execute("SELECT count(*) AS total FROM devices " + where, params).fetchone()["total"]
    rows = connection.execute(
        "SELECT * FROM devices " + where + " ORDER BY id DESC LIMIT %(limit)s OFFSET %(offset)s",
        {**params, "limit": page_size, "offset": (page - 1) * page_size},
    ).fetchall()
    return {"items": [_device(row) for row in rows], "page": page, "page_size": page_size, "total": total}


def _find_device(
    connection: Database, actor: Mapping[str, Any], device_id: str, *, for_update: bool = False,
) -> Row:
    lock = " FOR UPDATE" if for_update else ""
    row = connection.execute(
        "SELECT * FROM devices WHERE id = %s AND (%s OR status <> 'retired')" + lock,
        (int(device_id), actor["role"] == "supervisor"),
    ).fetchone()
    if row is None:
        raise ApiError(404, "not_found", "未找到设备")
    return row


def get_device(connection: Database, actor: Mapping[str, Any], device_id: str) -> Row:
    return _device(_find_device(connection, actor, device_id))


def create_device(connection: Database, actor: Mapping[str, Any], payload: Row) -> Row:
    row = connection.execute(
        """INSERT INTO devices (asset_code, name, model, location)
           VALUES (%(asset_code)s, %(name)s, %(model)s, %(location)s)
           ON CONFLICT (asset_code) DO NOTHING
           RETURNING *""",
        payload,
    ).fetchone()
    if row is None:
        raise ApiError(409, "asset_code_conflict", "资产编号已存在")
    return _device(row)


def _check_device_version(row: Row, expected_version: int) -> None:
    if row["version"] != expected_version:
        raise ApiError(409, "version_conflict", "设备版本已变化")


def update_device(connection: Database, actor: Mapping[str, Any], device_id: str, payload: Row) -> Row:
    current = _find_device(connection, actor, device_id, for_update=True)
    _check_device_version(current, payload["expected_version"])
    if current["status"] == "retired":
        raise ApiError(409, "device_retired", "设备已退役")
    name = payload.get("name", current["name"])
    location = payload.get("location", current["location"])
    if (name, location) == (current["name"], current["location"]):
        return _device(current)
    row = connection.execute(
        """UPDATE devices
           SET name = %s, location = %s, version = version + 1, updated_at = clock_timestamp()
           WHERE id = %s
           RETURNING *""",
        (name, location, current["id"]),
    ).fetchone()
    return _device(row)


def transition_device(connection: Database, actor: Mapping[str, Any], device_id: str, payload: Row) -> Row:
    current = _find_device(connection, actor, device_id, for_update=True)
    order = connection.execute(
        """SELECT status FROM work_orders
           WHERE device_id = %s AND status IN ('submitted', 'assigned', 'in_progress', 'resolved')""",
        (current["id"],),
    ).fetchone()
    status = current["status"]
    order_status = None if order is None else order["status"]
    valid_device_states = (
        {"operational", "out_of_service", "retired"}
        if order_status is None
        else {ORDER_DEVICE_STATES[order_status]}
    )
    if status not in valid_device_states:
        logger.error("Device %s status %s disagrees with active order status %s", device_id, status, order_status)
        raise ApiError(500, "internal_error", "服务内部错误")
    if order is not None:
        raise ApiError(409, "active_work_order_exists", "该设备已有活动工单")
    _check_device_version(current, payload["expected_version"])
    allowed, target = DEVICE_ACTIONS[payload["action"]]
    if status not in allowed:
        raise ApiError(409, "invalid_transition", "当前设备状态不允许执行该动作")
    row = connection.execute(
        """UPDATE devices
           SET status = %s, version = version + 1, updated_at = clock_timestamp()
           WHERE id = %s
           RETURNING *""",
        (target, current["id"]),
    ).fetchone()
    return _device(row)


def list_manuals(
    connection: Database, actor: Mapping[str, Any], filters: Mapping[str, Any],
    page: int, page_size: int,
) -> Row:
    params = {
        "supervisor": actor["role"] == "supervisor",
        "status": filters.get("status"),
        "model": filters.get("model"),
        "version": filters.get("version"),
    }
    where = """
        WHERE (%(supervisor)s OR status = 'published')
          AND (%(status)s::text IS NULL OR status = %(status)s)
          AND (%(model)s::text IS NULL OR model = %(model)s)
          AND (%(version)s::text IS NULL OR version = %(version)s)
    """
    total = connection.execute("SELECT count(*) AS total FROM manuals " + where, params).fetchone()["total"]
    rows = connection.execute(
        'SELECT id, title, model, version, url, status, created_at, updated_at FROM manuals ' + where
        + ' ORDER BY id COLLATE "C" ASC LIMIT %(limit)s OFFSET %(offset)s',
        {**params, "limit": page_size, "offset": (page - 1) * page_size},
    ).fetchall()
    return {"items": [_manual(row) for row in rows], "page": page, "page_size": page_size, "total": total}


def _find_manual(connection: Database, manual_id: str, *, show_unpublished: bool = False, lock: str = "") -> Row:
    row = connection.execute(
        "SELECT * FROM manuals WHERE id = %s AND (%s OR status = 'published')" + lock,
        (manual_id, show_unpublished),
    ).fetchone()
    if row is None:
        raise ApiError(404, "not_found", "未找到手册")
    return row


def get_manual(connection: Database, actor: Mapping[str, Any], manual_id: str) -> Row:
    row = _find_manual(connection, manual_id, show_unpublished=actor["role"] == "supervisor")
    return {**_manual(row), "alarms": [AlarmEntry.model_validate(entry).model_dump() for entry in row["alarms"]]}


def create_manual(connection: Database, actor: Mapping[str, Any], payload: Row) -> Row:
    row = connection.execute(
        """INSERT INTO manuals (id, title, model, version, url, alarms, created_by_id)
           VALUES (%(id)s, %(title)s, %(model)s, %(version)s, %(url)s, %(alarms)s, %(created_by_id)s)
           ON CONFLICT (id) DO NOTHING
           RETURNING id, title, model, version, url, status, created_at, updated_at""",
        {**payload, "alarms": Jsonb(payload["alarms"]), "created_by_id": int(actor["id"])},
    ).fetchone()
    if row is None:
        raise ApiError(409, "manual_id_conflict", "手册 ID 已存在")
    return _manual(row)


def transition_manual(connection: Database, actor: Mapping[str, Any], manual_id: str, payload: Row) -> Row:
    current = _find_manual(
        connection, manual_id, show_unpublished=actor["role"] == "supervisor", lock=" FOR UPDATE",
    )
    if current["status"] != payload["expected_status"]:
        raise ApiError(409, "version_conflict", "手册状态已变化")
    allowed, target = MANUAL_ACTIONS[payload["action"]]
    if current["status"] not in allowed:
        raise ApiError(409, "invalid_transition", "当前手册状态不允许执行该动作")
    row = connection.execute(
        """UPDATE manuals
           SET status = %s, updated_at = clock_timestamp()
           WHERE id = %s
           RETURNING id, title, model, version, url, status, created_at, updated_at""",
        (target, manual_id),
    ).fetchone()
    return _manual(row)


def _catalog(rows: list[Row]) -> Catalog:
    manuals = {row["id"]: Manual.model_validate(row) for row in rows}
    alarms = {}
    for manual_id, manual in manuals.items():
        entries = {}
        for entry in manual.alarms:
            code = normalize_code(entry.code)
            if code in entries:
                logger.error("Manual %s contains duplicate registered alarm code %s", manual_id, code)
                raise ApiError(500, "internal_error", "服务内部错误")
            url = entry.reference_url or urlsplit(manual.url)._replace(
                fragment=f"page={entry.pdf_page or entry.page}"
            ).geturl()
            source = Source(
                title=manual.title, model=manual.model, version=manual.version,
                page=entry.page, url=url, excerpt=entry.excerpt,
            )
            entries[code] = AlarmMatch(
                code=code, summary=entry.summary, keywords=entry.keywords, excerpt=entry.excerpt, source=source,
            )
        alarms[manual_id] = entries
    return Catalog(manuals, alarms)


def get_published_alarm(
    connection: Database, manual_id: str, alarm_code: str, *, for_share: bool = False, model: str | None = None,
) -> AlarmMatch:
    row = _find_manual(connection, manual_id, lock=" FOR SHARE" if for_share else "")
    if model is not None and row["model"] != model:
        raise ApiError(422, "manual_model_mismatch", "手册型号与设备不匹配")
    alarm = _catalog([row]).exact(manual_id, alarm_code)
    if alarm is None:
        raise ApiError(404, "alarm_not_found", "所选手册没有这个报警码")
    return alarm


def published_catalog(connection: Database) -> Catalog:
    rows = connection.execute(
        "SELECT id, title, model, version, url, alarms FROM manuals WHERE status = 'published' "
        'ORDER BY id COLLATE "C"',
    ).fetchall()
    return _catalog(rows)


def search_manual(connection: Database, payload: Row) -> Row:
    manual_id = payload["manual_id"]
    alarm_code = payload.get("alarm_code")
    if alarm_code is not None:
        row = _find_manual(connection, manual_id)
        alarm = _catalog([row]).exact(manual_id, alarm_code)
        matches = [] if alarm is None else [alarm.model_dump()]
        return {"mode": "exact", "matches": matches}

    # Cross-manual alarm detection skips unpublished manuals, which are outside the search scope.
    catalog = published_catalog(connection)
    if manual_id not in catalog.manuals:
        raise ApiError(404, "not_found", "未找到手册")
    description = payload["description"]
    if not urlsplit(catalog.manuals[manual_id].url).scheme:
        matches = resolve(catalog, manual_id, description).matches
    else:
        matches = catalog.describe(manual_id, description)
    return {"mode": "description", "matches": [match.model_dump() for match in matches]}


def draft_work_order(connection: Database, payload: Row) -> Row:
    entry = get_published_alarm(connection, payload["manual_id"], payload["alarm_code"])
    return draft_from_alarm(entry, payload["manual_id"], payload["observation"])


def draft_from_alarm(entry: AlarmMatch, manual_id: str, observation: str) -> Row:
    source = entry.source
    title = f"{source.model} 报警 {entry.code}"
    introduction = f"现场现象：{observation}\n手册摘要："
    reference = (
        f"\n参考资料：{source.title}（{source.version}），第 {source.page} 页。\n"
        "实际故障原因待维修人员核实。"
    )
    available = 2000 - len(introduction) - len(reference)
    description = f"{introduction}{entry.summary[:available]}{reference}"
    return {
        "manual_id": manual_id,
        "alarm_code": entry.code,
        "observation": observation,
        "title": title,
        "description": description,
        "generation": "template",
        "source": source.model_dump(),
    }
