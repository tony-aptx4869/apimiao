# 源 API 完整交换记录方案

## 目标

单独记录每次对源 API 的完整请求与响应，包括 URL、请求头、请求体、响应状态、响应头、响应体与耗时。用于排查上游限流（如响应体业务码 `code:429`）等问题，不改变现有 `request_logs` 的轻量统计口径。

## 数据形态

一条记录对应**一次实际 HTTP 尝试**。重试的每一轮各记一条，缓存命中不记（未请求源 API）。

### 文件存储

`data/upstream_exchanges/YYYY-MM-DD.jsonl`，UTC 日期分片，每行一条完整 JSON：

| 字段 | 说明 |
| --- | --- |
| `created_at` | UTC 秒级时间戳 |
| `source` | `PROXY` 或 `TRANS_ORIGIN` |
| `user_id` / `api_id` / `origin_id` | 归属标识，按来源留空 |
| `attempt` | 第几次尝试，从 1 起 |
| `method` / `url` | 请求方法与完整 URL（query 已脱敏） |
| `request_headers` / `request_body` / `request_body_encoding` | 请求头（已脱敏）、请求体、`text` 或 `base64` |
| `response_status` / `response_headers` / `response_body` / `response_body_encoding` | 响应状态、响应头（已脱敏）、响应体、`text` 或 `base64` |
| `duration_ms` / `error` | 本次尝试耗时与异常文本 |

非 UTF-8 字节与二进制响应以 base64 保存并标记 `base64`，文本原样保存为 `text`。响应体不截断。

### SQLite 索引

`upstream_exchanges` 表存可查询元数据与文件偏移 `file_name` + `file_offset`。按 `seek(file_offset)` 读一行即可取得完整交换内容，无需全文件扫描。

索引：`created_at`、`(api_id, created_at)`、`(origin_id, created_at)`、`(status, created_at)`。

### 脱敏规则

- Header 名称匹配 `authorization|x-api-key|api-key|token|cookie|secret|password|x-auth` 时，值替换为 `前4位****后4位`；长度不超过 8 时替换为 `***`。
- URL query 参数名匹配 `key|token|secret|password|sig|signature|auth` 时同样处理。
- 其余字段完整保留，不做业务内容裁剪。

### 写入点

- `app/api/proxy.py` 的代理转发循环：成功与每次异常各记一条。
- `app/api/trans_origin.py` 的 `do_request`：成功与每次异常各记一条。
- 两处均通过 `app/upstream_exchange.py:record_exchange` 写入；记录失败静默跳过，不影响主请求链路。

### 并发与保留

- JSONL 追加写使用 `fcntl.flock` 独占锁，适配 gunicorn 多 worker。
- 保留 **60 天**。每次写入时按 UTC 日期检查，每天最多清理一次：删除 `YYYY-MM-DD` 早于截止日的分片文件与对应索引行。
- 目录路径来自 `config.UPSTREAM_EXCHANGE_DIR`，默认 `data/upstream_exchanges`。

## 查询示例

按状态码查索引，再读完整内容：

```python
import json, sqlite3
from pathlib import Path
from config import UPSTREAM_EXCHANGE_DIR

c = sqlite3.connect("data/apimiao.db")
c.row_factory = sqlite3.Row
for row in c.execute("SELECT * FROM upstream_exchanges WHERE status = 429 ORDER BY created_at DESC LIMIT 10"):
    with (UPSTREAM_EXCHANGE_DIR / row["file_name"]).open(encoding="utf-8") as f:
        f.seek(row["file_offset"])
        exchange = json.loads(f.readline())
    print(exchange["created_at"], exchange["url"], exchange["response_body"][:300])
```

按响应体业务码筛选需读文件行，例如检索 `code:429` 或 `currentRequests`。

## 容量

以生产近期观测约 1,100 次上游请求/天估算，60 天约 6.6 万条。响应体平均 2 KB 时约 130 MB；若含大体积二进制响应，占用按实际响应体积线性增长。可按磁盘情况调整 `RETENTION_DAYS`。
