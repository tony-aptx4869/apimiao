#!/usr/bin/env python3
"""Regression checks for full upstream exchange recording."""
import json
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app.db as dbmod
import app.upstream_exchange as ux

TMP = Path(tempfile.mkdtemp(prefix="apimiao-exchange-"))
dbmod.DB_PATH = TMP / "apimiao.db"
ux.UPSTREAM_EXCHANGE_DIR = TMP / "exchanges"

from app import create_app
from app.db import init_db

RESULT = []


def record(name, ok, detail=""):
    RESULT.append({"case": name, "ok": bool(ok), "detail": detail})


def main():
    app = create_app()
    with app.app_context():
        init_db()
        from app.db import get_db
        conn = get_db()

        record("redact_headers",
               ux.redact_headers({"X-Authorization": "abcdefgh1234", "Accept": "application/json"})
               == {"X-Authorization": "abcd****1234", "Accept": "application/json"})
        record("redact_short_secret", ux.redact_headers({"X-Api-Key": "abc"})["X-Api-Key"] == "***")
        record("redact_url_query",
               "key=abcd****1234" in ux.redact_url("https://api.xbl.io/v2/presence?key=abcdefgh1234&xuid=1"))
        body, enc = ux._encode_body(b"\xff\xfe\x00binary")
        record("binary_body_base64", enc == "base64" and body != "")

        ux.record_exchange(
            "PROXY", user_id="u1", api_id="a1", method="GET",
            url="https://api.xbl.io/v2/presence?key=abcdefgh1234",
            request_headers={"X-Authorization": "abcdefgh1234"},
            request_body=b'{"q":1}', status=429,
            response_headers={"Content-Type": "application/json"},
            response_body=b'{"content":{"currentRequests":77,"maxRequests":60},"code":429}',
            duration_ms=91, error="", attempt=1, conn=conn,
        )
        rows = conn.execute("SELECT * FROM upstream_exchanges").fetchall()
        record("index_row", len(rows) == 1 and rows[0]["status"] == 429 and rows[0]["success"] == 0,
               f"rows={len(rows)}")
        with (ux.UPSTREAM_EXCHANGE_DIR / rows[0]["file_name"]).open(encoding="utf-8") as f:
            f.seek(rows[0]["file_offset"])
            full = json.loads(f.readline())
        record("full_exchange_visible",
               full["response_body"] == '{"content":{"currentRequests":77,"maxRequests":60},"code":429}'
               and full["request_body"] == '{"q":1}'
               and full["request_headers"]["X-Authorization"] == "abcd****1234"
               and "key=abcd****1234" in full["url"],
               f"body={full['response_body'][:60]}")

        ux.record_exchange("TRANS_ORIGIN", user_id="u1", origin_id="o1", method="POST",
                           url="https://upstream.local/x", status=200,
                           response_body=b"\xff\xfe", conn=conn)
        rows2 = [dict(r) for r in conn.execute("SELECT * FROM upstream_exchanges ORDER BY rowid")]
        record("source_specific", len(rows2) == 2 and rows2[1]["source"] == "TRANS_ORIGIN"
               and rows2[1]["origin_id"] == "o1" and rows2[1]["success"] == 1)

        old = (datetime.utcnow() - timedelta(days=61)).strftime("%Y-%m-%d")
        (ux.UPSTREAM_EXCHANGE_DIR / f"{old}.jsonl").write_text("{}\n", encoding="utf-8")
        conn.execute("INSERT INTO upstream_exchanges VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     ("old", old + "T00:00:00Z", "PROXY", "", "", "", "GET", "", 200, 1, 0, "", f"{old}.jsonl", 0))
        conn.commit()
        ux._PRUNED_DAY = ""
        ux.record_exchange("PROXY", url="https://upstream.local/y", status=200, conn=conn)
        record("retention_60d",
               not (ux.UPSTREAM_EXCHANGE_DIR / f"{old}.jsonl").exists()
               and conn.execute("SELECT COUNT(*) FROM upstream_exchanges WHERE id='old'").fetchone()[0] == 0)

    print(json.dumps(RESULT, ensure_ascii=False, indent=2))
    return 0 if all(r["ok"] for r in RESULT) else 1


if __name__ == "__main__":
    sys.exit(main())
