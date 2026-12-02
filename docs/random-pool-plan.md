# TRANS User API 随机内容池模式 — 实现方案

## 目标

新增一种 TRANS User API 模式，用于优美诗词、美句、名言警句等非时效内容。与油价快照模式的区别：数据条目相对固定、持续累积、每次请求返回一条。

五个需求点：

1. 数据表仍由 TRANS Origin 采集。源 API 每次随机返回一条。
2. 一轮采集发送 N 次请求，间隔可配，以累积不同条目。
3. 成功后先判重，不存在才入库，记录写入时间。
4. 用户请求必须传 `date=2026-12-02`，省略返回 400。
5. 用确定性算法固定返回某条，同一日期结果稳定；空池返回 `[]`。

## 现状（已核对源码）

| 事实 | 位置 |
| --- | --- |
| Origin 采集按 `params` 笛卡尔积组合逐次请求，`request_interval` 已实现 | `app/api/trans_origin.py:312-373` |
| `collect_batch` 只采集不落库，`commit_batch` 原子落库 | `app/api/trans_origin.py:312`, `:394` |
| `data_rows` 无内容 hash、无唯一约束。每批每条都插入，`fetched_at` 为写入时间 | `app/db.py:144-152`, `app/api/trans_origin.py:421` |
| `batch_key` 幂等只到分钟粒度，同一分钟内重复批次会跳过 | `app/api/trans_origin.py:381-392` |
| `latest_rows` 按 `params_key` 分组取最新一条作为「当前值」 | `app/api/snapshot.py:7-33` |
| `execute_query` 要求至少一个 filter 参数，否则 `MISSING_FILTER` | `app/api/trans_user.py:73-78` |
| `query_config_v2` 描述 sheets/filters/projections/joins，存于 `trans_apis` | `app/api/query_spec.py:64`, `app/db.py:204-225` |
| `/t/<endpoint>` 合并 query、JSON body、URL 占位符为 `request_params` 后交给 `execute_query` | `app/api/proxy.py:336-387` |
| `row_retention_days` 会按 `fetched_at` 删除旧行 | `app/db.py:740-752` |

结论：采集链路、参数合并、鉴权限流、网关路由都可复用。缺的是「内容判重 + 池内选一条 + 日期确定性」。

## 数据形态

在 `data_rows` 上引入一种新用途，由 `data_sheets.mode` 区分，不新建平行表。

**Data Sheet 增加一列**

```
data_sheets.mode  TEXT NOT NULL DEFAULT 'SNAPSHOT'
```

取值：`SNAPSHOT`（现有行为）或 `POOL`（新模式）。现有的所有 sheet 保持 SNAPSHOT，零迁移风险。

**data_rows 增加两列**

```
data_rows.content_hash  TEXT
data_rows.write_time    TEXT
data_rows.slot          INTEGER
```

- `slot`：池内永久槽位号。条目首次入库时分配，删除后不回收、不复用。做法二用它做日期映射的锚点。

- `content_hash`：对成功响应按字段配置提取后的 payload 做规范化 SHA-256（键排序、去空白、UTF-8）。判重依据。
- `write_time`：首次写入时间。与 `fetched_at` 区分。`fetched_at` 是采集批次时间，快照模式依赖它；`write_time` 是池条目入库时间，不受后续重复采集影响。

**唯一索引（仅对 POOL 生效）**

SQLite 不支持带条件的唯一索引，用生成列或应用判重。方案选应用判重 + 部分索引：

```
CREATE UNIQUE INDEX IF NOT EXISTS idx_rows_pool_hash
  ON data_rows(sheet_id, content_hash)
  WHERE content_hash IS NOT NULL;
```

SNAPSHOT 行的 `content_hash` 恒为 NULL，不参与唯一约束。POOL 行的 hash 非空，数据库层兜底判重。

**Origin 增加三个字段**

```
trans_origins.fetch_count        INTEGER NOT NULL DEFAULT 1
trans_origins.fetch_interval_ms  INTEGER NOT NULL DEFAULT 0
```

`fetch_count` 是本轮采集的**请求总次数**（1 到 `cartesian_limit`，默认 10000）。每组合请求次数 = `floor(fetch_count / 组合数)`，余数全部由**第一个参数组合**承担，实际请求数恰好等于设定值。总次数少于组合数时，只请求前 `fetch_count` 个组合各一次。`fetch_count=1` 是默认值，表示不干预，保持原有「每组合一次」行为。`fetch_interval_ms` 是请求间隔毫秒（0-60000）。两者与现有 `request_interval`（秒，用于参数组合间）语义不同。

复用现有 `request_interval` 也能实现，但会与参数组合间间隔混淆。两个字段各自独立，界面上分开标注。

**Trans User API 增加一列**

```
trans_apis.response_mode  TEXT NOT NULL DEFAULT 'LIST'
```

取值：`LIST`（现有）或 `PICK_ONE`（新模式）。

## 工作流程

### A. 采集（Origin → Pool）

沿用 `run_batch`，在 POOL 模式下改变组合展开与落库判重：

```
Origin 配置 (sheet.mode=POOL, fetch_count=N, fetch_interval_ms=M)
  → 每个参数组合重复 N 次请求，间隔 M 毫秒
  → 每次成功响应按 sheet_fields 提取 payload
  → content_hash = SHA256(canonical_json(payload))
  → INSERT OR IGNORE data_rows(sheet_id, content_hash, write_time, ...)
  → 统计 inserted / duplicates / failed
```

判重放在 `commit_batch` 内，逐条 `INSERT OR IGNORE`，用 `changes()` 统计真实新增。整个批次仍在事务内，失败回滚。返回给前端的 `run_batch` 结果增加 `inserted` 与 `duplicates` 两个计数字段。

幂等性：`batch_key` 现有的分钟粒度去重保留。同一分钟重复触发会整批跳过，避免重复请求；手动强制重新采集可传新的 `batch_key`。

### B. 用户请求（Gateway → 一条）

`/t/<endpoint>` 的请求参数已经合并为 `request_params`。在 `execute_query` 中按 `response_mode` 分支：

**`PICK_ONE` 且无 `date`**

```
SELECT ... FROM data_rows
WHERE sheet_id = ? AND content_hash IS NOT NULL
ORDER BY RANDOM() LIMIT 1
```

返回单条。为兼容现有响应结构，返回单元素数组还是对象由 `output_tree` 的根节点决定：根节点是 object 则返回对象，是 array 则返回单元素数组。

**`PICK_ONE` 且 `date=YYYY-MM-DD`**

先校验日期格式与有效性，非法日期返回 400。

确定性算法选 `hash(date | row_id)`：

```
candidates = 该 sheet 全部 POOL 行的 id，升序
pick = min(candidates, key=lambda id: sha256(f"{date}|{id}").hexdigest())
```

原型实测结果（4 条候选）：

| 日期 | hash(date\|row_id) | date序数 % N |
| --- | --- | --- |
| 2026-12-02 | 3 | 1 |
| 2026-12-03 | 3 | 2 |
| 2026-12-04 | 1 | 3 |
| 新增第 5 条后，12-02 | 3（不变） | 3（漂移） |

`hash` 方案在增删条目后对**未被删除的 id 保持稳定**，符合「数据会定期增删，但同一天应固定返回同一条」的意图。取模方案在条目数变化时结果漂移，弃用。

两种都保证同一日期同一数据集结果一致。`hash` 不保证同一天内不同日期结果不同——原型里 12-02 和 12-03 都选了 id 3。若需要相邻日期尽量分散，可改为 `sha256(date|sheet_id|row_id)` 并在候选排序上按 hash 值全序排列，但复杂度不值得。

### C. filter 参数

现有 `execute_query` 强制要求 filter 参数。POOL 模式没有过滤需求，需豁免：

```
if api.response_mode == 'PICK_ONE':
    跳过 MISSING_FILTER 检查
else:
    保持现有行为
```

`date` 是 POOL 模式的专用参数，不进入 `spec.filters`。校验后直接传给选择函数。

### 做法二的防撞车：固定槽位

做法二要保证「每天一条不重复」，就离不开「日序对某个数取模」。漂移的根源是这个数用了**当前条目数 N**，增删时 N 变化，全体日期跟着错位。

原型实测（10 条，12-01 至 12-10）：

| 机制 | 基线 | 加一条 | 删 id=3 |
| --- | --- | --- | --- |
| 日序 % 当前条目数 | 10/10 不重复 | 前 10 天不变 | 从 12-03 起全体漂移，12-10 撞车 |
| hash(date\|id) 取最小 | 7/10 不重复 | 不变 | 6/10 不重复 |
| 固定 hash 顺序取第 k 个 | 10/10 不重复 | 12-05 起漂移 | 全体漂移 |
| **固定槽位 + 删除留空** | 10/10 不重复 | 不变 | **仅被删那天变空，其余 9 天不变** |

选**固定槽位 + 删除留空**：

1. 条目首次入库分配 `slot`，取当前 `MAX(slot)+1`。删除后槽位留空，永不复用。
2. 日期映射：`slot = (date_ordinal - BASE) % CAPACITY + 1`，`CAPACITY` 固定（取 365 或更大）。
3. 查 `data_rows` 中 `slot` 等于该值的**仍存在**条目。
4. 槽位空了返回空结果（兜底见下），不做顺延。原型验证顺延会波及后续日期，反而制造新的漂移。

代价：删除一条内容，只有它对应的那天受影响。这是可接受的最小影响面。

空槽兜底三选一，建议第一种：

- 返回 `[]`。调用方按空内容处理，最简单，不污染其他日期。
- 回退到当天随机取一条。当天结果不再稳定，但内容不缺。
- 回退到 `hash(date|row_id)` 的结果。可能撞车，但保证有内容。

`CAPACITY` 必须固定且不随条目数变化。若池子规模增长超过 `CAPACITY`，新增条目会与旧槽位冲突。设 `CAPACITY=10000` 并在分配时校验 `slot <= CAPACITY`，超出则拒绝入库并提示。

## 前端改动

**Trans Origin 表单**（`trans_origin_form.html`）

在采集设置区增加「请求总次数」和「请求间隔（毫秒）」。保存时写入 `fetch_count`、`fetch_interval_ms`。总次数按组合数向下取整均摊，余数不分配。

**Data Sheet 表单**（`data_sheets_form.html`）

增加模式选择：快照 / 内容池。选内容池时提示「同一条内容只存一次，用户请求必须传 date」。

**Trans User 表单**（`trans_user_form.html`）

增加响应模式选择：列表 / 取一条。选「取一条」时显示日期参数说明：`?date=YYYY-MM-DD` 固定返回。

## 不在本方案范围

- 不新建表，不改现有 SNAPSHOT 行为。
- 不改 API Key 鉴权、限流、日志。这些在 `/t/` 网关层已统一处理。
- 不改 Proxy API 路径。
- 不做内容相似度判重，只做完全相同的规范化 hash 判重。
- `date` 的时区按日期字符串本身处理，不做 UTC 换算。

## 实施顺序

按可验证单元拆分，每步单独验证后再下一步：

1. Schema 迁移：加 7 列 + 部分唯一索引。验证：迁移脚本在库副本上跑通，现有 SNAPSHOT 行 `content_hash` 与 `slot` 为 NULL。
2. POOL 采集：Origin 表单字段 + `_payload_config` + `collect_batch` 重复请求 + `commit_batch` 判重。验证：本地 JSON 上游返回固定条目，重复采集后 `data_rows` 只有一行，`inserted=1 duplicates=N`。
3. PICK_ONE 查询：`response_mode` + 必传 date + 固定槽位确定性。验证：同一 date 连续 10 次返回同一条；新增无关条目后仍返回同一条；省略 date 返回 400。
4. 前端表单三处。验证：UI 能保存并回显新字段。
5. 回归：现有 8 套脚本全绿，`verify-apimiao` 加一条 POOL journey。

## 已定决策（2026-12-02 实现）

| 决策 | 结论 |
| --- | --- |
| 日期算法 | 固定槽位 + 删除留空。条目首次入库分配 `slot`，日期对固定容量 10000 取模，删除后槽位不复用 |
| 空槽兜底 | 返回 `[]`。不回退随机，不回退 hash |
| 判重粒度 | 用户在 Data Sheet 表单指定字段（逗号分隔），留空用全部字段。`content_hash` 对指定字段做规范化 SHA-256 |
| `fetch_count` 上限 | 1 到 `cartesian_limit`（`config.py:141`，默认 10000，生产显式配 10000）。语义为请求总次数，按组合数向下取整均摊，余数由第一个组合补齐；`fetch_count=1` 保持原行为 |
| `fetch_interval_ms` | 0-60000 毫秒，仅在没有 `request_interval` 时生效 |

## 实现状态

已实现并通过回归。改动文件：

- schema 与迁移：`app/db.py`
- 纯逻辑：`app/api/pool.py`（`content_hash`、`slot_for_date`）
- 采集：`app/api/trans_origin.py`、`app/api/trans_origin_routes.py`
- 查询：`app/api/trans_user.py`、`app/api/trans_user_routes.py`、`app/api/proxy.py`
- 数据表读写：`app/data_sheets/service.py`
- 三处表单：Data Sheet / Origin / Trans User 的模板与 JS
- 回归：`scripts/check_pool.py`（11 个用例）

验证：9 套回归全绿；端到端实测采集 5 次请求 → 3 条入库 2 条判重；同一日期连续 5 次返回同一条；删除某槽位只影响该日期，其他日期不变；省略日期、非法日期、空槽分别返回 400、400、`[]`。

## 原则选择说明

Model the Domain 让我用 `mode` 枚举区分 SNAPSHOT 与 POOL，而不是在采集和查询里散布 `if sheet_is_pool` 判断。Boundary Discipline 让日期校验和 payload 规范化 hash 各在边界函数内完成，查询核心只接收已校验的日期和 id 列表。Make Operations Idempotent 让判重落在数据库唯一索引上，重复运行收敛到同一行，不依赖「这次是否跑过」的记忆。
