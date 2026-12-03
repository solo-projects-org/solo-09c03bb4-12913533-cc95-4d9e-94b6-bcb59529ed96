# 船端海冰浓度缓存服务（FastAPI + SQLite + Docker Compose）

调查船在船端缓存航线附近的海冰浓度：服务端按 **UTC 日**接收整日整数格点 CSV
（整数经纬度 + 整数浓度，空值为缺测），同日可换版，**发布失败继续供旧版**；
船端首次按纬度闭区间 + 经度半开弧取全量实测格与**回执**，之后带旧回执换日期、
移动取数窗口时，服务端只返回把旧缓存更新到本次结果所需的
**新增（add）/ 改值（update）/ 移除（remove）** 记录与新回执。

- 技术栈：FastAPI 0.115、Uvicorn 0.34、SQLite（标准库 `sqlite3`，WAL）、Docker Compose
- 规范路径前缀：`/api/v1`；交互式文档：`http://127.0.0.1:8080/docs`

---

## 1. 需求到实现的对应

| 需求 | 实现 |
| --- | --- |
| FastAPI + SQLite 接收整日 CSV | `POST /api/v1/archives`，支持 multipart 上传 `file`、原始 CSV 体（`?date=`）、JSON `{date, csv}` 三种方式 |
| 整数经纬度和浓度，空值为缺测 | 严格整数解析；浓度空串 → `NULL` 存库，不进入“实测格”结果；`0` 是有效实测值（无冰），正常返回 |
| 按 UTC 日发布 | 日期参数 `YYYY-MM-DD` 校验为真实日历日；所有时间戳为 UTC（`...Z`） |
| 同日可换版 | 每次成功上传在同一事务内 `version_no+1` 并切换 `day_heads` 指针；版本与格点永久保留、不可变 |
| 失败继续供旧版 | CSV 解析/校验在事务外完成，行错误、同格冲突一律整文件拒绝（400）；发布事务失败回滚，日指针不动 |
| 经度相差 360° 是同一格 | 入库与窗口匹配均做 `lon % 360` 归一化到 `[0,360)`；`360≡0`、`-10≡350` |
| 提交日期、纬度闭区间、西端、向东跨度 1～360 整度 | `date,lat_min,lat_max,west,span`；纬度闭区间 `[lat_min,lat_max]`（限 -90..90）；`span∈[1,360]` 整数 |
| 经度含西端、不含东端 | 包含整数经度 `west, west+1, …, west+span-1`（逐一归一化），共 `span` 格；例：`west=350,span=20` → `{350..359,0..9}`，原始东端 `370≡10` 不含 |
| 首次返回窗口内实测格和回执，0 表示无冰 | 无 `receipt` → `mode:"snapshot"`，返回 `cells`（含浓度 0）+ 不透明回执 `rcpt_…` |
| 带旧回执可换日期和窗口，只返回新增/改值/移除 + 新回执 | 有 `receipt` → `mode:"delta"`，`changes:[{op:"add"|"update"|"remove",lat,lon,concentration?}]` + `summary` + 新回执 |
| 旧日档即使已换版，仍以当时实领数据为准 | 回执行持久化 `version_id + 窗口 + 快照哈希`；增量基准**始终**从回执钉住的不可变版本重算，与该日当前版本无关；回执可重复使用 |
| 一次响应只用一份已发布的目标日档 | 目标数据只取自请求日期 `day_heads` 指向的那一份 archive；`base` 仅用于增量基准并在响应中明确标注 |
| Docker Compose 启动 + 附试跑请求 | `Dockerfile` + `docker-compose.yml`（命名卷持久化、健康检查、非 root）；`scripts/trial.sh` 与 `scripts/self_test.py` |

---

## 2. 快速开始

### 方式 A：Docker Compose（交付的标准启动方式）

```bash
# 在仓库根目录 /workspace
docker compose up --build -d
docker compose ps                 # 等待 healthcheck = healthy
curl -s http://127.0.0.1:8080/healthz
```

- 服务端口：`8080`（宿主）→ `8080`（容器），可用 `BASE`/compose 端口映射调整。
- 数据持久化：SQLite 文件位于容器内 `/data/ice.db`，挂载到命名卷 `sea-ice-data`；
  容器重建后日档、版本、回执仍在。
- 日志：`docker compose logs -f ice-api`；停止：`docker compose down`（加 `-v` 会删除数据卷）。

### 方式 B：本机直接运行（已在本环境实测）

```bash
python3 -m pip install -r requirements.txt
python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8080
```

数据库默认落在 `./data/ice.db`（可用环境变量 `DB_PATH` 覆盖），首次启动自动建表。

### 试跑请求

```bash
# 服务启动后，一键走完整流程（上传样例 → 首取 → 坏文件保旧 → 换版 → 回执增量 → 换窗 → 空增量 → 列表）
bash scripts/trial.sh
# 也可指定地址：
BASE_URL=http://127.0.0.1:8080 bash scripts/trial.sh
```

样例数据在 `samples/`：`ice_2026-12-01_v1.csv`、`ice_2026-12-01_v2.csv`、
`ice_2026-12-02_v1.csv`、`ice_bad.csv`（故意含 2 处错误）。

---

## 3. API 契约

### 3.1 上传整日 CSV：`POST /api/v1/archives`

三种等价提交方式：

```bash
# ① multipart（推荐，对应“上传 CSV 文件”）
curl -X POST http://127.0.0.1:8080/api/v1/archives \
  -F "date=2026-12-01" \
  -F "file=@samples/ice_2026-12-01_v1.csv;type=text/csv"

# ② 原始 CSV 体 + 日期查询参数
curl -X POST "http://127.0.0.1:8080/api/v1/archives?date=2026-12-02" \
  -H "Content-Type: text/csv; charset=utf-8" \
  --data-binary @samples/ice_2026-12-02_v1.csv

# ③ JSON
curl -X POST http://127.0.0.1:8080/api/v1/archives \
  -H "Content-Type: application/json" \
  -d '{"date":"2026-12-01","csv":"lat,lon,concentration\n70,350,3\n72,360,11\n73,355,"}'
```

CSV 表头别名（大小写/空格/`°`/括号不敏感）：

- 纬度：`lat` / `latitude` / `lat_deg` / `纬度` …
- 经度：`lon` / `longitude` / `lng` / `lon_deg` / `经度` …
- 浓度：`concentration` / `conc` / `sic` / `ice` / `浓度` / `海冰浓度` / `密集度` …

无表头时按列序 `纬度,经度,浓度` 解析；编码自动尝试 UTF-8（含 BOM）与 GB18030。
成功响应 `201`：

```json
{
  "ok": true,
  "date": "2026-12-01",
  "version": 1,
  "version_id": 5,
  "current": true,
  "source_filename": "ice_2026-12-01_v1.csv",
  "content_sha256": "2fedb852…",
  "counts": {"raw_rows": 17, "grid_cells": 17, "measured": 16, "missing": 1},
  "published_at": "2026-12-02T19:21:06Z"
}
```

失败响应（不发布、不换指针）示例：

```json
{"error":{"code":"CSV_INVALID","message":"CSV 存在 2 处问题，整文件拒绝发布；当前日档继续提供旧版本",
 "details":{"errors":[{"line":3,"reason":"invalid literal for int() ...: '35a'",
                      "raw":["70","35a","5"]},
                     {"line":5,"reason":"纬度 99 超出 [-90,90]","raw":["99","356","12"]}],
          "error_count":2}}}
```

错误码：`MISSING_DATE` / `INVALID_DATE` / `CSV_EMPTY` / `CSV_TOO_LARGE(413)` /
`CSV_ENCODING` / `CSV_HEADER_MISSING_COLUMNS` / `CSV_INVALID` / `NO_FILE` / `BAD_JSON` / `NO_CSV`。

### 3.2 取数 / 增量：`GET /api/v1/ice`

查询参数：

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| `date` | 是 | 目标 UTC 日 `YYYY-MM-DD`，取该日**当前已发布版本** |
| `lat_min` | 是 | 纬度闭区间下端（整数，-90..90） |
| `lat_max` | 是 | 纬度闭区间上端（整数，-90..90），需 `>= lat_min` |
| `west` | 是 | 西端经度（整数，任意值，按 360 归一化；如 `350`、`-180`、`360`） |
| `span` | 是 | 向东跨度整度数 `1..360` |
| `receipt` | 否 | 旧回执；不带 = 首次全量快照；带 = 增量 + 新回执 |

常用别名路径：`GET /ice`、`GET /api/ice`（与 `/api/v1/ice` 等价）；
上传别名 `POST /api/v1/ingest`。

**首次快照**（样例：`date=2026-12-01&lat_min=70&lat_max=75&west=350&span=20`，窗口跨 360）：

```bash
curl -s "http://127.0.0.1:8080/api/v1/ice?date=2026-12-01&lat_min=70&lat_max=75&west=350&span=20"
```

```json
{
  "mode": "snapshot",
  "date": "2026-12-01", "version": 1, "version_id": 5,
  "window": {"lat_min": 70, "lat_max": 75, "west": 350, "span": 20,
             "west_normalized": 350, "east_end_exclusive": 370,
             "longitude_count": 20,
             "longitudes": [350,351,352,353,354,355,356,357,358,359,
                            0,1,2,3,4,5,6,7,8,9]},
  "count": 11,
  "cells": [
    {"lat": 70, "lon": 350, "concentration": 3},
    {"lat": 70, "lon": 9, "concentration": 4},
    {"lat": 71, "lon": 350, "concentration": 22},
    {"lat": 72, "lon": 0, "concentration": 11},
    {"lat": 74, "lon": 352, "concentration": 0}
  /* …共 11 格；注意 369→lon 9、360→lon 0、-10→lon 350；
     (70,370→10) 东端不含、(70,349) 西端外、(73,355) 缺测均不出现 */],
  "receipt": "rcpt_nT7ZIstqidvURtFzJjJtqhrjyFkRfEFR"
}
```

**带旧回执换版/换窗**（R1 钉住 2026-12-01 v1；随后该日已发布 v2）：

```bash
curl -s "http://127.0.0.1:8080/api/v1/ice?date=2026-12-01&lat_min=70&lat_max=75&west=350&span=20&receipt=rcpt_<R1>"
```

```json
{
  "mode": "delta",
  "date": "2026-12-01", "version": 2, "version_id": 6,
  "window": { "...": "同请求窗口" },
  "base_receipt": "rcpt_nT7ZI…",
  "base": {"receipt": "rcpt_nT7ZI…", "date": "2026-12-01", "version_id": 5,
           "window": {"west": 350, "span": 20, "...": "R1 当时窗口"}},
  "changes": [
    {"op": "add",    "lat": 70, "lon": 352, "concentration": 8},
    {"op": "update", "lat": 70, "lon": 350, "concentration": 9},
    {"op": "remove", "lat": 72, "lon": 355}
  ],
  "summary": {"added": 1, "updated": 1, "removed": 1, "change_count": 3, "result_count": 11},
  "receipt": "rcpt_fmhjVyU8wzBYBF6XENdbpls9JZE7Xxmp"
}
```

上例中目标是当前 v2（`version_id=6`），而增量基准是 R1 实领的 v1（`base.version_id=5`）
——即使 2026-12-01 已换版，旧缓存基准仍以当时实领数据为准。

**换日期 + 移窗口**（用上面的新回执 R2 请求 2026-12-02、纬度 [71,76]、`west=352,span=30`）
实测返回 `summary = {added:11, updated:4, removed:5, change_count:20, result_count:17}`，
覆盖：新纬度带 76、新弧段经度 20..21 等新增；跨日同格改值（如 `(72,0):11→13`）；
滑出窗口/旧纬度带的移除（如纬度 70 全部 4 格、`(71,350)`）。

船端应用规则：

```python
for ch in changes:
    key = (ch["lat"], ch["lon"])
    if ch["op"] in ("add", "update"):
        cache[key] = ch["concentration"]
    elif ch["op"] == "remove":
        cache.pop(key, None)
# 应用后缓存 == 本次响应 window/date 对应目标档的完整实测格集合；
# 然后用响应里的新 receipt 作为下一次增量的旧回执。
```

若用最新回执原样重复请求，`changes=[]`、计数全 0，并签发新回执（支持重试/幂等轮询）。
未知回执返回 `404 UNKNOWN_RECEIPT`，客户端应去掉 `receipt` 重新全量取数重建缓存。

### 3.3 运维/排障接口

- `GET /healthz` → `{"status":"ok",...}`（容器健康检查用）
- `GET /api/v1/days` → 所有已发布 UTC 日及当前版本/计数
- `GET /api/v1/days/{date}` → 某日全部版本（`version_no` 倒序）与 `current_version_id`
- `GET /api/v1/receipts/{receipt}` → 回执钉住的版本、窗口、结果数、快照哈希
- `GET /docs`（Swagger UI）、`GET /openapi.json`

---

## 4. 存储模型（SQLite）

```
archives      不可变日档版本：id, date, version_no(同日递增), created_at(UTC),
              source_filename, content_sha256, raw_row_count, cell_count,
              measured_count, missing_count, UNIQUE(date,version_no)
day_heads     UTC 日 -> 当前发布版本 id（发布事务内 upsert 切换）
cells         (version_id, lat, lon[0..359], concentration NULL=缺测)，
              PRIMARY KEY (version_id, lat, lon) WITHOUT ROWID，外键级联删除
receipts      receipt(PK, rcpt_+token_urlsafe), version_id(钉住的实领版本),
              date, lat_min/max, west, span, west_norm, result_count,
              snapshot_sha256, created_at, base_receipt
```

连接开启 `foreign_keys=ON`、`busy_timeout=30s`、`journal_mode=WAL`；
每个请求一个连接，写操作靠 `with conn` 事务提交/回滚。

### 增量正确性要点

1. 首次响应是某版本 + 某窗口的**完整实测格集合**，回执记录该 `version_id` 与窗口；
   之后每次 delta 响应签发的新回执同样代表“应用增量后的完整目标结果”，
   因此船端缓存与回执始终一一对应。
2. 增量 = `回执钉住版本在旧窗口内的实测 map` 与 `请求日期当前版本在新窗口内的实测 map`
   的键集合差：新键 add、同键异值 update、旧有新无 remove。
3. CSV 中显式缺测（空浓度）不进入实测 map；故“某格从有值变为缺测”自然表现为 remove，
   与窗口移出走的是同一条移除路径，语义统一。
4. 经度键一律用归一化 `[0,360)`，保证窗口平移、`west` 不同表示（如 `180` 与 `-180`）
   不会把同一格误判成移除+新增。

---

## 5. 自测与实测结果

### 5.1 自动化端到端自测（`scripts/self_test.py`，仅用标准库）

先启动服务（Docker 或 uvicorn），然后：

```bash
python3 scripts/self_test.py                 # 默认 http://127.0.0.1:8080
BASE_URL=http://127.0.0.1:8080 python3 scripts/self_test.py
```

覆盖 14 组场景、**63 项断言**：健康/索引；三种上传通道；跨 360 换边（`360≡0`、`-10≡350`、
`369→9`）；西端含/东端不含边界；纬度闭区间边界；0 值保留与缺测排除；窗口逐格期望值；
7 类参数错误码；未发布日/未知回执 404；坏 CSV（多行错误明细）与 360 同格冲突整文件拒绝；
失败后日指针不变、旧版可完整取；同日换版；**R1 在该日已换 v2 后仍以 v1 为基准的 3 条增量**；
旧回执可重复使用；**纯移窗不换日**的增量；换日+移窗的 11 add / 4 update / 5 remove 精确集合；
脚本内模拟船端应用两段增量后缓存与目标结果逐格相等；最新回执重复请求得到空增量；
日档/版本历史/回执查询；中文表头 + `span=360` 全圈。

**最近一次干净数据库实测（2026-12-02，本机 uvicorn + 固定依赖版本）：**

```
============================================================
全部断言通过：63 项检查成功，0 失败
BASE_URL=http://127.0.0.1:8080
```

完整输出：[`docs/self_test_output.txt`](docs/self_test_output.txt)。
脚本可重复运行（重复上传会产生新版本，断言按响应中的版本号动态核对）。

### 5.2 试跑脚本（`scripts/trial.sh`，真实 curl）

```
bash scripts/trial.sh   # 退出码 0
```

关键实测计数（全新库一轮）：

| 步骤 | 结果 |
| --- | --- |
| 上传 `ice_2026-12-01_v1.csv`（multipart） | 201，17 格 / 16 实测 / 1 缺测，version 1 |
| 首取 W1（lat 70..75，west 350，span 20） | `count=11`，回执 R1 |
| 上传 `ice_bad.csv` | `400 CSV_INVALID`，聚合 2 处行错误；`/days/2026-12-01` 指针仍是 v1 |
| 上传 `ice_2026-12-01_v2.csv` | 201，version 2 并切指针 |
| 带 R1 同窗口请求 | 目标 `version_id=6(v2)`、`base.version_id=5(v1)`；changes = add(70,352,8) / update(70,350,9) / remove(72,355)；summary 1/1/1/result 11；新回执 R2 |
| 上传 `ice_2026-12-02_v1.csv`（raw body） | 201 |
| 带 R2 换日 + W2（lat 71..76，west 352，span 30） | summary **added 11 / updated 4 / removed 5 / result_count 17**；新回执 R3 |
| 带 R3 原样重放 | changes=[]，summary 全 0，result_count 17，签发新回执 |
| `/api/v1/days` | 列出 2026-12-01（current v2）、2026-12-02（v1）等 |

完整输出：[`docs/trial_output.txt`](docs/trial_output.txt)；
JSON 上传、路径别名、`/docs`、`/openapi.json` 的复核记录：[`docs/compat_check.txt`](docs/compat_check.txt)。

服务端日志全程无 traceback、无 5xx（4xx 均为预期业务错误）。

---

## 6. 目录结构

```
.
├── app/
│   ├── __init__.py
│   ├── core.py        # 日期/窗口/360 归一化、CSV 解析、快照哈希、diff（纯领域逻辑）
│   ├── db.py          # SQLite schema、连接、请求会话
│   ├── service.py     # 发布事务、窗口取数、回执签发、快照/增量响应组装
│   └── main.py        # FastAPI 路由、异常处理、CORS、别名
├── scripts/
│   ├── self_test.py   # 63 项端到端断言（stdlib，可重复运行）
│   └── trial.sh       # 附给使用者的 curl 试跑流程
├── samples/           # 试跑样例 CSV（含坏文件与跨 360/缺测/0 值边界）
├── docs/              # 本轮实测日志与兼容性复核
├── Dockerfile         # python:3.11-slim，非 root，健康检查
├── docker-compose.yml # ice-api 服务 + 命名卷 sea-ice-data
├── requirements.txt   # 与本机实测一致的固定版本
├── .dockerignore
├── .gitignore
└── README.md
```

---

## 7. 未完成项与限制（如实说明）

1. **Docker 镜像构建/容器启动未在当前沙箱执行**：该环境没有 `docker`/`dockerd`、
   没有 `/var/run/docker.sock`，且禁止用户命名空间（`unshare -Ur` 失败），
   无法运行容器守护进程。已完成的容器侧核对：`docker-compose.yml` 通过 YAML 结构校验，
   并由官方 **Docker Compose v2.32.4 二进制执行 `docker compose config` 解析渲染成功（退出 0）**
   （构建上下文、`8080:8080` 端口、命名卷 `sea-ice-data:/data`、健康检查均正确，
   记录见 [`docs/compat_check.txt`](docs/compat_check.txt)）；`Dockerfile` 为标准
   `python:3.11-slim` 流程。应用本身已用与 `requirements.txt`
   **完全相同的固定版本**（fastapi 0.115.6 / uvicorn 0.34.0 / python-multipart 0.0.20）
   在本机 uvicorn 上完成全部端到端实测。请在有 Docker 的环境执行
   `docker compose up --build` 做最终容器确认（预期 `healthcheck` healthy、`bash scripts/trial.sh` 通过）。
2. 未做认证/鉴权、HTTPS 与多租户隔离（题面未要求）；生产部署需在前面加网关/TLS/鉴权，
   并对 `sea-ice-data` 卷做备份。
3. 浓度按题面仅约束为整数，**未强制 0..100 物理范围**（避免拒绝题面外的合法整数约定）；
   如需可在 `core.parse_csv` 增加范围校验。
4. 单次窗口最大约 `181 纬度 × 360 经度 ≈ 6.5 万` 实测格，当前一次性 JSON 返回、无分页；
   若未来日档更密或船端弱网需要，可加分页/流式与 ETag。
5. 回执长期保留、无过期/清理策略；回执为服务端不透明 token（存 SQLite），
   未做 HMAC 自包含签名（换库即失效，可接受）。
6. 自测是基于 HTTP 的标准库脚本而非 pytest 套件；`scripts/self_test.py` 即是可执行的验收用例。
