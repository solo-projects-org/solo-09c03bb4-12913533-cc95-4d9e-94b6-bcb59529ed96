# 船端海冰浓度缓存服务（FastAPI + SQLite + Docker Compose）

调查船在船端缓存航线附近的海冰浓度：服务端按 **UTC 日**接收整日整数格点 CSV
（整数经纬度 + 整数浓度，空值为缺测），同日可换版，**发布失败继续供旧版**；
船端首次按纬度闭区间 + 经度半开弧取全量实测格与**回执**，之后带旧回执换日期、
移动取数窗口时，服务端只返回把旧缓存更新到本次结果所需的
**新增（add）/ 改值（update）/ 移除（remove）** 记录与新回执。

**岸站更换供数服务时，已出海的船凭原回执即可在新站继续取增量**：旧站按给定回执
名单调用移交打包接口，把每条回执的**原回执号、日期、版号、窗口、实领格、格数、
快照摘要**打成自描述移交包；新站核对格数与摘要后**整包导入**——同号回执内容完全
一致就沿用，任一回执冲突或校验失败则整包退回、一条不写。移交**不发布旧站日档**；
船端仍用**原接口 `/api/v1/ice` 和原回执**续取，以上次实领格为增量基准、以新站
当前日档为目标（两站日档版号相同也不会串档）；新站签出的回执同样可继续使用，
SQLite 卷持久化，重启后仍可续取。

- 技术栈：FastAPI 0.115、Uvicorn 0.34、SQLite（标准库 `sqlite3`，WAL）、Docker Compose
- 规范路径前缀：`/api/v1`；交互式文档：单实例本机运行时 `http://127.0.0.1:8080/docs`；
  Compose 双实例为旧站 `http://127.0.0.1:8081/docs`、新站 `http://127.0.0.1:8082/docs`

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
| 换站时旧站按回执名单打包移交 | `POST /api/v1/handover/export`：每条含原回执号、`date`、`version`（版号）、`window`、`cells`（实领格）、`result_count`（格数）、`snapshot_sha256`（快照摘要）；名单含未知回执整单 404 |
| 新站核对格数和摘要、整包导入 | `POST /api/v1/handover/import`：结构/整数/日期/窗口校验 + 格数核对 + SHA-256 重算 + 格点归属窗口校验；单事务写入，失败整体回滚 |
| 已存在回执内容完全一致就沿用；冲突/失败整包退回 | 同号回执按 日期/版号/窗口/格数/摘要/实领格 map 全量比对：一致 `reused`；不一致 `409 HANDOVER_CONFLICT` 并列出差异；校验失败 `400 HANDOVER_PACKAGE_INVALID`；包内夹带的新回执也随事务回滚（有断言） |
| 移交不发布日档 | 导入只写 `receipts(origin='handover', version_id=NULL)` + `receipt_cells` + 审计；`archives/day_heads` 不动，导入后 `/days` 仍无包内日期，回执查询 `version_id=null` |
| 船用原接口原回执跨站续取，版号相同也一样 | `GET /api/v1/ice?…&receipt=<旧回执>` 不变；移交回执基准从 `receipt_cells` 读包内实领格，目标取新站 `day_heads`；基准不按 `(date,version_no)` 关联，两站同为 v1 仍给出正确增量（73 项断言含此场景） |
| 新站签出的回执可继续用、重启后可续取 | 续取响应签发的新回执为 `origin='local'` 正常钉新站版本；回执与格点在 SQLite 文件/命名卷中，重启进程/容器后原回执与新回执均可续取（`handover_demo.sh continue` 实测） |
| Docker Compose 双实例 + 独立卷 + 演示 | `docker-compose.yml` 定义 `ice-old`(8081, 卷 `sea-ice-old-data`) 与 `ice-new`(8082, 卷 `sea-ice-new-data`)；`scripts/handover_demo.sh`（21 步 curl）与 `scripts/handover_test.py`（73 项断言） |
| Docker Compose 启动 + 附试跑请求 | `Dockerfile` + `docker-compose.yml`（命名卷持久化、健康检查、非 root）；`scripts/trial.sh` 与 `scripts/self_test.py`（单站 63 项） |

---

## 2. 快速开始

### 方式 A：Docker Compose 双实例（移交演示的标准启动方式）

```bash
# 在仓库根目录 /workspace
docker compose up --build -d
docker compose ps                 # ice-old / ice-new 两个容器都应为 healthy
curl -s http://127.0.0.1:8081/healthz   # 旧岸站（移交方）
curl -s http://127.0.0.1:8082/healthz   # 新岸站（接收方）
```

Compose 启动**两个使用独立 SQLite 数据卷的实例**（同一镜像、同一 Dockerfile）：

| 服务 | 容器名 | 宿主端口 → 容器端口 | `STATION_ID` | SQLite 卷（容器内 `/data/ice.db`） |
| --- | --- | --- | --- | --- |
| `ice-old`（旧站，打包方） | `sea-ice-old` | `8081 → 8080` | `shore-old-01` | 命名卷 `sea-ice-old-data` |
| `ice-new`（新站，导入方） | `sea-ice-new` | `8082 → 8080` | `shore-new-01` | 命名卷 `sea-ice-new-data` |

- 两个实例数据完全独立；容器重建后日档、回执、移交快照仍在各自卷中。
- 日志：`docker compose logs -f ice-old` / `ice-new`；停止：`docker compose down`
  （加 `-v` 会删除两个数据卷）。
- 单站老流程（上传样例 → 首取 → 换版 → 增量）仍可用：
  `BASE_URL=http://127.0.0.1:8081 bash scripts/trial.sh`（对旧站跑一遍）。

**移交 + 续取一键演示（真实 curl，21 步）：**

```bash
bash scripts/handover_demo.sh
# 脚本默认 OLD=http://127.0.0.1:8081 NEW=http://127.0.0.1:8082，
# 自动完成：旧站造 R1/R2/R3 → export 打包 → 新站 import 整包导入 →
# 重复导入沿用 → 篡改/冲突整包退回 → 新站发布自己的日档（版号同为 1）→
# 原回执 R1 跨站续取（3 条增量）→ 新站签出 RN1 续取 D2/W2（11/4/5/17）→
# 船端缓存与全量快照逐格核对 → 空重放 → 回执来源核对。
```

**重启持久化复核：**

```bash
docker compose restart ice-new
bash scripts/handover_demo.sh continue   # 读 /tmp/handover_demo_state.json，
                                          # 用重启前的 R1/RN3 再续取
```

**完整断言套件（73 项，纯标准库，可重复运行）：**

```bash
OLD_BASE_URL=http://127.0.0.1:8081 NEW_BASE_URL=http://127.0.0.1:8082 \
  python3 scripts/handover_test.py
```

### 方式 B：本机直接运行（单实例；本环境已用双进程模拟双站实测）

```bash
python3 -m pip install -r requirements.txt
python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8080
```

数据库默认落在 `./data/ice.db`（可用环境变量 `DB_PATH` 覆盖），首次启动自动建表；
检测到 1.0 旧结构会自动迁移（回执表重建、回填版号、新增移交表，旧回执全部保留）。

本机模拟“两个独立站点”时，开两个终端、用不同 `DB_PATH` 与端口即可
（本交付的全部双站实测就是这样跑的，记录见 [`docs/handover_verification.txt`](docs/handover_verification.txt)）：

```bash
DB_PATH=/tmp/old.db STATION_ID=shore-old-01 python3 -m uvicorn app.main:app --port 8091
DB_PATH=/tmp/new.db STATION_ID=shore-new-01 python3 -m uvicorn app.main:app --port 8092
OLD_BASE_URL=http://127.0.0.1:8091 NEW_BASE_URL=http://127.0.0.1:8092 \
  python3 scripts/handover_test.py
OLD_BASE_URL=http://127.0.0.1:8091 NEW_BASE_URL=http://127.0.0.1:8092 \
  STATE_FILE=/tmp/handover_state.json bash scripts/handover_demo.sh
```

### 试跑请求（单站业务流程）

```bash
# 服务启动后，一键走完整流程（上传样例 → 首取 → 坏文件保旧 → 换版 → 回执增量 → 换窗 → 空增量 → 列表）
bash scripts/trial.sh
# 也可指定地址：
BASE_URL=http://127.0.0.1:8080 bash scripts/trial.sh
# Compose 双实例下对旧站跑：
BASE_URL=http://127.0.0.1:8081 bash scripts/trial.sh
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
- `GET /api/v1/receipts/{receipt}` → 回执钉住的版本、窗口、结果数、快照哈希；
  1.1 起额外返回 `version`（版号）、`origin`（`local`/`handover`）、
  `source_station`、`package_id`；移交回执 `version_id` 为 `null`
- `GET /api/v1/handover/imports` → 成功导入的移交包审计（包号、来源站、
  回执数、imported/reused 数、时间）；失败回滚的包不留记录
- `GET /docs`（Swagger UI）、`GET /openapi.json`

### 3.4 回执移交 API（岸站换供数服务，船凭原回执跨站续取）

移交是**两个站之间的 HTTP 包交换**，船端不感知、不改接口：旧站只打包（只读），
新站整包核对导入（事务）。规范路径 `/api/v1/handover/*`，另有
`/api/handover/export|import` 别名。

#### ① 旧站打包：`POST /api/v1/handover/export`

请求体（JSON）按给定回执名单：

```bash
curl -X POST http://127.0.0.1:8081/api/v1/handover/export \
  -H 'Content-Type: application/json' \
  -d '{"source_station":"shore-old-01","receipts":["rcpt_R1","rcpt_R2","rcpt_R3"]}' \
  -o handover_package.json
```

- `receipts`：原回执号字符串数组（必填、非空；`receipt_ids` 为别名；重复号自动去重）。
- `source_station`：可选，缺省取服务端环境变量 `STATION_ID`（Compose 已分别设置）。
- 名单中任一回执在旧站不存在 → `404 UNKNOWN_RECEIPT`，`details.missing` 列出缺失号，
  不产生包；空名单 → `400 HANDOVER_LIST_EMPTY`；非法回执号 → `400 HANDOVER_BAD_RECEIPT`。

成功响应 `200` 即移交包（每条回执的实领格由服务端从不可变版本/移交快照重算，
并与库内 `result_count`、`snapshot_sha256` 交叉核对）：

```json
{
  "package_format": "sea-ice-handover/1",
  "package_id": "handoff_691da7bddb060335893b7b2dc5db6fee",
  "source_station": "shore-old-01",
  "exported_at": "2026-12-03T04:59:10Z",
  "receipt_count": 3,
  "receipts": [
    {
      "receipt": "rcpt_pDE0Yja_RZtQbjtI-yoZmT1ljHdIIJK6",
      "date": "2026-12-01",
      "version": 1,
      "version_id": 1,
      "window": {"lat_min": 70, "lat_max": 75, "west": 350, "span": 20,
                 "west_normalized": 350, "east_end_exclusive": 370,
                 "longitude_count": 20, "longitudes": [350, 351, "...", 9]},
      "result_count": 11,
      "snapshot_sha256": "9f2c…（对 cells 规范化 JSON 的 SHA-256）",
      "cells": [
        {"lat": 70, "lon": 9, "concentration": 4},
        {"lat": 70, "lon": 350, "concentration": 3}
      /* …该回执代表的完整“上次实领格”，含浓度 0；缺测格不在内 */],
      "created_at": "2026-12-03T04:59:02Z",
      "base_receipt": null,
      "origin": "local",
      "source_station": null
    }
  ]
}
```

字段与题面要求一一对应：**原回执号**=`receipt`、**日期**=`date`、**版号**=`version`、
**窗口**=`window`、**实领格**=`cells`、**格数**=`result_count`、**快照摘要**=
`snapshot_sha256`。

#### ② 新站整包导入：`POST /api/v1/handover/import`

请求体就是上一步导出的包原文（可原样重放）：

```bash
curl -X POST http://127.0.0.1:8082/api/v1/handover/import \
  -H 'Content-Type: application/json' \
  --data-binary @handover_package.json
```

新站在**一个 SQLite 事务**内完成：

1. **结构校验**：包格式、回执条目必填字段、回执号格式、真实日历日、整数版号/格数、
   窗口经同一套 `build_window` 规则校验（纬度 -90..90 闭区间、`span=1..360`、
   经度 360 归一化）；
2. **核对格数**：`result_count` 必须等于 `cells` 经 `(lat, lon%360)` 去重归一化后的格数；
3. **核对摘要**：用与服务端相同的规范化 JSON（排序键、紧凑分隔）重算
   `snapshot_sha256`，与包内值不一致即拒绝；
4. **窗口自洽**：每个实领格必须落在声明的纬度闭区间与经度半开弧内；
5. **同号比对**：对库中已存在的同号回执，比较 日期/版号/窗口/格数/摘要/实领格 map：
   - 完全一致 → `status:"reused"`，**沿用**原回执行，不覆盖、不重签；
   - 任一差异 → `409 HANDOVER_CONFLICT`，`details.conflicts` 给出每个冲突回执的差异字段；
6. 全部通过才写入：`receipts`（`origin='handover'`、`version_id=NULL`、
   `version_no=包内版号`、来源站/包号）+ `receipt_cells`（实领格逐格）+
   `handover_imports` 审计。

成功响应 `200`：

```json
{
  "ok": true,
  "package_format": "sea-ice-handover/1",
  "package_id": "handoff_691da7bddb060335893b7b2dc5db6fee",
  "source_station": "shore-old-01",
  "receipt_count": 3,
  "imported": 3,
  "reused": 0,
  "imported_at": "2026-12-03T04:59:11Z",
  "results": [
    {"receipt": "rcpt_pDE0…", "status": "imported"},
    {"receipt": "rcpt_…", "status": "imported"}
  ]
}
```

重复导入同一包 → `imported:0, reused:3`（幂等沿用）。

**整包退回语义**：任何条目校验失败返回 `400 HANDOVER_PACKAGE_INVALID`
（`details.errors` 聚合全部问题，最多 50 条）；任何冲突返回 `409 HANDOVER_CONFLICT`。
两类失败都在写入前/同事务回滚中中止——包内即使夹带全新回执也不会落库，
审计表也不追加记录（`handover_test.py` 有探针回执 404 的原子性断言）。
错误码补充：`BAD_JSON`（请求体非合法 JSON/非对象）。

#### ③ 船端续取（接口与用法完全不变）

导入后，船端把请求地址换成新站、**回执仍是原号**：

```bash
# R1 原钉住旧站 2026-12-01 v1 / W1；新站该日当前档是新站自己发布的 v1
# （两站版号都是 1，内容可以不同）
curl -s "http://127.0.0.1:8082/api/v1/ice?date=2026-12-01&lat_min=70&lat_max=75&west=350&span=20&receipt=rcpt_R1"
```

响应仍是 `mode:"delta"`，其中：

- 顶层 `date/version/version_id` 是**新站当前目标档**（本例 `version=1`、新站本地 id）；
- `base` 标明基准来源：`origin:"handover"`、`version:1`（旧站版号）、
  `version_id:null`、`snapshot_sha256` 与移交包一致、`window` 是 R1 当时窗口；
- `changes` 是「包内实领格 map → 新站目标窗口实测 map」的 add/update/remove，
  与旧站换版场景的增量规则完全相同；响应附带**新站签发的新回执**
  （`origin:"local"`，钉新站目标版本），船端之后改用新回执即可，链路与原来一致。

关键正确性：增量基准只来自移交包内、经摘要核对的实领格（存 `receipt_cells`），
**绝不**用 `(date, version_no)` 去新站 archives 里找“同版号”日档——所以两站
版号相同、甚至内容不同都不会串档。若移交回执的实领格与新站目标窗口数据恰好相同，
则 `changes=[]`（空增量），同样正确。

---

## 4. 存储模型（SQLite）

```
archives      不可变日档版本：id, date, version_no(同日递增), created_at(UTC),
              source_filename, content_sha256, raw_row_count, cell_count,
              measured_count, missing_count, UNIQUE(date,version_no)
day_heads     UTC 日 -> 当前发布版本 id（发布事务内 upsert 切换）
cells         (version_id, lat, lon[0..359], concentration NULL=缺测)，
              PRIMARY KEY (version_id, lat, lon) WITHOUT ROWID，外键级联删除
receipts      receipt(PK, rcpt_+token_urlsafe), version_id(本地回执钉住的版本；
              移交回执为 NULL), version_no(所钉日档版号), date,
              lat_min/max, west, span, west_norm, result_count,
              snapshot_sha256, created_at, base_receipt,
              origin('local'|'handover'), source_station, package_id
receipt_cells 移交回执的“上次实领格”完整快照：(receipt FK→receipts ON DELETE CASCADE,
              lat, lon[0..359], concentration NOT NULL)，
              PRIMARY KEY(receipt,lat,lon) WITHOUT ROWID；本地回执不写本表
handover_imports 每次成功导入的审计：id, package_id, package_format, source_station,
              receipt_count, imported_count, reused_count, payload_sha256, imported_at
```

连接开启 `foreign_keys=ON`、`busy_timeout=30s`、`journal_mode=WAL`；
每个请求一个连接，写操作靠 `with conn` 事务提交/回滚。
`init_db` 对 1.0 旧库自动迁移：旧 `receipts` 改名 `receipts_legacy` → 建新版表 →
按 `archives` 回填 `version_no`、`origin='local'` 搬入全部旧回执 → 删除旧表
（已在交付的 `data/ice.db` 副本上实测 15 条回执零丢失、旧回执增量正确）。

### 移交与增量的正确性要点

1. 首次响应是某版本 + 某窗口的**完整实测格集合**，回执记录该 `version_id` 与窗口；
   之后每次 delta 响应签发的新回执同样代表“应用增量后的完整目标结果”，
   因此船端缓存与回执始终一一对应。
2. 增量 = `回执所代表的上次实领 map` 与 `请求日期当前版本在新窗口内的实测 map`
   的键集合差：新键 add、同键异值 update、旧有新无 remove。
   - 本地回执的基准 map 从 `receipts.version_id` 指向的不可变版本按回执窗口重算；
   - 移交回执没有本站日档（移交不发布），基准 map 就是导入时核对过格数与摘要、
     存在 `receipt_cells` 里的包内实领格。
3. CSV 中显式缺测（空浓度）不进入实测 map；故“某格从有值变为缺测”自然表现为 remove，
   与窗口移出走的是同一条移除路径，语义统一。
4. 经度键一律用归一化 `[0,360)`，保证窗口平移、`west` 不同表示（如 `180` 与 `-180`）
   不会把同一格误判成移除+新增。
5. 移交回执与新站日档之间**只通过包内快照摘要建立信任**，不共享、不猜测 version_id；
   因此两站同一天版号相同（都为 v1）也不会把新站 v1 误当旧站基准。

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

### 5.3 移交与跨站续取自测（2026-12-03，双 uvicorn 实例 + 独立 SQLite 文件实测）

新增 [`scripts/handover_test.py`](scripts/handover_test.py)（纯标准库、73 项断言、
每次运行用唯一日期可重复），对 OLD/NEW 两个实例执行完整移交叙事。最近一次存档运行：

```
============================================================
全部断言通过：73 项检查成功，0 失败
OLD_BASE_URL=http://127.0.0.1:8091
NEW_BASE_URL=http://127.0.0.1:8092
```

完整输出：[`docs/handover_test_output.txt`](docs/handover_test_output.txt)；
对演示后持久化库重复运行同样 73/73 通过。覆盖：

- 导出包七要素齐全，R1/R2/R3 的实领格与期望 map 逐格相等、摘要独立重算一致
  （版号分别 1/2/1，格数 11/11/17）；未知名单 404、空名单/非法号 400；
- 导入前新站无 R1、无包内日期日档；整包导入 3 imported；导入回执
  `origin=handover / version_id=null`；同包重导 0 imported / 3 reused；
- 8 类校验失败（摘要篡改、格数不符、非法窗口、格点出窗、空包、顶层数组、
  坏 JSON、坏格式）全部 4xx 且零写入、零审计；
- 自洽冲突包（改 R1 一格并重算摘要）夹带探针回执 → `409 HANDOVER_CONFLICT`，
  探针 404、R1 原样、审计不增加，证明**整包原子退回**；
- 新站发布自己的 D1/D2（唯一日期首版版号均为 1，与旧站 R1 版号相同）；
  R1 原回执续取得到精确 3 条增量，`base` 标注 handover/version=1/version_id=null；
  船端应用增量后缓存与新站全量快照逐格相等；
- 新站签发的 RN1（local）续取 D2/W2 得到精确 11/4/5/17，缓存再与快照相等；
  RN2 空重放；R1 可重复使用；R2/R3 对同内容新站日档得到空增量；别名可用。

附给使用者的 curl 演示 [`scripts/handover_demo.sh`](scripts/handover_demo.sh)
（21 步，退出码 0）完整实录：[`docs/handover_demo_output.txt`](docs/handover_demo_output.txt)；
重启新站进程、同一 SQLite 文件再执行 `handover_demo.sh continue` 的持久化复核：
[`docs/handover_restart_output.txt`](docs/handover_restart_output.txt)
（R1 与重启前签发的 RN3 均续取成功）。

交付前的完整核对（含 Compose v2.32.4 `config` 渲染、63 项原套件在新代码/全新库/
1.0 旧库迁移副本上的回归、迁移后旧回执增量、编译与 OpenAPI 路径数）汇总在
[`docs/handover_verification.txt`](docs/handover_verification.txt)。

> 说明：本沙箱没有 Docker 守护进程（无 `docker`/`dockerd`、无 `/var/run/docker.sock`、
> 禁止用户命名空间），因此容器内 `docker compose up` 未能由我实际执行；
> 已用官方 Compose v2.32.4 二进制通过 `docker compose config` 解析渲染（退出 0，
> 双服务/双卷/端口/环境/健康检查均正确），并用与 `requirements.txt` 同版本的依赖在
> 本机以两个 uvicorn + 两个独立 `DB_PATH` 完整跑通上述全部双站流程与重启复核。
> 请在有 Docker 的环境按 README 第 2 节做最终容器确认。

---

## 6. 目录结构

```
.
├── app/
│   ├── __init__.py      # 版本 1.1.0
│   ├── core.py          # 日期/窗口/360 归一化、CSV 解析、快照哈希、diff（纯领域逻辑）
│   ├── db.py            # SQLite schema（含 receipts 移交列/receipt_cells/handover_imports）、
│   │                    #   连接、请求会话、1.0 旧库自动迁移
│   ├── service.py       # 发布事务、窗口取数、回执签发/读取、本地/移交基准 map、响应组装
│   ├── handover.py      # 移交包导出、严格校验、冲突比对、整包原子导入、审计查询
│   └── main.py          # FastAPI 路由（archives/ice/receipts/handover）、异常处理、CORS、别名
├── scripts/
│   ├── self_test.py         # 单站 63 项端到端断言（stdlib，可重复运行）
│   ├── handover_test.py     # 双站移交 73 项断言（OLD_BASE_URL/NEW_BASE_URL，stdlib）
│   ├── trial.sh             # 单站 curl 试跑流程
│   └── handover_demo.sh     # 双站移交+续取 21 步 curl 演示（demo）与重启复核（continue）
├── samples/           # 试跑样例 CSV（含坏文件与跨 360/缺测/0 值边界）
├── docs/              # 实测日志与兼容性/移交核对记录
│   ├── self_test_output.txt / trial_output.txt / compat_check.txt   # 1.0 基线记录
│   ├── handover_test_output.txt        # 移交 73 项断言存档
│   ├── handover_demo_output.txt        # 21 步 curl 演示实录
│   ├── handover_restart_output.txt     # 重启后续取复核实录
│   └── handover_verification.txt       # 交付核对与实测汇总
├── Dockerfile         # python:3.11-slim，非 root，健康检查
├── docker-compose.yml # ice-old(8081,卷 sea-ice-old-data) + ice-new(8082,卷 sea-ice-new-data)
├── requirements.txt   # 与本机实测一致的固定版本
├── .dockerignore
├── .gitignore
└── README.md
```

---

## 7. 未完成项与限制（如实说明）

1. **Docker 镜像构建/容器启动未在当前沙箱执行**：该环境没有 `docker`/`dockerd`、
   没有 `/var/run/docker.sock`，且禁止用户命名空间（`unshare -Ur` 失败），
   无法运行容器守护进程。已完成的容器侧核对：`docker-compose.yml` 通过 YAML 解析，
   并由**官方 Docker Compose v2.32.4 二进制执行 `docker compose config` 与
   `config --quiet` 解析渲染成功（退出 0）**——双服务 `ice-old`(8081)/`ice-new`(8082)、
   构建上下文、各自端口映射、`STATION_ID`、`DB_PATH=/data/ice.db`、
   独立命名卷 `sea-ice-old-data`/`sea-ice-new-data`、健康检查均正确
   （记录见 [`docs/handover_verification.txt`](docs/handover_verification.txt)）；
   `Dockerfile` 为标准 `python:3.11-slim` 流程且本次只新增 `app/handover.py`（随
   `COPY app ./app` 自动入镜，Dockerfile 未改）。应用本身已用与 `requirements.txt`
   **完全相同的固定版本**（fastapi 0.115.6 / uvicorn 0.34.0 / python-multipart 0.0.20）
   在本机以**两个 uvicorn 进程 + 两个独立 SQLite 文件**完整跑通移交 73 项断言、
   21 步 curl 演示与重启复核；原 63 项套件在新代码全新库与 1.0 旧库迁移副本上均通过。
   请在有 Docker 的环境执行 `docker compose up --build` 做最终容器确认
   （预期两个容器 `healthy`，随后 `bash scripts/handover_demo.sh` 与
   `OLD_BASE_URL=…:8081 NEW_BASE_URL=…:8082 python3 scripts/handover_test.py` 通过）。
2. 未做认证/鉴权、HTTPS 与多租户隔离（题面未要求）；移交导出/导入是跨站写接口，
   生产部署需在两站前面加网关/TLS/鉴权（建议双向认证或离线包签名），
   并对 `sea-ice-old-data`、`sea-ice-new-data` 两个卷分别备份。
3. 移交包为同步内联 JSON（实领格逐格携带），无压缩、分片、分页与 HMAC 签名；
   回执 token 仍是服务端不透明随机串（存 SQLite），移交时按原 token 作主键导入，
   未做自包含签名（换库即靠包内 SHA-256 摘要防篡改，冲突按整包退回处理）。
4. 冲突策略严格按题面“任一回执冲突则整包退回”，**不做字段级/格点级三方合并**；
   若运营中出现同号回执内容不一致，需核对旧站名单或在新站清理后重导。
5. 浓度按题面仅约束为整数，**未强制 0..100 物理范围**（避免拒绝题面外的合法整数约定）；
   如需可在 `core.parse_csv` 与移交条目校验中增加范围校验。
6. 单次窗口最大约 `181 纬度 × 360 经度 ≈ 6.5 万` 实测格，当前一次性 JSON 返回、无分页；
   若未来日档更密或船端弱网需要，可加分页/流式与 ETag（移交包也可相应分片）。
7. 回执长期保留、无过期/清理策略；自测是基于 HTTP 的标准库脚本而非 pytest 套件；
   `scripts/self_test.py` 与 `scripts/handover_test.py` 即是可执行的验收用例。
8. 仓库内 `data/ice.db` 是 1.0 基线自测留下的样例库（已被 `.gitignore` 的 `data/`
   规则忽略，也不打进 Docker 镜像）；1.1 启动时会自动迁移它，迁移路径已用其副本实测。
