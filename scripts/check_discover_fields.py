#!/usr/bin/env python3
"""Regression checks for field discovery with a list path."""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app.db as dbmod

TMP = Path(tempfile.mkdtemp(prefix="apimiao-discover-"))
dbmod.DB_PATH = TMP / "apimiao.db"

from app import create_app
from config import ADMIN_ID

RESULT = []
SAMPLE = json.dumps({
    "code": 200,
    "msg": "success",
    "result": {"list": [
        {"content": "诗A", "source": "葬花吟", "author": "曹雪芹"},
        {"content": "诗B", "source": "己亥杂诗", "author": "龚自珍"},
    ]},
}, ensure_ascii=False)


def record(name, ok, detail=""):
    RESULT.append({"case": name, "ok": bool(ok), "detail": detail})


def run():
    app = create_app()
    with app.test_client() as client:
        with client.session_transaction() as s:
            s["uid"] = ADMIN_ID
            s["role"] = "ADMIN"

        plain = client.post("/api/data-sheets/discover-fields", json={"sample_json": SAMPLE})
        keys = [f["key"] for f in plain.get_json()["fields"]]
        record("no_path_keeps_all_fields", "code" in keys and "result.list[0].content" in keys,
               f"keys={keys[:5]}")

        scoped = client.post("/api/data-sheets/discover-fields", json={
            "sample_json": SAMPLE, "list_path": "result.list",
        })
        scoped_keys = [f["key"] for f in scoped.get_json()["fields"]]
        record("path_scopes_to_array_element",
               scoped_keys == ["content", "source", "author"],
               f"keys={scoped_keys}")

        dollar = client.post("/api/data-sheets/discover-fields", json={
            "sample_json": json.dumps([{"content": "A"}, {"content": "B"}]), "list_path": "$",
        })
        record("root_array_scoped", [f["key"] for f in dollar.get_json()["fields"]] == ["content"],
               f"fields={dollar.get_json()}")

        bad = client.post("/api/data-sheets/discover-fields", json={
            "sample_json": SAMPLE, "list_path": "bad.path",
        })
        record("bad_path_returns_400", bad.status_code == 400,
               f"status={bad.status_code} body={bad.get_json()}")

    print(json.dumps(RESULT, ensure_ascii=False, indent=2))
    return 0 if all(r["ok"] for r in RESULT) else 1


if __name__ == "__main__":
    sys.exit(run())
