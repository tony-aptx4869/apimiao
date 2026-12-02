#!/usr/bin/env python3
"""Regression checks for the random content pool mode."""
import json
import sys
import tempfile
import threading
import http.server
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app.db as dbmod

TMP = Path(tempfile.mkdtemp(prefix="apimiao-pool-"))
dbmod.DB_PATH = TMP / "apimiao.db"

from app import create_app
from app.api.pool import content_hash, slot_for_date
from app.db import all_rows, execute
from config import ADMIN_ID

RESULT = []


def record(name, ok, detail=""):
    RESULT.append({"case": name, "ok": bool(ok), "detail": detail})


class PoemHandler(http.server.BaseHTTPRequestHandler):
    n = 0

    def do_GET(self):
        PoemHandler.n += 1
        poem = ["静夜思", "春晓", "登鹳雀楼"][(PoemHandler.n - 1) % 3]
        body = json.dumps({"title": poem, "author": "唐"}, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def run():
    # 纯函数：判重字段子集与槽位映射
    digest_a = content_hash({"title": "A", "author": "X"}, ["title"])
    digest_b = content_hash({"title": "A", "author": "Y"}, ["title"])
    digest_c = content_hash({"title": "B", "author": "X"}, ["title"])
    record("hash_uses_selected_fields", digest_a == digest_b and digest_a != digest_c)
    record("slot_map_is_stable", slot_for_date("2026-12-01") == 1 and slot_for_date("2026-12-02") == 2)
    try:
        slot_for_date("bad-date")
        record("invalid_date_rejected", False)
    except ValueError:
        record("invalid_date_rejected", True)

    server = http.server.HTTPServer(("127.0.0.1", 0), PoemHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    app = create_app()
    with app.test_client() as client:
        with client.session_transaction() as session:
            session["uid"] = ADMIN_ID
            session["role"] = "ADMIN"

        sheet = client.post("/api/data-sheets", json={
            "name": "poems", "mode": "POOL", "dedupe_fields": ["title"], "fields": [],
        }).get_json()["sheet"]
        record("sheet_mode_saved", sheet["mode"] == "POOL" and sheet["dedupe_fields"] == ["title"])

        origin = client.post("/api/trans-origins", json={
            "original_url": f"http://127.0.0.1:{port}/", "sheet_id": sheet["id"],
            "fetch_count": 5, "params": [], "headers": [], "cookies": [],
        }).get_json()
        fetched = client.post(f"/api/trans-origins/{origin['id']}/fetch-now").get_json()
        record("pool_dedup_on_collect", fetched.get("inserted") == 3 and fetched.get("duplicates") == 2,
               f"inserted={fetched.get('inserted')} dup={fetched.get('duplicates')}")

        # fetch_count 是总请求次数，余数由第一个组合补齐，实际总数恰好等于设定值
        alloc_sheet = client.post("/api/data-sheets", json={
            "name": "alloc", "mode": "POOL", "dedupe_fields": ["title"], "fields": [],
        }).get_json()["sheet"]
        for combo_count, total in ((2, 5), (3, 10), (5, 2)):
            params = [{"key": "city", "value": "a", "is_list": True,
                       "items": [f"c{i}" for i in range(combo_count)]}]
            multi = client.post("/api/trans-origins", json={
                "original_url": f"http://127.0.0.1:{port}/", "sheet_id": alloc_sheet["id"],
                "fetch_count": total, "params": params, "headers": [], "cookies": [],
            }).get_json()
            result = client.post(f"/api/trans-origins/{multi['id']}/fetch-now").get_json()
            record(f"total_requests_{combo_count}combos_{total}calls",
                   result.get("total") == total,
                   f"total={result.get('total')} expected={total}")

        rows = all_rows("SELECT slot, data_json, write_time, content_hash FROM data_rows WHERE sheet_id=? ORDER BY slot",
                        (sheet["id"],))
        record("slots_and_write_time", [r["slot"] for r in rows] == [1, 2, 3]
               and all(r["write_time"] and r["content_hash"] for r in rows))

        client.post("/api/trans-apis", json={
            "endpoint": "poem", "method": "GET", "sheet_ids": [sheet["id"]],
            "response_mode": "PICK_ONE", "auth": "x-api-key",
        })
        key = client.post("/api/api-keys", json={"name": "k"}).get_json()["key"]

        no_date = client.get("/t/poem", headers={"X-API-Key": key})
        record("missing_date_http_400", no_date.status_code == 400
               and no_date.get_json()["error"] == "date parameter is required",
               f"status={no_date.status_code} body={no_date.get_json()}")

        fixed = [client.get("/t/poem?date=2026-12-02", headers={"X-API-Key": key}).get_json()[0]["title"]
                 for _ in range(5)]
        record("date_pick_is_stable", len(set(fixed)) == 1 and fixed[0] == "春晓", f"picks={fixed}")

        empty = client.get("/t/poem?date=2026-12-30", headers={"X-API-Key": key})
        record("empty_slot_returns_array", empty.status_code == 200 and empty.get_json() == [])

        bad = client.get("/t/poem?date=nope", headers={"X-API-Key": key})
        record("bad_date_http_400", bad.status_code == 400
               and bad.get_json()["error"] == "Invalid date, expected YYYY-MM-DD")

        execute("DELETE FROM data_rows WHERE sheet_id=? AND slot=2", (sheet["id"],))
        after_1 = client.get("/t/poem?date=2026-12-01", headers={"X-API-Key": key}).get_json()
        after_2 = client.get("/t/poem?date=2026-12-02", headers={"X-API-Key": key}).get_json()
        record("delete_isolated_to_its_slot", len(after_1) == 1 and after_2 == [])

    server.shutdown()
    print(json.dumps(RESULT, ensure_ascii=False, indent=2))
    return 0 if all(item["ok"] for item in RESULT) else 1


if __name__ == "__main__":
    sys.exit(run())
