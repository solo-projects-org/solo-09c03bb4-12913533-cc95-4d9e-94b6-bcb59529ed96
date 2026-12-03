"""纯领域规则：坐标、窗口、CSV 解析、快照差异。

不依赖 FastAPI / SQLite，便于自测与复用。
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from dataclasses import dataclass
from datetime import date
from typing import Any

LAT_LIMIT_MIN = -90
LAT_LIMIT_MAX = 90
MIN_SPAN = 1
MAX_SPAN = 360


class ApiError(Exception):
    """带 HTTP 状态码与稳定错误码的业务异常。"""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: Any = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details


# ---------------------------------------------------------------------------
# 日期
# ---------------------------------------------------------------------------

_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


def validate_utc_date(value: str | None) -> str:
    if value is None or not value.strip():
        raise ApiError(400, "MISSING_DATE", "缺少 date 参数，格式必须为 YYYY-MM-DD（UTC 日）")
    value = value.strip()
    if not _DATE_RE.match(value):
        raise ApiError(400, "INVALID_DATE", f"date 必须是 YYYY-MM-DD，收到: {value!r}")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ApiError(400, "INVALID_DATE", f"日期不存在: {value!r}") from exc
    return value


def as_int(value: str | None, name: str) -> int:
    if value is None or value.strip() == "":
        raise ApiError(400, "MISSING_PARAM", f"缺少整数参数 {name}")
    try:
        return int(value.strip())
    except (ValueError, AttributeError) as exc:
        raise ApiError(400, "INVALID_PARAM", f"参数 {name} 必须是整数，收到: {value!r}") from exc


# ---------------------------------------------------------------------------
# 网格坐标与取数窗口
# ---------------------------------------------------------------------------

def canon_lon(lon: int) -> int:
    """经度归一化到 [0, 360)：相差 360° 的坐标是同一格。"""
    return lon % 360


@dataclass(frozen=True)
class Window:
    lat_min: int
    lat_max: int
    west: int          # 提交的西端（原样保留，可能为负或 >=360）
    span: int          # 向东整度数，1..360
    west_norm: int     # 归一化后的西端 [0,360)
    longitudes: tuple[int, ...]  # 窗口包含的归一化整数经度，按向东顺序

    @property
    def lon_set(self) -> frozenset[int]:
        return frozenset(self.longitudes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "lat_min": self.lat_min,
            "lat_max": self.lat_max,
            "west": self.west,
            "span": self.span,
            "west_normalized": self.west_norm,
            "east_end_exclusive": self.west + self.span,
            "longitude_count": len(self.longitudes),
            "longitudes": list(self.longitudes),
        }


def build_window(lat_min: int, lat_max: int, west: int, span: int) -> Window:
    """构造半开经度弧 [west, west+span) 与闭纬度区间。

    整数度网格下，经度含西端、不含东端，因此包含的原始整数经度为
    west, west+1, ..., west+span-1，共 span 个；逐一按 360 归一化。
    """
    if not (LAT_LIMIT_MIN <= lat_min <= LAT_LIMIT_MAX):
        raise ApiError(
            400,
            "INVALID_LAT",
            f"lat_min 必须在 [{LAT_LIMIT_MIN}, {LAT_LIMIT_MAX}] 内，收到 {lat_min}",
        )
    if not (LAT_LIMIT_MIN <= lat_max <= LAT_LIMIT_MAX):
        raise ApiError(
            400,
            "INVALID_LAT",
            f"lat_max 必须在 [{LAT_LIMIT_MIN}, {LAT_LIMIT_MAX}] 内，收到 {lat_max}",
        )
    if lat_min > lat_max:
        raise ApiError(400, "LAT_RANGE", f"纬度区间无效: lat_min={lat_min} > lat_max={lat_max}")
    if not (MIN_SPAN <= span <= MAX_SPAN):
        raise ApiError(
            400,
            "INVALID_SPAN",
            f"span 必须是 {MIN_SPAN}..{MAX_SPAN} 的整数度，收到 {span}",
        )
    west_norm = canon_lon(west)
    longitudes = tuple(canon_lon(west + k) for k in range(span))
    return Window(
        lat_min=lat_min,
        lat_max=lat_max,
        west=west,
        span=span,
        west_norm=west_norm,
        longitudes=longitudes,
    )


def window_from_receipt(row: Any) -> Window:
    return build_window(
        int(row["lat_min"]),
        int(row["lat_max"]),
        int(row["west"]),
        int(row["span"]),
    )


# ---------------------------------------------------------------------------
# CSV 解析
# ---------------------------------------------------------------------------

_HEADER_ALIASES: dict[str, str] = {}
for _alias in (
    "lat", "latitude", "lat_deg", "latdeg", "lat_deg_n", "纬度", "纬向", "纬度(°)",
):
    _HEADER_ALIASES[re.sub(r"[\s°()（）_\-]+", "", _alias).lower()] = "lat"
for _alias in (
    "lon", "long", "lng", "longitude", "lon_deg", "londeg", "lon_deg_e",
    "经度", "经向", "东经", "经度(°)",
):
    _HEADER_ALIASES[re.sub(r"[\s°()（）_\-]+", "", _alias).lower()] = "lon"
for _alias in (
    "concentration", "conc", "ice_concentration", "iceconcentration",
    "sea_ice_concentration", "seaiceconcentration", "sic", "ice",
    "浓度", "海冰浓度", "冰浓度", "海冰密集度", "密集度",
):
    _HEADER_ALIASES[re.sub(r"[\s°()（）_\-]+", "", _alias).lower()] = "concentration"


def _normalize_header(cell: str) -> str:
    return re.sub(r"[\s°()（）_\-]+", "", cell.strip()).lower()


def _parse_strict_int(token: str) -> int:
    return int(token.strip())


@dataclass
class ParsedCsv:
    # 以归一化格点 (lat, lon_canonical) 为键；None 表示该行显式缺测
    cells: dict[tuple[int, int], int | None]
    raw_row_count: int
    measured_count: int
    missing_count: int
    content_sha256: str
    filename: str | None = None


def parse_csv(raw: bytes, filename: str | None = None) -> ParsedCsv:
    """解析整日 CSV。

    支持：
    - 带表头（lat/latitude/纬度；lon/longitude/经度；concentration/浓度/海冰浓度 等别名，
      大小写、空格、°、括号不敏感）；无表头时按 纬度,经度,浓度 的列序解析；
    - 空浓度 = 缺测（NULL）；
    - 经度任意整数，按 360 归一化识别同一格；
    - 同一格点出现冲突取值（两个非空且不同）→ 整个文件拒绝，不发布。
    任何行错误都会聚合后抛出 ApiError(CSV_INVALID)，调用方不得切换当前版本。
    """
    if not isinstance(raw, (bytes, bytearray)):
        raise ApiError(400, "CSV_INVALID", "CSV 内容必须是字节流")
    if len(raw) == 0:
        raise ApiError(400, "CSV_EMPTY", "CSV 内容为空")
    if len(raw) > 64 * 1024 * 1024:
        raise ApiError(413, "CSV_TOO_LARGE", "CSV 超过 64 MiB 上限")

    digest = hashlib.sha256(bytes(raw)).hexdigest()

    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = raw.decode("gb18030")
        except UnicodeDecodeError as exc:
            raise ApiError(400, "CSV_ENCODING", "CSV 不是 UTF-8/GB18030 文本") from exc

    reader = csv.reader(io.StringIO(text))
    records: list[tuple[int, list[str]]] = []
    for line_no, fields in enumerate(reader, start=1):
        if not fields or all((f is None or f.strip() == "") for f in fields):
            continue  # 跳过空行
        records.append((line_no, fields))

    if not records:
        raise ApiError(400, "CSV_EMPTY", "CSV 没有任何数据行")

    first_line, first_fields = records[0]
    first_cell = first_fields[0].strip() if first_fields else ""
    try:
        _parse_strict_int(first_cell)
        has_header = False
    except (ValueError, AttributeError):
        has_header = True

    col_idx = {"lat": 0, "lon": 1, "concentration": 2}
    data_records = records
    if has_header:
        header_map: dict[str, int] = {}
        for idx, cell in enumerate(first_fields):
            role = _HEADER_ALIASES.get(_normalize_header(cell))
            if role and role not in header_map:
                header_map[role] = idx
        missing = [r for r in ("lat", "lon", "concentration") if r not in header_map]
        if missing:
            raise ApiError(
                400,
                "CSV_HEADER_MISSING_COLUMNS",
                "CSV 表头缺少列: " + ", ".join(missing)
                + "（支持 lat/latitude/纬度、lon/longitude/经度、concentration/浓度/海冰浓度）",
                details={"header": first_fields, "line": first_line},
            )
        col_idx = header_map
        data_records = records[1:]

    errors: list[dict[str, Any]] = []
    cells: dict[tuple[int, int], int | None] = {}
    raw_row_count = 0

    for line_no, fields in data_records:
        raw_row_count += 1
        try:
            i_lat = col_idx["lat"]
            i_lon = col_idx["lon"]
            i_conc = col_idx["concentration"]
            if max(i_lat, i_lon, i_conc) >= len(fields):
                raise ValueError("列数不足")
            lat_token = fields[i_lat].strip()
            lon_token = fields[i_lon].strip()
            conc_token = fields[i_conc].strip() if i_conc < len(fields) else ""

            lat = _parse_strict_int(lat_token)
            lon = _parse_strict_int(lon_token)
            if not (LAT_LIMIT_MIN <= lat <= LAT_LIMIT_MAX):
                raise ValueError(f"纬度 {lat} 超出 [{LAT_LIMIT_MIN},{LAT_LIMIT_MAX}]")
            concentration: int | None
            if conc_token == "":
                concentration = None  # 空值 = 缺测
            else:
                concentration = _parse_strict_int(conc_token)

            key = (lat, canon_lon(lon))
            if key in cells:
                old = cells[key]
                if old is None and concentration is not None:
                    cells[key] = concentration
                elif old is not None and concentration is not None and old != concentration:
                    errors.append(
                        {
                            "line": line_no,
                            "reason": (
                                f"同一格点 (lat={lat}, lon={key[1]}, 原始经度={lon}) "
                                f"出现冲突浓度: {old} 与 {concentration}"
                            ),
                        }
                    )
                # 其余情况（相同值 / 旧非空新缺测 / 旧缺测新缺测）保留
            else:
                cells[key] = concentration
        except ValueError as exc:
            errors.append({"line": line_no, "reason": str(exc), "raw": fields})

    if errors:
        raise ApiError(
            400,
            "CSV_INVALID",
            f"CSV 存在 {len(errors)} 处问题，整文件拒绝发布；当前日档继续提供旧版本",
            details={"errors": errors[:20], "error_count": len(errors)},
        )

    measured = sum(1 for v in cells.values() if v is not None)
    missing = len(cells) - measured
    return ParsedCsv(
        cells=cells,
        raw_row_count=raw_row_count,
        measured_count=measured,
        missing_count=missing,
        content_sha256=digest,
        filename=filename,
    )


# ---------------------------------------------------------------------------
# 快照哈希与增量
# ---------------------------------------------------------------------------

def snapshot_sha256(cells: dict[tuple[int, int], int]) -> str:
    payload = json.dumps(
        sorted((lat, lon, conc) for (lat, lon), conc in cells.items()),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def diff_maps(
    old: dict[tuple[int, int], int],
    new: dict[tuple[int, int], int],
) -> tuple[list[tuple[int, int]], list[tuple[int, int]], list[tuple[int, int]]]:
    """返回 (added_keys, updated_keys, removed_keys)，均按 (lat, lon) 排序。

    只比较“实测格”（浓度非空）。旧缓存只可能包含上一次回执所代表的完整结果集，
    因此键集合差异正好对应船端缓存需要的新增/改值/移除。
    """
    old_keys = set(old)
    new_keys = set(new)
    added = sorted(new_keys - old_keys)
    removed = sorted(old_keys - new_keys)
    updated = sorted(k for k in old_keys & new_keys if old[k] != new[k])
    return added, updated, removed


def add_record(key: tuple[int, int], concentration: int) -> dict[str, Any]:
    lat, lon = key
    return {"op": "add", "lat": lat, "lon": lon, "concentration": concentration}


def update_record(key: tuple[int, int], concentration: int) -> dict[str, Any]:
    lat, lon = key
    return {"op": "update", "lat": lat, "lon": lon, "concentration": concentration}


def remove_record(key: tuple[int, int]) -> dict[str, Any]:
    lat, lon = key
    return {"op": "remove", "lat": lat, "lon": lon}
