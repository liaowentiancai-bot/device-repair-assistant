import logging
from datetime import UTC, datetime

from psycopg import Connection, errors, sql
from psycopg.types.json import Jsonb

from errors import ApiError
from inventory import get_published_alarm


logger = logging.getLogger(__name__)

_DEVICE_STATUS_BY_ACTIVE_ORDER = {
    "submitted": "fault_reported",
    "assigned": "fault_reported",
    "in_progress": "under_maintenance",
    "resolved": "under_maintenance",
}
_IDLE_DEVICE_STATUSES = {"operational", "out_of_service", "retired"}
_ACTIVE_ORDER_FILTER = sql.SQL("status IN ('submitted', 'assigned', 'in_progress', 'resolved')")
_TERMINAL_DEVICE_STATUSES = {"closed": "operational", "cancelled": "out_of_service"}
_ROLE_ACTIONS = {
    "employee": {"cancel"},
    "technician": {"start", "resolve"},
    "supervisor": {"assign", "reassign", "reject_resolution", "close", "cancel"},
}
_NEXT_STATUS = {
    "assign": {"submitted": "assigned"},
    "reassign": {"assigned": "assigned", "in_progress": "in_progress"},
    "start": {"assigned": "in_progress"},
    "resolve": {"in_progress": "resolved"},
    "reject_resolution": {"resolved": "in_progress"},
    "close": {"resolved": "closed"},
    "cancel": {"submitted": "cancelled", "assigned": "cancelled"},
}


def require_create(actor: dict) -> None:
    if actor["role"] not in {"employee", "supervisor"}:
        raise ApiError(403, "forbidden", "当前角色不能创建工单")


def require_transition(actor: dict, action: str) -> None:
    if action not in _ROLE_ACTIONS.get(actor["role"], ()):
        raise ApiError(403, "forbidden", "当前角色不能执行该工单动作")


def _scope(actor: dict) -> tuple[sql.SQL, tuple]:
    if actor["role"] == "supervisor":
        return sql.SQL("TRUE"), ()
    if actor["role"] == "employee":
        return sql.SQL("reporter_id = %s"), (actor["id"],)
    if actor["role"] == "technician":
        return sql.SQL("assignee_id = %s"), (actor["id"],)
    raise ApiError(403, "forbidden", "当前角色不能读取工单")


def _not_found() -> ApiError:
    return ApiError(404, "not_found", "资源不存在")


def _optional_id(value: int | None) -> str | None:
    return str(value) if value is not None else None


def _utc_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _order_response(order: dict) -> dict:
    return {
        "id": str(order["id"]),
        "device_id": str(order["device_id"]),
        "reporter_id": str(order["reporter_id"]),
        "assignee_id": _optional_id(order["assignee_id"]),
        "manual_id": order["manual_id"],
        "alarm_code": order["alarm_code"],
        "title": order["title"],
        "observation": order["observation"],
        "description": order["description"],
        "status": order["status"],
        "version": order["version"],
        "source": order["source_snapshot"],
        "created_at": _utc_timestamp(order["created_at"]),
        "updated_at": _utc_timestamp(order["updated_at"]),
        "ended_at": _utc_timestamp(order["ended_at"]) if order["ended_at"] is not None else None,
    }


def _log_response(event: dict) -> dict:
    return {
        "id": str(event["id"]),
        "work_order_id": str(event["work_order_id"]),
        "order_version": event["order_version"],
        "actor_id": str(event["actor_id"]),
        "action": event["action"],
        "from_status": event["from_status"],
        "to_status": event["to_status"],
        "from_assignee_id": _optional_id(event["from_assignee_id"]),
        "to_assignee_id": _optional_id(event["to_assignee_id"]),
        "note": event["note"],
        "created_at": _utc_timestamp(event["created_at"]),
    }


def list_orders(
    conn: Connection,
    actor: dict,
    *,
    page: int,
    page_size: int,
    status: str | None = None,
    device_id: str | None = None,
    reporter_id: str | None = None,
    assignee_id: str | None = None,
    created_from: datetime | None = None,
    created_before: datetime | None = None,
) -> dict:
    if actor["role"] != "supervisor" and (reporter_id is not None or assignee_id is not None):
        raise ApiError(403, "forbidden", "当前角色不能按报修人或维修员筛选工单")

    scope, scope_params = _scope(actor)
    conditions = [scope]
    params = list(scope_params)
    for condition, value in (
        ("status = %s", status),
        ("device_id = %s", int(device_id) if device_id is not None else None),
        ("reporter_id = %s", int(reporter_id) if reporter_id is not None else None),
        ("assignee_id = %s", int(assignee_id) if assignee_id is not None else None),
        ("created_at >= %s", created_from),
        ("created_at < %s", created_before),
    ):
        if value is not None:
            conditions.append(sql.SQL(condition))
            params.append(value)

    # The read transaction holds one snapshot across the count and page queries.
    where = sql.SQL(" AND ").join(conditions)
    total = conn.execute(
        sql.SQL("SELECT count(*) AS total FROM work_orders WHERE {}").format(where), params
    ).fetchone()["total"]
    rows = conn.execute(
        sql.SQL("""
            SELECT * FROM work_orders WHERE {}
            ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s
        """).format(where),
        (*params, page_size, (page - 1) * page_size),
    ).fetchall()
    return {"items": [_order_response(row) for row in rows], "page": page, "page_size": page_size, "total": total}


def _visible_order(conn: Connection, actor: dict, order_id: int | str) -> dict:
    scope, params = _scope(actor)
    row = conn.execute(
        sql.SQL("SELECT * FROM work_orders WHERE id = %s AND {}").format(scope),
        (int(order_id), *params),
    ).fetchone()
    if row is None:
        raise _not_found()
    return row


def get_order(conn: Connection, actor: dict, order_id: int | str) -> dict:
    return _order_response(_visible_order(conn, actor, order_id))


def list_logs(conn: Connection, actor: dict, order_id: int | str, *, page: int, page_size: int) -> dict:
    _visible_order(conn, actor, order_id)
    total = conn.execute(
        "SELECT count(*) AS total FROM work_order_logs WHERE work_order_id = %s",
        (int(order_id),),
    ).fetchone()["total"]
    rows = conn.execute(
        """
        SELECT * FROM work_order_logs WHERE work_order_id = %s
        ORDER BY order_version ASC LIMIT %s OFFSET %s
        """,
        (int(order_id), page_size, (page - 1) * page_size),
    ).fetchall()
    return {"items": [_log_response(row) for row in rows], "page": page, "page_size": page_size, "total": total}


def _locked_device(conn: Connection, device_id: int | str, *, include_retired: bool = True) -> dict:
    device = conn.execute(
        """
        SELECT id, model, status FROM devices
        WHERE id = %s AND (%s OR status <> 'retired') FOR UPDATE
        """,
        (int(device_id), include_retired),
    ).fetchone()
    if device is None:
        raise _not_found()
    return device


def _locked_order(conn: Connection, actor: dict, order_id: int | str) -> tuple[dict, dict]:
    # Locate the immutable device ID, then lock the device before the order.
    scope, params = _scope(actor)
    scoped_params = (int(order_id), *params)
    target = conn.execute(
        sql.SQL("SELECT device_id FROM work_orders WHERE id = %s AND {}").format(scope), scoped_params
    ).fetchone()
    if target is None:
        raise _not_found()
    device = _locked_device(conn, target["device_id"])
    order = conn.execute(
        sql.SQL("SELECT * FROM work_orders WHERE id = %s AND {} FOR UPDATE").format(scope), scoped_params
    ).fetchone()
    if order is None:
        raise _not_found()
    return device, order


def check_replay(conn: Connection, actor: dict, order_id: int | str) -> None:
    _locked_order(conn, actor, order_id)


def _active_order(conn: Connection, device_id: int) -> dict | None:
    return conn.execute(
        sql.SQL("""
        SELECT id, status FROM work_orders
        WHERE device_id = %s AND {}
        """).format(_ACTIVE_ORDER_FILTER),
        (device_id,),
    ).fetchone()


def active_order_context(conn: Connection, actor: dict, device_id: str) -> dict | None:
    """Return a scoped link, or just the device's handling state outside the actor's order scope."""
    scope, params = _scope(actor)
    return conn.execute(
        sql.SQL("""
            SELECT CASE WHEN {} THEN jsonb_build_object('id', id::text, 'status', status) END AS visible_order
            FROM work_orders WHERE device_id = %s AND {}
        """).format(scope, _ACTIVE_ORDER_FILTER),
        (*params, int(device_id)),
    ).fetchone()


def _check_device_state(device: dict, active_order: dict | None) -> None:
    if active_order is None:
        valid = device["status"] in _IDLE_DEVICE_STATUSES
    else:
        valid = device["status"] == _DEVICE_STATUS_BY_ACTIVE_ORDER[active_order["status"]]
    if not valid:
        logger.error("Invalid device and work order state: device=%s active_order=%s", device, active_order)
        raise ApiError(500, "internal_error", "服务内部错误")


def _set_device_status(conn: Connection, device: dict, status: str, changed_at: datetime) -> None:
    if device["status"] == status:
        return
    conn.execute(
        "UPDATE devices SET status = %s, version = version + 1, updated_at = %s WHERE id = %s",
        (status, changed_at, device["id"]),
    )


def _append_log(
    conn: Connection,
    actor: dict,
    action: str,
    order: dict,
    previous: dict | None = None,
    note: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO work_order_logs (
            work_order_id, order_version, actor_id, action, from_status, to_status,
            from_assignee_id, to_assignee_id, note, created_at
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            order["id"], order["version"], actor["id"], action,
            previous["status"] if previous is not None else None, order["status"],
            previous["assignee_id"] if previous is not None else None, order["assignee_id"],
            note, order["updated_at"],
        ),
    )


def _active_conflict() -> ApiError:
    return ApiError(409, "active_work_order_exists", "该设备已有活动工单")


def create_order(conn: Connection, actor: dict, body: dict) -> dict:
    require_create(actor)
    device = _locked_device(conn, body["device_id"], include_retired=actor["role"] == "supervisor")
    active = _active_order(conn, device["id"])
    _check_device_state(device, active)
    if active is not None:
        raise _active_conflict()
    if device["status"] == "retired":
        raise ApiError(409, "device_retired", "退役设备不能创建工单")

    manual_id = body.get("manual_id")
    alarm_code = body.get("alarm_code")
    source_snapshot = None
    if manual_id is not None:
        match = get_published_alarm(conn, manual_id, alarm_code, for_share=True, model=device["model"])
        source_snapshot = Jsonb(match.source.model_dump(mode="json"))

    changed_at = datetime.now(UTC)
    try:
        order = conn.execute(
            """
            INSERT INTO work_orders (
                device_id, reporter_id, manual_id, alarm_code, source_snapshot,
                title, observation, description, created_at, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                device["id"], actor["id"], manual_id, alarm_code, source_snapshot,
                body["title"], body["observation"], body["description"], changed_at, changed_at,
            ),
        ).fetchone()
    except errors.UniqueViolation as exc:
        if exc.diag.constraint_name == "uq_work_orders_active_device":
            raise _active_conflict() from exc
        raise

    _set_device_status(conn, device, "fault_reported", changed_at)
    _append_log(conn, actor, "create", order)
    return _order_response(order)


def transition_order(
    conn: Connection, actor: dict, order_id: int | str, body: dict, assignee: dict | None = None
) -> dict:
    action = body["action"]
    require_transition(actor, action)
    device, previous = _locked_order(conn, actor, order_id)
    if previous["version"] != body["expected_version"]:
        raise ApiError(409, "version_conflict", "工单版本已变化，请重新读取")
    status = _NEXT_STATUS[action].get(previous["status"])
    if status is None:
        raise ApiError(409, "invalid_transition", "当前状态不允许执行该动作")
    if action == "cancel" and actor["role"] == "employee" and previous["status"] != "submitted":
        raise ApiError(403, "forbidden", "员工只能撤销本人尚未指派的工单")

    _check_device_state(device, previous)
    assignee_id = previous["assignee_id"]
    if action in {"assign", "reassign"}:
        target_id = int(body["assignee_id"])
        if (
            assignee is None
            or assignee["id"] != target_id
            or not assignee["is_active"]
            or assignee["role"] != "technician"
        ):
            raise ApiError(409, "invalid_assignee", "指派目标必须是启用的维修员")
        if assignee_id == target_id:
            raise ApiError(409, "assignee_unchanged", "选择的维修员已是当前指派人")
        assignee_id = target_id

    changed_at = datetime.now(UTC)
    ended_at = changed_at if status in _TERMINAL_DEVICE_STATUSES else None
    order = conn.execute(
        """
        UPDATE work_orders
        SET status = %s, assignee_id = %s, version = version + 1, updated_at = %s, ended_at = %s
        WHERE id = %s
        RETURNING *
        """,
        (status, assignee_id, changed_at, ended_at, previous["id"]),
    ).fetchone()
    device_status = _TERMINAL_DEVICE_STATUSES.get(status) or _DEVICE_STATUS_BY_ACTIVE_ORDER[status]
    _set_device_status(conn, device, device_status, changed_at)
    _append_log(conn, actor, action, order, previous, body.get("note"))
    return _order_response(order)
