#!/usr/bin/env python3
"""Regression checks for POOL list-path expansion."""
import json
import sys
import tempfile
import threading
import http.server
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app.db as dbmod

TMP = Path(tempfile.mkdtemp(prefix="apimiao-pool-list-"))
dbmod.DB_PATH = TMP / "apimiao.db"

from app import create_app
from app.api.pool import extract_records, find_list_candidates
from app.db import all_rows
from config import ADMIN_ID

RESULT = []


def record(name, ok, detail=""):
    RESULT.append({"case": name, "ok": bool(ok), "detail": detail})


POEM = {
    "code": 200,
    "msg": "success",
    "result": {"list": [
        {"content": "一朝春去红颜老，花落人亡两不知。", "source": "葬花吟", "author": "曹雪芹"},
        {"content": "九州生气恃风雷，万马齐喑究可哀。", "source": "己亥杂诗", "author": "龚自珍"},
        {"content": "关关雎鸠，在河之洲。窈宨淑女，君子好逑。", "source": "诗经周南关雎", "author": "佚名"},
    ]},
}
FIELDS = [{"name": "content", "json_type": "string", "enabled": True, "order": 0},
          {"name": "source", "json_type": "string", "enabled": True, "order": 1},
          {"name": "author", "json_type": "string", "enabled": True, "order": 2}]


class Handler(http.server.BaseHTTPRequestHandler):
    payload = POEM

    def do_GET(self):
        body = json.dumps(Handler.payload, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def run():
    records, warnings = extract_records(POEM, "result.list", FIELDS)
    record("sample_expands_to_three", len(records) == 3 and not warnings,
           f"rows={len(records)} warnings={warnings}")
    record("sample_fields_extracted", records[0]["author"] == "曹雪芹")

    variants = {
        "data": {"code": 0, "data": [{"content": "A"}, {"content": "B"}]},
        "$": [{"content": "A"}, {"content": "B"}],
        "a.b.rows": {"a": {"b": {"rows": [{"content": "A"}]}}},
    }
    for path, payload in variants.items():
        got, _ = extract_records(payload, path, [{"name": "content", "enabled": True}])
        record(f"variant_{path.replace('.', '_')}", len(got) == 1 if path == "a.b.rows" else len(got) == 2,
               f"rows={len(got)}")

    candidates = find_list_candidates({"logs": [{"id": 1}], "result": {"list": [{"content": "A"}]}})
    record("multi_candidates_detected", len(candidates) == 2)
    bad, bad_warnings = extract_records(POEM, "bad.path", FIELDS)
    record("bad_path_no_records", not bad and bool(bad_warnings))
    mixed, mixed_warnings = extract_records({"result": {"list": [{"content": "A"}, "raw"]}},
                                            "result.list", FIELDS)
    record("non_dict_element_skipped", len(mixed) == 1 and bool(mixed_warnings))
    flat, _ = extract_records(POEM, "", FIELDS)
    record("empty_path_keeps_single", len(flat) == 1 and "code" in flat[0])

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    app = create_app()
    with app.test_client() as client:
        with client.session_transaction() as session:
            session["uid"] = ADMIN_ID
            session["role"] = "ADMIN"

        sheet = client.post("/api/data-sheets", json={
            "name": "poems", "mode": "POOL", "dedupe_fields": ["content"],
            "list_path": "result.list",
            "fields": [{"key": k, "label": k} for k in ("content", "source", "author")],
        }).get_json()["sheet"]
        record("list_path_saved", sheet["list_path"] == "result.list")

        origin = client.post("/api/trans-origins", json={
            "original_url": f"http://127.0.0.1:{port}/", "sheet_id": sheet["id"],
            "fetch_count": 1, "params": [], "headers": [], "cookies": [],
        }).get_json()
        fetched = client.post(f"/api/trans-origins/{origin['id']}/fetch-now").get_json()
        record("collect_expands_rows", fetched.get("inserted") == 3 and fetched.get("duplicates") == 0,
               f"inserted={fetched.get('inserted')} dup={fetched.get('duplicates')}")

        rows = all_rows("SELECT slot, data_json FROM data_rows WHERE sheet_id=? ORDER BY slot",
                        (sheet["id"],))
        data = [json.loads(r["data_json"]) for r in rows]
        record("rows_are_individual_poems", len(data) == 3
               and data[0]["author"] == "曹雪芹" and [r["slot"] for r in rows] == [1, 2, 3],
               f"count={len(data)}")

        # SNAPSHOT 即使填了 list_path 也不展开
        snapshot = client.post("/api/data-sheets", json={
            "name": "snapshot", "mode": "SNAPSHOT", "list_path": "result.list", "fields": [],
        }).get_json()["sheet"]
        record("snapshot_ignores_list_path", snapshot["list_path"] == "")

        detect = client.post("/api/data-sheets/detect-list-path", json={
            "sample_json": json.dumps(POEM, ensure_ascii=False),
        })
        record("detect_endpoint", detect.status_code == 200
               and detect.get_json()["candidates"][0]["path"] == "$.result.list",
               f"status={detect.status_code} body={detect.get_json()}")

        # 顶层数组：采集链路必须能展开（不能只靠纯函数通过）
        Handler.payload = [{"content": "根数组A"}, {"content": "根数组B"}]
        root_sheet = client.post("/api/data-sheets", json={
            "name": "rootarr", "mode": "POOL", "dedupe_fields": ["content"],
            "list_path": "$", "fields": [{"key": "content", "label": "content"}],
        }).get_json()["sheet"]
        root_origin = client.post("/api/trans-origins", json={
            "original_url": f"http://127.0.0.1:{port}/", "sheet_id": root_sheet["id"],
            "fetch_count": 1, "params": [], "headers": [], "cookies": [],
        }).get_json()
        root_fetched = client.post(f"/api/trans-origins/{root_origin['id']}/fetch-now").get_json()
        record("root_array_collect", root_fetched.get("inserted") == 2,
               f"inserted={root_fetched.get('inserted')} warnings={len(root_fetched.get('warnings', []))}")
        Handler.payload = POEM

    server.shutdown()
    print(json.dumps(RESULT, ensure_ascii=False, indent=2))
    return 0 if all(item["ok"] for item in RESULT) else 1


if __name__ == "__main__":
    sys.exit(run())
