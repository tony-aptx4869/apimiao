#!/usr/bin/env python3
"""Cache must not store HTTP 200 responses carrying a business error code."""
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app.db as dbmod
import app.upstream_exchange as ux

TMP = Path(tempfile.mkdtemp(prefix="apimiao-cache-biz-"))
dbmod.DB_PATH = TMP / "apimiao.db"
ux.UPSTREAM_EXCHANGE_DIR = TMP / "exchanges"

from app import create_app
from app.api import proxy as proxymod
from app.db import execute, init_db, one
from config import ADMIN_ID

RESULT = []
BODY = json.dumps({
    "content": {"version": 1, "currentRequests": 77, "maxRequests": 60,
                "periodInSeconds": 300, "limitType": "Rate"},
    "code": 429,
}).encode()


class FakeResp:
    def __init__(self, content):
        self.status_code = 200
        self.headers = {"Content-Type": "application/json"}
        self.content = content


BODY_OK = json.dumps({"content": {"ok": True}, "code": 200}).encode()
BODY_ZERO = json.dumps({"content": {}, "code": 0}).encode()


class FakeClient:
    queue = []
    def __init__(self, *a, **kw):
        pass
    def __enter__(self):
        return self
    def __exit__(self, *a):
        pass
    def request(self, *a, **kw):
        return FakeResp(FakeClient.queue.pop(0) if FakeClient.queue else BODY)


def record(name, ok, detail=""):
    RESULT.append({"case": name, "ok": bool(ok), "detail": detail})


def main():
    proxymod.httpx.Client = FakeClient
    app = create_app()
    with app.test_client() as client:
        with client.session_transaction() as s:
            s["uid"] = ADMIN_ID
            s["role"] = "ADMIN"
        init_db()
        key = client.post("/api/api-keys", json={"name": "biz-key"}).get_json()["key"]
        api = client.post("/api/apis", json={
            "endpoint": "biz/rate", "method": "GET",
            "original_url": "https://upstream.invalid/rate",
            "cache_time": 15, "cache_unit": "min",
        }).get_json()["id"]
        r1 = client.get("/p/biz/rate", headers={"X-API-Key": key})
        r2 = client.get("/p/biz/rate", headers={"X-API-Key": key})
        cached = one("SELECT COUNT(*) AS n FROM api_cache WHERE api_id = ?", (api,))["n"]
        logs = [dict(r) for r in dbmod.all_rows(
            "SELECT detail,status FROM request_logs WHERE event_type='GATEWAY' ORDER BY id")]
        record("both_requests_reach_upstream", r1.status_code == 200 and r2.status_code == 200
               and b"429" in r1.data and b"429" in r2.data)
        record("business_error_not_cached", cached == 0, f"cached={cached}")
        record("business_error_logged", any("code=429" in (x["detail"] or "") for x in logs),
               f"logs={logs}")

        # 旧缓存保留：先缓存成功响应，再返回 429，确认旧缓存未被覆盖且继续命中
        execute("DELETE FROM api_cache")
        FakeClient.queue = [BODY_OK, BODY]
        r3 = client.get("/p/biz/rate", headers={"X-API-Key": key})
        r4 = client.get("/p/biz/rate?v=2", headers={"X-API-Key": key})
        r5 = client.get("/p/biz/rate", headers={"X-API-Key": key})
        cached = dbmod.all_rows("SELECT body FROM api_cache WHERE api_id = ?", (api,))
        record("stale_cache_kept_on_biz_error",
               b'"code": 200' in r3.data and b'"code": 429' in r4.data
               and b'"code": 200' in r5.data
               and len(cached) == 1 and b'"code": 200' in cached[0]["body"],
               f"r3={r3.data[:40]} r4={r4.data[:40]} r5={r5.data[:40]} cached={len(cached)}")

        # 缓存已过期且源 API 业务码非 200：回退旧缓存正常数据，而非透传 429
        old_at = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        execute("UPDATE api_cache SET cached_at = ? WHERE api_id = ?", (old_at, api))
        FakeClient.queue = [BODY]
        r6 = client.get("/p/biz/rate", headers={"X-API-Key": key})
        cached_after = dbmod.all_rows("SELECT body, cached_at FROM api_cache WHERE api_id = ?", (api,))
        upstream_logs = [dict(r) for r in dbmod.all_rows(
            "SELECT detail, success FROM request_logs WHERE event_type='UPSTREAM_PROXY' ORDER BY id")]
        record("expired_stale_cache_served_on_biz_error",
               r6.status_code == 200 and b'"code": 200' in r6.data
               and len(cached_after) == 1 and cached_after[0]["cached_at"] == old_at
               and any("code=429" in (x["detail"] or "") and x["success"] == 0 for x in upstream_logs),
               f"r6={r6.data[:60]} cached={len(cached_after)}")

        # 严格 200 口径：code=0 也不缓存
        execute("DELETE FROM api_cache")
        FakeClient.queue = [BODY_ZERO]
        client.get("/p/biz/rate", headers={"X-API-Key": key})
        zero_cached = one("SELECT COUNT(*) AS n FROM api_cache WHERE api_id = ?", (api,))["n"]
        record("code_zero_not_cached", zero_cached == 0, f"cached={zero_cached}")

    print(json.dumps(RESULT, ensure_ascii=False, indent=2))
    return 0 if all(r["ok"] for r in RESULT) else 1


if __name__ == "__main__":
    sys.exit(main())
