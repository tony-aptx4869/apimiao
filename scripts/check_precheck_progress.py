#!/usr/bin/env python3
"""Repro checks for precheck batch total and live progress."""
import json
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app.db as dbmod

TMP = Path(tempfile.mkdtemp(prefix="apimiao-precheck-progress-"))
dbmod.DB_PATH = TMP / "apimiao.db"

from app import create_app
from app.api import trans_origin as to
from app.data_sheets.service import create_sheet
from app.db import all_rows, one
from config import ADMIN_ID

RESULT = []
ORIGINAL_SLEEP = to.time.sleep
GATE = threading.Event()
STARTED = threading.Event()
CALLS = {"n": 0}
LOCK = threading.Lock()


def record(name, ok, detail=""):
    RESULT.append({"case": name, "ok": bool(ok), "detail": detail})


def slow_request(cfg, values=None):
    with LOCK:
        CALLS["n"] += 1
        n = CALLS["n"]
    if n == 1:
        return 200, {}, {}, json.dumps({"code": 0, "price": "8.37"}), 5, ""
    STARTED.set()
    GATE.wait(timeout=8)
    return 200, {}, {}, json.dumps({"code": 0, "price": "8.37"}), 5, ""


def payload(sheet_id):
    return {
        "note": "check", "original_url": "https://upstream.invalid/progress",
        "original_method": "GET", "params": [], "headers": [], "cookies": [],
        "body_mode": "none", "body": "", "timeout": 10, "retry": 0,
        "batch_retry_rounds": 1, "request_interval": 0,
        "frequency": "DAY", "days": [], "times": [], "sheet_id": sheet_id,
        "fetch_count": 1,
    }


def run():
    to.do_request = slow_request
    to.time.sleep = lambda s: None
    app = create_app()
    with app.app_context():
        sheet_id = create_sheet(ADMIN_ID, {"name": "p", "fields": []})["id"]
    with app.test_client() as client:
        with client.session_transaction() as s:
            s["uid"] = ADMIN_ID
            s["role"] = "ADMIN"

        first_payload = dict(payload(sheet_id))
        first_payload["params"] = [{"key": "city", "is_list": True, "items": ["a", "b"]}]
        started = client.post("/api/trans-origins/precheck-tasks", json=first_payload)
        task_id = started.get_json()["task_id"]

        # 等第一个请求进入 worker，此时应能看到进度变化
        assert STARTED.wait(timeout=5), "worker never issued a request"
        time.sleep(0.3)
        mid = client.get(f"/api/trans-origins/precheck-tasks/{task_id}").get_json()["task"]
        record("live_progress_during_run",
               mid["done"] > 0 and mid["done"] < mid["total"],
               f"done={mid['done']} total={mid['total']} status={mid['status']}")

        GATE.set()
        deadline = time.time() + 8
        final = {}
        while time.time() < deadline:
            final = client.get(f"/api/trans-origins/precheck-tasks/{task_id}").get_json()["task"]
            if final["status"] in ("SUCCEEDED", "AWAITING_USER"):
                break
            time.sleep(0.1)
        record("task_completes", final.get("status") == "SUCCEEDED", f"status={final.get('status')}")

        batch = one("SELECT total, success, failed FROM fetch_batches ORDER BY started_at DESC LIMIT 1")
        logs = len(all_rows("SELECT id FROM fetch_logs"))
        record("batch_total_matches_requests", batch["total"] == logs == 2,
               f"batch_total={batch['total']} logs={logs}")

        # SNAPSHOT 表：fetch_count 不生效，每组合只请求一次
        GATE.clear()
        CALLS["n"] = 0
        snapshot_multi = dict(payload(sheet_id))
        snapshot_multi["params"] = [{"key": "city", "is_list": True, "items": ["a", "b"]}]
        snapshot_multi["fetch_count"] = 5
        snapshot_multi["original_url"] = "https://upstream.invalid/snapshot"
        snap_started = client.post("/api/trans-origins/precheck-tasks", json=snapshot_multi)
        snap_id = snap_started.get_json()["task_id"]
        snap_task = client.get(f"/api/trans-origins/precheck-tasks/{snap_id}").get_json()["task"]
        record("snapshot_ignores_fetch_count", snap_task["total"] == 2,
               f"total={snap_task['total']} expected=2")
        GATE.set()
        snap_deadline = time.time() + 8
        while time.time() < snap_deadline:
            t = client.get(f"/api/trans-origins/precheck-tasks/{snap_id}").get_json()["task"]
            if t["status"] in ("SUCCEEDED", "AWAITING_USER"):
                break
            time.sleep(0.1)

        # POOL 表 + fetch_count：任务 total 与批次 total 都必须是展开后的请求数
        GATE.clear()
        CALLS["n"] = 0
        pool_sheet_id = create_sheet(ADMIN_ID, {"name": "pool", "mode": "POOL", "fields": []})["id"]
        multi = dict(payload(pool_sheet_id))
        multi["params"] = [{"key": "city", "is_list": True, "items": ["a", "b"]}]
        multi["fetch_count"] = 5
        multi["original_url"] = "https://upstream.invalid/progress-expanded"
        started2 = client.post("/api/trans-origins/precheck-tasks", json=multi)
        if "task_id" not in started2.get_json():
            print("TASK2 START FAILED:", started2.status_code, started2.get_json(), file=sys.stderr)
        task2_id = started2.get_json()["task_id"]
        task2_initial = client.get(f"/api/trans-origins/precheck-tasks/{task2_id}").get_json()["task"]
        record("task_total_uses_expanded_requests", task2_initial["total"] == 5,
               f"total={task2_initial['total']} expected=5")
        GATE.set()
        deadline = time.time() + 8
        while time.time() < deadline:
            t2 = client.get(f"/api/trans-origins/precheck-tasks/{task2_id}").get_json()["task"]
            if t2["status"] in ("SUCCEEDED", "AWAITING_USER"):
                break
            time.sleep(0.1)
        origin2 = one("SELECT id FROM trans_origins WHERE original_url = ?",
                      ("https://upstream.invalid/progress-expanded",))
        batch2 = one("SELECT total FROM fetch_batches WHERE origin_id = ? ORDER BY started_at DESC LIMIT 1",
                     (origin2["id"],))
        log2 = len(all_rows("SELECT id FROM fetch_logs"))
        record("batch_total_matches_expanded_requests", batch2["total"] == 5 and log2 == 9,
               f"batch_total={batch2['total']} logs_total={log2} expected=5/9")
    print(json.dumps(RESULT, ensure_ascii=False, indent=2))
    return 0 if all(r["ok"] for r in RESULT) else 1


if __name__ == "__main__":
    sys.exit(run())
