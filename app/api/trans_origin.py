"""TRANS Origin：采集源的配置、列表展开、定时/预检采集、字段预览。

数据存逻辑表：trans_origins（配置）→ fetch_batches/fetch_logs（记录）→ data_sheets/data_rows（数据）。
所有 db helper 依赖 flask.g，需在 app context 内调用。
"""
import ast
import hashlib
import itertools
import json
import time
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

import httpx

from config import CARTESIAN_LIMIT
from ..db import all_rows, canonical_params, get_db, log_request, new_id, one, utcnow
from ..json_path import classify_json_type, iter_terminal_paths, resolve_root
from ..upstream_exchange import record_exchange
from ..utils import PLACEHOLDER_RE, merge_url_params


# ---------------- 列表值解析 ----------------
def parse_list_value(raw):
    """把列表值解析成字符串列表。

    支持两种格式：
      1) Python list 字面量，如 ['北京', '天津']
      2) 英文分号分隔文本，如 北京;天津;河北（分号用 \\; 转义）

    返回 (items, error)。error 非空表示解析失败。
    """
    if raw is None:
        return [], None
    text = str(raw).strip()
    if not text:
        return [], None
    if text.startswith("["):
        try:
            val = ast.literal_eval(text)
            if not isinstance(val, (list, tuple)):
                return [], "列表格式必须是 Python list，如 ['北京', '天津']"
            items = [str(x).strip() for x in val if str(x).strip()]
            return items, None
        except (ValueError, SyntaxError) as exc:
            return [], f"列表解析失败：{exc}（检查括号和引号是否完整）"
    # 分号分隔，先保护转义分号 \;
    placeholder = "\x00SEMICOLON\x00"
    escaped = text.replace("\\;", placeholder)
    parts = escaped.split(";")
    items = [p.replace(placeholder, ";").strip() for p in parts]
    items = [x for x in items if x]
    return items, None


def normalize_pairs(pairs):
    """把前端传来的键值对标准化，解析列表模式。

    每项形如 {key, value, is_list, list_raw}。返回 (normalized, error)。
    normalized 每项：{key, value, is_list, items}
    """
    out = []
    for p in pairs or []:
        key = str(p.get("key") or "").strip()
        if not key:
            continue
        is_list = bool(p.get("is_list"))
        if is_list:
            # 若已带 items（内部复用/编辑场景），直接用；否则从 list_raw/value 解析
            items = p.get("items")
            if not items:
                raw = p.get("list_raw", p.get("value", ""))
                items, err = parse_list_value(raw)
                if err:
                    return [], f"参数 {key}：{err}"
            items = [str(x).strip() for x in (items or []) if str(x).strip()]
            if not items:
                return [], f"参数 {key} 的列表为空"
            out.append({"key": key, "value": str(p.get("value") or ""), "is_list": True, "items": items})
        else:
            out.append({"key": key, "value": str(p.get("value") or ""), "is_list": False, "items": []})
    return out, None


def expand_combinations(pairs):
    """按所有 list 项做笛卡尔积，返回参数组合列表（每项为 dict）。

    超过 CARTESIAN_LIMIT（>0 时）返回错误。
    """
    list_pairs = [p for p in pairs if p["is_list"]]
    scalars = {p["key"]: p["value"] for p in pairs if not p["is_list"]}
    if not list_pairs:
        return [scalars], None
    total = 1
    for p in list_pairs:
        total *= len(p["items"])
    if CARTESIAN_LIMIT > 0 and total > CARTESIAN_LIMIT:
        return [], (f"列表组合数 {total} 超过上限 {CARTESIAN_LIMIT}，请减少列表项或调整 config.ini 的 cartesian_limit")
    keys = [p["key"] for p in list_pairs]
    # 标量参数固定值，每个组合都要带上
    scalars = {p["key"]: p["value"] for p in pairs if not p["is_list"]}
    combos = []
    for combo in itertools.product(*[p["items"] for p in list_pairs]):
        item = dict(scalars)
        item.update(dict(zip(keys, combo)))
        combos.append(item)
    return combos, None


# ---------------- 成功判定 ----------------
def judge_success(status, body_text):
    """HTTP 2xx 且业务码成功才算成功。

    业务码识别常见字段：code / status / success / result / errcode / errno。
    无法解析 JSON 时只看 HTTP；字段类型多样，尽量兼容。
    """
    if not (200 <= status < 300):
        return False, "HTTP " + str(status)
    if not body_text:
        return True, ""
    try:
        data = json.loads(body_text)
    except (ValueError, TypeError):
        return True, ""  # 非 JSON（如文本/二进制），HTTP 成功即算成功
    if not isinstance(data, dict):
        return True, ""
    # success 布尔，兼容 0/1 和字符串 true/false
    if "success" in data and isinstance(data["success"], (bool, int, float, str)):
        raw = data["success"]
        if isinstance(raw, bool):
            ok_value = raw
        elif isinstance(raw, (int, float)):
            ok_value = raw != 0
        else:
            ok_value = str(raw).strip().lower() in ("1", "true", "yes", "ok", "success")
        return ok_value, "" if ok_value else "success=false"
    for field in ("code", "status", "errcode", "errno"):
        if field in data:
            v = data[field]
            # 数值码：0 或 200 视为成功；字符串：'0'/'200'/'ok'/'success'
            if isinstance(v, bool):
                ok = v
            elif isinstance(v, (int, float)):
                ok = int(v) in (0, 200)
            else:
                sv = str(v).strip().lower()
                ok = sv in ("0", "200", "ok", "success", "true")
            return ok, "" if ok else f"{field}={v}"
    return True, ""


# ---------------- 占位符与请求 ----------------
def _fill(text, values, o_api_key=""):
    if not text:
        return ""
    def repl(m):
        k = m.group(1)
        if k == "o-api-key":
            return o_api_key
        return values.get(k, m.group(0))
    return PLACEHOLDER_RE.sub(repl, text)


def _pairs_to_dict(pairs_json, values, o_api_key=""):
    try:
        pairs = json.loads(pairs_json or "[]")
    except (ValueError, TypeError):
        pairs = []
    out = {}
    for p in pairs:
        key = p.get("key")
        if not key:
            continue
        # 列表型参数的值由本次 combo 提供（values），其 value 字段通常为空，
        # 若照原样加入会用空串覆盖掉 URL/values 里的真实列表值。
        if p.get("is_list"):
            if key in values:
                out[key] = str(values[key])
            continue
        out[key] = _fill(str(p.get("value") or ""), values, o_api_key)
    return out


def build_request(cfg, values=None):
    """根据 Origin 配置 + 本次列表值，构造 httpx 请求参数。"""
    values = values or {}
    o_key = cfg.get("original_key", "")
    url = _fill(cfg.get("original_url", ""), values, o_key)
    params = _pairs_to_dict(cfg.get("params_json", "[]"), values, o_key)
    headers = _pairs_to_dict(cfg.get("headers_json", "[]"), values, o_key)
    cookies = _pairs_to_dict(cfg.get("cookies_json", "[]"), values, o_key)
    url, params = merge_url_params(url, params)
    kwargs = {"headers": headers, "cookies": cookies}
    if params:
        kwargs["params"] = params
    body_mode = cfg.get("body_mode", "none")
    if body_mode == "json" and cfg.get("body"):
        kwargs["content"] = _fill(cfg["body"], values, o_key).encode("utf-8")
        if "content-type" not in {k.lower() for k in headers}:
            kwargs["headers"]["Content-Type"] = "application/json; charset=utf-8"
    elif body_mode == "text" and cfg.get("body"):
        kwargs["content"] = _fill(cfg["body"], values, o_key).encode("utf-8")
    elif body_mode == "binary" and cfg.get("body"):
        kwargs["content"] = _fill(cfg["body"], values, o_key).encode("utf-8")
    return cfg.get("original_method", "GET"), url, kwargs


SENSITIVE_QUERY_KEYS = {
    "key", "api_key", "apikey", "token", "access_key", "accesskey", "secret", "password"
}


def redact_request_url(cfg, values=None):
    """Return (method, endpoint) with secrets removed from the query string."""
    method, url, kwargs = build_request(cfg, values)
    parts = urlsplit(url)
    api_key = str(cfg.get("original_key") or "")
    raw_pairs = parse_qsl(parts.query, keep_blank_values=True)
    for key, value in (kwargs.get("params") or {}).items():
        raw_pairs.append((str(key), str(value)))
    pairs = []
    for key, value in raw_pairs:
        lowered = key.strip().lower()
        if lowered in SENSITIVE_QUERY_KEYS or (api_key and value == api_key):
            continue
        pairs.append((key, value))
    query = unquote(urlencode(pairs, doseq=True))
    endpoint = urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))
    return method, endpoint


def log_upstream_request(cfg, values, status, success, duration_ms, origin=None):
    """Write one UPSTREAM_TRANS request log with secrets removed."""
    user_id = (origin or {}).get("user_id") or cfg.get("user_id")
    if not user_id:
        return
    method, endpoint = redact_request_url(cfg, values)
    if not endpoint:
        endpoint = str((origin or {}).get("original_url") or cfg.get("original_url")
                       or (origin or {}).get("id") or "unknown")
    log_request(
        user_id, (origin or {}).get("id") or cfg.get("id") or "", method, endpoint,
        status, success, duration_ms, "", event_type="UPSTREAM_TRANS",
    )


def do_request(cfg, values=None):
    """发一次请求，返回 (status, headers, cookies, body_text, duration_ms, error)。"""
    method, url, kwargs = build_request(cfg, values)
    timeout = cfg.get("timeout", 10) or 10
    retries = cfg.get("retry", 0) or 0
    started = time.monotonic()
    last_err = ""
    params = kwargs.get("params") or {}
    full_url = url
    if params:
        sep = "&" if "?" in full_url else "?"
        full_url = full_url + sep + urlencode(params, doseq=True)
    req_body = kwargs.get("content") or kwargs.get("data") or kwargs.get("json")
    for attempt in range(retries + 1):
        attempt_started = time.monotonic()
        try:
            with httpx.Client(timeout=timeout, follow_redirects=True) as client:
                resp = client.request(method, url, **kwargs)
            duration = int((time.monotonic() - attempt_started) * 1000)
            record_exchange(
                "TRANS_ORIGIN", user_id=cfg.get("user_id", ""), origin_id=cfg.get("id", ""),
                method=method, url=full_url, request_headers=kwargs.get("headers"),
                request_body=req_body, status=resp.status_code,
                response_headers=dict(resp.headers), response_body=resp.content,
                duration_ms=duration, attempt=attempt + 1,
            )
            return resp.status_code, dict(resp.headers), dict(resp.cookies), resp.text, duration, ""
        except Exception as exc:
            last_err = str(exc)
            record_exchange(
                "TRANS_ORIGIN", user_id=cfg.get("user_id", ""), origin_id=cfg.get("id", ""),
                method=method, url=full_url, request_headers=kwargs.get("headers"),
                request_body=req_body, status=0,
                duration_ms=int((time.monotonic() - attempt_started) * 1000),
                error=last_err, attempt=attempt + 1,
            )
            if attempt < retries:
                time.sleep(0.3 * (attempt + 1))
    duration = int((time.monotonic() - started) * 1000)
    return 0, {}, {}, "", duration, last_err


# ---------------- 数据字段与存储 ----------------
def load_sheet_fields(sheet_id):
    """Load the authoritative field schema owned by Data Sheets."""
    rows = all_rows(
        "SELECT key AS name, json_type, enabled, ordinal AS `order` FROM sheet_fields "
        "WHERE sheet_id = ? ORDER BY ordinal, key",
        (sheet_id,),
    )
    return [dict(row) for row in rows]


def extract_payload(body_text, fields_cfg=None):
    """Extract configured paths and report any structural drift."""
    try:
        data = json.loads(body_text or "{}")
    except (ValueError, TypeError):
        raise ValueError("Response body is not valid JSON")
    if not isinstance(data, dict):
        raise ValueError("Response root must be a JSON object")
    if not fields_cfg:
        pairs = [(key, value) for key, value in iter_terminal_paths(data) if key]
        return [key for key, _ in pairs], dict(pairs), []
    ordered = sorted(fields_cfg, key=lambda f: f.get("order", 0))
    names, payload, drift = [], {}, []
    for field in ordered:
        if not field.get("enabled", True):
            continue
        path = str(field.get("name") or "")
        if not path:
            continue
        try:
            value = resolve_root(data, path)
        except (ValueError, TypeError):
            drift.append({"path": path, "reason": "missing"})
            continue
        expected = str(field.get("json_type") or "")
        actual = classify_json_type(value)
        if expected and actual != expected:
            drift.append({"path": path, "reason": "type", "expected": expected, "actual": actual})
            continue
        payload[path] = value
        names.append(path)
    return names, payload, drift


def expand_combos(combos, cfg, is_pool=False):
    """POOL 表按 fetch_count 展开参数组合；SNAPSHOT 表每组合只请求一次。
    fetch_count 是本轮请求总次数，向下取整均摊，余数由第一个组合承担；
    小于组合数时只取前 N 个。fetch_count=1 表示不干预。
    """
    if not is_pool:
        return list(combos)
    combo_count = len(combos)
    try:
        fetch_count = max(1, min(CARTESIAN_LIMIT, int(cfg.get("fetch_count", 1) or 1)))
    except (TypeError, ValueError):
        fetch_count = 1
    if combo_count == 0 or fetch_count == 1:
        return list(combos)
    if fetch_count >= combo_count:
        per_combo, remainder = divmod(fetch_count, combo_count)
        expanded = []
        for idx, combo in enumerate(combos):
            times = per_combo + (remainder if idx == 0 else 0)
            expanded.extend(dict(combo) for _ in range(times))
        return expanded
    return [dict(combo) for combo in combos[:fetch_count]]


# ---------------- 完整批次采集 ----------------
def collect_batch(origin, cfg_override=None, combos_override=None, on_item=None):
    """只采集不落库（dry-run）：跑完整一轮，把所有请求结果收集在内存返回。

    用于 Save 预检——失败时数据库完全不留痕迹，全成功才由 commit_batch 落库。
    返回 dict: {success, total, failed, errors, items, field_names, payloads}
      items: 每次请求的 {combo, status, success, error, duration}
      payloads: 成功请求的 {combo, data}（按字段配置过滤后）
    """
    cfg = dict(cfg_override) if cfg_override else dict(origin)
    if combos_override is None:
        pairs, err = normalize_pairs(json.loads(cfg.get("params_json", "[]")))
        if err:
            return {"success": False, "total": 0, "failed": 0, "errors": [err], "warnings": [], "items": [], "payloads": [], "field_names": []}
        combos, err = expand_combinations(pairs)
        if err:
            return {"success": False, "total": 0, "failed": 0, "errors": [err], "warnings": [], "items": [], "payloads": [], "field_names": []}
    else:
        combos = list(combos_override)

    sheet_id = origin.get("sheet_id") or cfg.get("sheet_id") or ""
    sheet_row = one("SELECT mode, list_path FROM data_sheets WHERE id = ?", (sheet_id,))
    is_pool = bool(sheet_row and sheet_row["mode"] == "POOL")
    combos = expand_combos(combos, cfg, is_pool)

    fields_cfg = load_sheet_fields(sheet_id)
    list_path = str(sheet_row["list_path"] or "").strip() if sheet_row else ""
    can_expand = bool(is_pool and list_path)
    gap = float(cfg.get("request_interval", 0) or 0)
    ok_count, fail_count, errors, warnings, items, payloads = 0, 0, [], [], [], []
    field_names = []

    for idx, combo in enumerate(combos):
        status, headers, cookies, body, duration, net_err = do_request(cfg, combo)
        biz_err = ""
        if net_err:
            success = False
        else:
            try:
                success, biz_err = judge_success(status, body or "")
            except (ValueError, TypeError) as exc:
                success, biz_err = False, str(exc)
        err_msg = net_err or biz_err
        log_upstream_request(cfg, combo, status, success, duration, origin)
        item = {"combo": combo, "status": status, "success": success,
                "error": err_msg, "duration": duration}
        items.append(item)
        if on_item:
            on_item(item, len(items))
        if success:
            ok_count += 1
            if can_expand:
                try:
                    parsed = json.loads(body or "{}")
                except (ValueError, TypeError) as exc:
                    success = False
                    fail_count += 1
                    errors.append({"params": combo, "error": str(exc), "status": status})
                    continue
                from .pool import extract_records
                records, expand_warnings = extract_records(parsed, list_path, fields_cfg)
                if not records:
                    warnings.append({"params": combo, "error": "List path produced no records",
                                     "status": status, "detail": expand_warnings})
                    items[-1]["error"] = "List path produced no records"
                else:
                    if not field_names:
                        field_names = [str(f.get("name") or "") for f in fields_cfg if f.get("enabled", True)]
                    for record in records:
                        payloads.append({"combo": combo, "data": record})
                    for item_warning in expand_warnings:
                        warnings.append({"params": combo, "status": status, **item_warning})
            else:
                try:
                    names, payload, drift = extract_payload(body, fields_cfg)
                except (ValueError, TypeError) as exc:
                    success = False
                    fail_count += 1
                    errors.append({"params": combo, "error": str(exc), "status": status})
                    continue
                if drift:
                    paths = ", ".join(item["path"] for item in drift)
                    warning = {"params": combo, "error": f"Upstream JSON drift: {paths}",
                               "status": status, "drift": drift}
                    warnings.append(warning)
                    items[-1]["error"] = warning["error"]
                    items[-1]["drift"] = drift
                if payload:
                    if not field_names:
                        field_names = names
                    payloads.append({"combo": combo, "data": payload})
        else:
            fail_count += 1
            errors.append({"params": combo, "error": err_msg, "status": status})
        if gap > 0 and idx < len(combos) - 1:
            time.sleep(gap)

    return {"success": fail_count == 0, "total": len(combos), "failed": fail_count,
            "errors": errors, "warnings": warnings, "items": items,
            "payloads": payloads, "field_names": field_names}


def _batch_key(origin, cfg, triggered_by):
    keys = ("original_url", "original_method", "original_key", "params_json",
            "headers_json", "cookies_json", "body_mode", "body", "encoding",
            "timeout", "retry", "request_interval", "frequency", "days_json",
            "times_json", "sheet_id")
    raw = {key: cfg.get(key, "") for key in keys}
    raw["fields"] = cfg.get("fields") or []
    digest = hashlib.sha256(
        json.dumps(raw, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]
    return f"{triggered_by}:{origin.get('id', '')}:{digest}:{utcnow()[:16]}"


def commit_batch(origin, cfg, collected, triggered_by="PRECHECK", batch_key=""):
    """Commit one collection batch atomically into the chosen Data Sheet."""
    batch_id = new_id()
    key = batch_key or _batch_key(origin, cfg, triggered_by)
    sheet_id = origin["sheet_id"]
    db = get_db()
    existing = one("SELECT id FROM fetch_batches WHERE batch_key = ?", (key,))
    if existing:
        return {"batch_id": existing["id"], "sheet_id": sheet_id, "skipped": True}

    sheet = one("SELECT mode, dedupe_fields_json FROM data_sheets WHERE id = ?", (sheet_id,))
    is_pool = bool(sheet and sheet["mode"] == "POOL")
    try:
        dedupe_fields = json.loads(sheet["dedupe_fields_json"] or "[]") if is_pool else []
    except (TypeError, ValueError):
        dedupe_fields = []
    inserted = 0
    duplicates = 0
    try:
        db.execute(
            "INSERT INTO fetch_batches (id, batch_key, origin_id, user_id, triggered_by, started_at, total, success, failed, finished_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (batch_id, key, origin["id"], origin["user_id"], triggered_by, utcnow(), collected["total"],
             collected["total"] - collected["failed"], collected["failed"], utcnow()),
        )
        for item in collected["items"]:
            params_json, params_key = canonical_params(item["combo"])
            db.execute(
                "INSERT INTO fetch_logs (batch_id, origin_id, params_used, status, success, error, duration_ms, fetched_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (batch_id, origin["id"], params_json, item["status"],
                 1 if item["success"] else 0, item["error"], item["duration"], utcnow()),
            )
        now = utcnow()
        for payload in collected["payloads"]:
            params_json, params_key = canonical_params(payload["combo"])
            data_json = json.dumps(payload["data"], ensure_ascii=False)
            if is_pool:
                from .pool import content_hash, POOL_SLOT_CAPACITY
                digest = content_hash(payload["data"], dedupe_fields)
                if not digest:
                    duplicates += 1
                    continue
                max_slot = one(
                    "SELECT COALESCE(MAX(slot), 0) AS n FROM data_rows WHERE sheet_id = ? AND slot IS NOT NULL",
                    (sheet_id,),
                )["n"]
                if max_slot >= POOL_SLOT_CAPACITY:
                    duplicates += 1
                    continue
                cur = db.execute(
                    "INSERT OR IGNORE INTO data_rows "
                    "(sheet_id, batch_id, data_json, params_json, params_key, params_used, fetched_at, content_hash, write_time, slot) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (sheet_id, batch_id, data_json, params_json, params_key, params_json, now,
                     digest, now, max_slot + 1),
                )
                if cur.rowcount == 1:
                    inserted += 1
                else:
                    duplicates += 1
            else:
                db.execute(
                    "INSERT INTO data_rows (sheet_id, batch_id, data_json, params_json, params_key, params_used, fetched_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (sheet_id, batch_id, data_json, params_json, params_key, params_json, now),
                )
        db.commit()
    except Exception:
        db.rollback()
        raise
    result = {"batch_id": batch_id, "sheet_id": sheet_id}
    if is_pool:
        result.update(inserted=inserted, duplicates=duplicates)
    return result


def run_batch(origin, triggered_by="SCHEDULE", cfg_override=None, save_data=True, batch_key=""):
    """执行完整一轮采集并落库（定时任务/手动触发用）。"""
    collected = collect_batch(origin, cfg_override)
    if not save_data:
        return collected
    committed = commit_batch(
        origin, cfg_override or dict(origin), collected, triggered_by, batch_key=batch_key
    )
    return {**collected, **committed}



def fetch_preview(cfg, user_id=""):
    """Fetch Data：只发列表第一个值，返回字段预览（不入库）。"""
    pairs, err = normalize_pairs(json.loads(cfg.get("params_json", "[]")))
    if err:
        return {"ok": False, "error": err}
    values = {}
    for p in pairs:
        values[p["key"]] = p["items"][0] if p["is_list"] else p["value"]
    status, headers, cookies, body, duration, net_err = do_request(cfg, values)
    try:
        success, biz_err = judge_success(status, body or "")
    except (ValueError, TypeError) as exc:
        success, biz_err = False, str(exc)
    if user_id:
        log_upstream_request({**cfg, "user_id": user_id}, values, status, success, duration)
    if net_err:
        return {"ok": False, "error": net_err, "status": status}
    try:
        names, data, drift = extract_payload(body, cfg.get("fields"))
    except (ValueError, TypeError) as exc:
        return {"ok": False, "error": str(exc), "status": status}
    return {
        "ok": True, "success": success, "biz_error": biz_err,
        "status": status, "fields": names, "data": data, "drift": drift,
        "headers": headers, "cookies": cookies, "duration_ms": duration,
    }
