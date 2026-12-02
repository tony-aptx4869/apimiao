import json

from ..db import get_db, new_id, utcnow
from ..json_path import classify_json_type, iter_terminal_paths, path_label
from .models import FieldDraft, SheetDraft


def _json(value, default):
    try:
        loaded = json.loads(value or "")
    except (TypeError, ValueError):
        return default
    return loaded if isinstance(loaded, type(default)) else default


def _json_type(value):
    return classify_json_type(value)


def discover_fields(sample_json, list_path=""):
    """Return terminal JSON paths from the sample, or from one array element."""
    try:
        sample = json.loads(sample_json)
    except (TypeError, ValueError):
        raise ValueError("Sample JSON is invalid")
    path = str(list_path or "").strip()
    if path:
        from ..api.pool import resolve_list_element
        sample = resolve_list_element(sample, path)
    fields = []
    for index, (key, value) in enumerate(iter_terminal_paths(sample)):
        if not key:
            continue
        fields.append(FieldDraft(
            key=key, label=path_label(key), json_type=_json_type(value), order=index
        ))
    return fields


def _field_rows(sheet_id):
    return [
        {
            "id": row["id"],
            "key": row["key"],
            "label": row["label"],
            "json_type": row["json_type"],
            "enabled": bool(row["enabled"]),
            "order": row["ordinal"],
        }
        for row in get_db().execute(
            "SELECT id, key, label, json_type, enabled, ordinal FROM sheet_fields "
            "WHERE sheet_id = ? ORDER BY ordinal, key",
            (sheet_id,),
        )
    ]


def _sheet_dict(row):
    return {
        "id": row["id"],
        "name": row["name"],
        "description": row["description"] or "",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"] or "",
        "mode": row["mode"] if "mode" in row.keys() else "SNAPSHOT",
        "dedupe_fields": _json(row["dedupe_fields_json"] if "dedupe_fields_json" in row.keys() else "[]", []),
        "list_path": row["list_path"] if "list_path" in row.keys() else "",
        "fields": _field_rows(row["id"]),
    }


def _sync_legacy_fields(sheet_id):
    """Keep the legacy column current until Origin and scheduler stop reading it."""
    fields = _field_rows(sheet_id)
    legacy = [
        {"name": item["key"], "enabled": item["enabled"], "order": item["order"]}
        for item in fields
    ]
    get_db().execute(
        "UPDATE data_sheets SET fields_json = ? WHERE id = ?",
        (json.dumps(legacy, ensure_ascii=False), sheet_id),
    )


def _row_counts(sheet_ids):
    """Real-time record counts per sheet: total rows and latest (deduped) records."""
    if not sheet_ids:
        return {}
    placeholders = ",".join("?" for _ in sheet_ids)
    rows = get_db().execute(
        "SELECT sheet_id, COUNT(*) AS total, COUNT(DISTINCT NULLIF(params_key, '')) AS latest "
        f"FROM data_rows WHERE sheet_id IN ({placeholders}) GROUP BY sheet_id",
        tuple(sheet_ids),
    )
    return {
        row["sheet_id"]: {"total_records": row["total"], "latest_records": row["latest"]}
        for row in rows
    }


def list_sheets(user_id):
    rows = get_db().execute(
        "SELECT id, name, description, created_at, updated_at, mode, dedupe_fields_json, list_path FROM data_sheets "
        "WHERE user_id = ? ORDER BY name",
        (user_id,),
    )
    sheets = [_sheet_dict(row) for row in rows]
    counts = _row_counts([sheet["id"] for sheet in sheets])
    for sheet in sheets:
        sheet.update(counts.get(sheet["id"], {"total_records": 0, "latest_records": 0}))
    return sheets


def get_sheet(user_id, sheet_id):
    row = get_db().execute(
        "SELECT id, name, description, created_at, updated_at, mode, dedupe_fields_json, list_path FROM data_sheets "
        "WHERE id = ? AND user_id = ?",
        (sheet_id, user_id),
    ).fetchone()
    return _sheet_dict(row) if row else None


def _normalize_fields(items):
    fields = []
    for index, item in enumerate(items or []):
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or item.get("name") or "").strip()
        if not key:
            continue
        fields.append({
            "key": key,
            "label": str(item.get("label") or key),
            "json_type": str(item.get("json_type") or "string"),
            "enabled": bool(item.get("enabled", True)),
            "order": int(item.get("order", index) or index),
        })
    return fields


def create_sheet(user_id, payload):
    draft = SheetDraft(
        name=str(payload.get("name") or "").strip(),
        description=str(payload.get("description") or "").strip(),
        fields=_normalize_fields(payload.get("fields")),
    )
    if not draft.name:
        raise ValueError("Sheet name is required")
    db = get_db()
    sheet_id = new_id()
    now = utcnow()
    mode = "POOL" if payload.get("mode") == "POOL" else "SNAPSHOT"
    dedupe = [str(x) for x in (payload.get("dedupe_fields") or []) if str(x).strip()]
    list_path = str(payload.get("list_path") or "").strip() if mode == "POOL" else ""
    db.execute(
        "INSERT INTO data_sheets (id, user_id, name, description, fields_json, created_at, updated_at, mode, dedupe_fields_json, list_path) "
        "VALUES (?, ?, ?, ?, '[]', ?, ?, ?, ?, ?)",
        (sheet_id, user_id, draft.name, draft.description, now, now, mode,
         json.dumps(dedupe, ensure_ascii=False), list_path),
    )
    _write_fields(sheet_id, draft.fields)
    _sync_legacy_fields(sheet_id)
    db.commit()
    return get_sheet(user_id, sheet_id)


def update_sheet(user_id, sheet_id, payload):
    current = get_sheet(user_id, sheet_id)
    if not current:
        return None
    name = str(payload.get("name") or current["name"]).strip()
    if not name:
        raise ValueError("Sheet name is required")
    description = str(payload.get("description", current["description"])).strip()
    db = get_db()
    mode = "POOL" if payload.get("mode", current["mode"]) == "POOL" else "SNAPSHOT"
    if "dedupe_fields" in payload:
        dedupe = [str(x) for x in (payload.get("dedupe_fields") or []) if str(x).strip()]
    else:
        dedupe = current["dedupe_fields"]
    list_path = str(payload.get("list_path", current["list_path"]) or "").strip() if mode == "POOL" else ""
    db.execute(
        "UPDATE data_sheets SET name = ?, description = ?, updated_at = ?, mode = ?, dedupe_fields_json = ?, list_path = ? "
        "WHERE id = ? AND user_id = ?",
        (name, description, utcnow(), mode, json.dumps(dedupe, ensure_ascii=False), list_path, sheet_id, user_id),
    )
    if "fields" in payload:
        _write_fields(sheet_id, _normalize_fields(payload.get("fields")))
        _sync_legacy_fields(sheet_id)
    db.commit()
    return get_sheet(user_id, sheet_id)


def delete_sheet(user_id, sheet_id):
    db = get_db()

    def uses_sheet(value):
        try:
            parsed = json.loads(value or "null")
        except (TypeError, ValueError):
            return False
        if isinstance(parsed, list):
            return sheet_id in parsed
        if isinstance(parsed, dict):
            return sheet_id in (parsed.get("sheets") or [])
        return False

    for row in db.execute(
        "SELECT sheet_ids_json, query_config_v2 FROM trans_apis WHERE user_id = ?", (user_id,)
    ):
        if uses_sheet(row["sheet_ids_json"]) or uses_sheet(row["query_config_v2"]):
            raise ValueError("Data sheet is referenced by a TRANS User API")
    if db.execute(
        "SELECT 1 FROM trans_origins WHERE user_id = ? AND sheet_id = ?", (user_id, sheet_id)
    ).fetchone():
        raise ValueError("Data sheet is referenced by a TRANS Origin API")

    cur = db.execute("DELETE FROM data_sheets WHERE id = ? AND user_id = ?", (sheet_id, user_id))
    db.commit()
    return cur.rowcount == 1


def _write_fields(sheet_id, fields):
    db = get_db()
    existing = {
        row["key"]: row["id"]
        for row in db.execute("SELECT id, key FROM sheet_fields WHERE sheet_id = ?", (sheet_id,))
    }
    keep_ids = set()
    seen = set()
    for item in fields:
        if item["key"] in seen:
            continue
        seen.add(item["key"])
        field_id = existing.get(item["key"])
        if field_id:
            keep_ids.add(field_id)
            db.execute(
                "UPDATE sheet_fields SET label = ?, json_type = ?, ordinal = ?, enabled = ? "
                "WHERE id = ? AND sheet_id = ?",
                (item["label"], item["json_type"], item["order"],
                 1 if item["enabled"] else 0, field_id, sheet_id),
            )
        else:
            field_id = new_id()
            keep_ids.add(field_id)
            db.execute(
                "INSERT INTO sheet_fields "
                "(id, sheet_id, key, label, json_type, ordinal, enabled, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (field_id, sheet_id, item["key"], item["label"], item["json_type"],
                 item["order"], 1 if item["enabled"] else 0, utcnow()),
            )
    for field_id, existing_id in existing.items():
        if existing_id not in keep_ids:
            db.execute("DELETE FROM sheet_fields WHERE id = ?", (existing_id,))
