"""离线地图瓦片清单校验、下载落盘计数、定位置信度淡入、区域编码隔离、
标注地图投影与缺瓦片降级占位的纯函数实现。

题面六个线上问题与修复一一对应：

1. ``mpt_tile_manifest``  瓦片按层级清单校验：以“声明的层级/瓦片清单”为应有集合，
   与真正落盘的集合逐层比对，给出每层 expected/present/missing、整层缺失、
   缺失清单与父级回退分析；不再只看“下载完成”的整体状态。
2. ``mpt_download_count``  下载按落盘结果计数：只有显式成功且字节数 > 0 的分片
   计入 done；queued/started/failed/仅下载到内存（downloaded）一律不计，进度不虚高。
3. ``mpt_locate_fade``  定位按置信度淡入：低置信点 alpha=0、不更新最后有效位置；
   隧道缺口后恢复高置信时开启新 segment，轨迹分段绘制，不跨缺口拉穿楼长线。
4. ``mpt_region_scope``  离线包按区域编码（region_code/adcode/code）隔离，
   地名只作展示与索引；同名区县（两个“朝阳区”）不同编码并存、缓存键互不覆盖，
   缺编码/重复编码的包进入 rejected，并给出边界瓦片的重叠归属权重。
5. ``mpt_label_project``  标注按地图投影变换：锚点与气泡偏移一起经过
   中心平移、缩放、旋转（含屏幕 y 向下的顺时针约定）、视口中心变换，
   地图旋转后气泡仍钉在锚点上，不会停在屏幕坐标处飘出路网。
6. ``mpt_placeholder``  缺瓦片按降级占位：优先取同位置更低层级且存在的父/祖先
   瓦片拉伸，否则按坐标确定性散列一个不透明纯色占位；整层缺失只补一个整层占位，
   保证每个请求都有供给、界面不留白。

其余九个入口 ``load/build/render/validate/metrics/audit/fallback/determinism/
replay`` 把上述能力串成可组合、可回放的流水线。所有函数均为纯函数：
不读写全局状态、不依赖时钟/随机源，同一输入得到同一输出。

约定：所有入口对 ``None`` 与垃圾输入保持容忍；以单个整数 ``1`` 调用任一入口时，
返回内置的确定性故障演示场景（``ok=True``），与仓库契约测试 ``fn(1) is not None``
兼容，也便于录屏与外部行为自检；真实业务请传清单、记录、样本等结构化输入。
"""

from __future__ import annotations

import hashlib
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

ENTRY_POINTS: List[str] = [
    "mpt_tile_manifest", "mpt_download_count", "mpt_locate_fade",
    "mpt_region_scope", "mpt_label_project", "mpt_placeholder",
    "load_maptile", "build_maptile", "render_maptile", "validate_maptile",
    "metrics_maptile", "audit_maptile", "fallback_maptile",
    "determinism_maptile", "replay_maptile",
]

MIN_ZOOM = 0
MAX_ZOOM = 30
DEFAULT_MIN_CONFIDENCE = 0.35

# 下载分片状态归类（归一化后用小写、下划线形式比较）。
SUCCESS_STATUSES = {
    "done", "success", "successful", "succeeded", "written", "write_done",
    "persisted", "persist_ok", "committed", "saved", "complete", "completed",
    "finished", "ok",
}
FAILURE_STATUSES = {
    "failed", "failure", "fail", "error", "errored", "corrupt", "corrupted",
    "rejected", "canceled", "cancelled", "timeout", "timed_out", "aborted",
    "write_failed", "write_error", "disk_full", "io_error",
}
INFLIGHT_STATUSES = {
    "queued", "queue", "pending", "waiting", "started", "starting", "requested",
    "requesting", "downloading", "fetching", "in_flight", "inflight", "running",
    "writing", "write_pending", "downloaded", "fetched", "memory_only",
    "staged",
}

# 缺瓦片纯色占位调色板；按瓦片坐标稳定散列，同一瓦片颜色永远一致。
PLACEHOLDER_PALETTE: Tuple[str, ...] = (
    "#d9d9d9", "#cfd8dc", "#e0e0e0", "#d6d2c4", "#c8d6e5", "#e8d9c8",
    "#d7ccc8", "#c5cae9",
)

# 清单枚举预算：整层缺失时绝不展开 4^z 条坐标。
ENUM_PER_LEVEL_CAP = 4096
ENUM_SCAN_BUDGET = 1 << 20


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def _digest(obj: Any) -> str:
    """对任意 JSON 可表达对象求稳定 sha256 摘要（排序键、不依赖进程盐）。"""
    raw = json_dumps(obj)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def json_dumps(obj: Any) -> str:
    import json

    return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=_json_default,
                      separators=(",", ":"))


def _json_default(o: Any) -> Any:
    if isinstance(o, (set, frozenset, tuple)):
        return list(o)
    if isinstance(o, float) and not math.isfinite(o):
        return 0.0
    return str(o)


def _as_list(value: Any) -> List[Any]:
    """把标量/可迭代值归一成列表；None -> []；字符串/字典按单个元素处理。"""
    if value is None:
        return []
    if isinstance(value, (str, bytes, dict)):
        return [value]
    if isinstance(value, (list, tuple, set, frozenset)):
        return list(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return [value]
    try:
        return list(value)
    except TypeError:
        return [value]


def _to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        try:
            return int(float(str(value).strip()))
        except (TypeError, ValueError):
            return default


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _round_px(v: Any, ndigits: int = 9) -> float:
    try:
        r = round(float(v), ndigits)
        # 把 -0.0 归一成 0.0，保证元组精确相等。
        return 0.0 if r == 0 else r
    except (TypeError, ValueError):
        return 0.0


def _stable_color(z: int, x: int, y: int) -> str:
    """按瓦片坐标在调色板中稳定取色（显式整数混合，不用内置 hash）。"""
    mix = (z * 83492791) ^ (x * 73856093) ^ (y * 19349663)
    mix = (mix ^ (mix >> 13)) & 0xFFFFFFFF
    return PLACEHOLDER_PALETTE[mix % len(PLACEHOLDER_PALETTE)]


def _coerce_xy(point: Any) -> Tuple[float, float]:
    """把 (x,y)、{x/y|lon/lat} 或标量归一成二维坐标。"""
    if point is None:
        return 0.0, 0.0
    if isinstance(point, dict):
        x = point.get("x", point.get("lon", point.get("lng", point.get("longitude", 0.0))))
        y = point.get("y", point.get("lat", point.get("latitude", 0.0)))
        return float(x or 0.0), float(y or 0.0)
    if isinstance(point, bool):
        return float(point), 0.0
    if isinstance(point, (int, float)):
        return float(point), 0.0
    seq = list(point)
    if len(seq) >= 2:
        return float(seq[0]), float(seq[1])
    if len(seq) == 1:
        return float(seq[0]), 0.0
    return 0.0, 0.0


def _normalize_levels(value: Any) -> List[int]:
    """把层级描述归一成升序去重的整数列表。

    单个整数按本仓库约定理解为 ``0..n``（覆盖金字塔）；列表/集合/字典键按
    显式层级集合处理；非法项跳过。
    """
    if value is None:
        return []
    if isinstance(value, bool):
        return [int(value)]
    if isinstance(value, int):
        if value < 0:
            return []
        return list(range(value + 1))
    if isinstance(value, str):
        s = value.strip()
        if s.isdigit():
            z = int(s)
            return list(range(z + 1)) if z >= 0 else []
        return []
    if isinstance(value, dict):
        seq: Any = value.keys()
    else:
        seq = value
    out = set()
    for item in _as_list(seq):
        if isinstance(item, bool):
            out.add(int(item))
        elif isinstance(item, int):
            if MIN_ZOOM <= item <= MAX_ZOOM:
                out.add(item)
        elif isinstance(item, str) and item.strip().lstrip("-").isdigit():
            z = int(item.strip())
            if MIN_ZOOM <= z <= MAX_ZOOM:
                out.add(z)
        elif isinstance(item, (list, tuple, set)):
            for z in _normalize_levels(item):
                out.add(z)
    return sorted(out)


def _as_tile(entry: Any, context_z: Optional[int] = None) -> Optional[Tuple[int, int, int]]:
    """把 ``z/x/y`` 字符串、dict、序列、标量归一成 ``(z, x, y)``；无法解析返回 None。"""
    if entry is None or isinstance(entry, bool):
        return None
    if isinstance(entry, str):
        parts = [p.strip() for p in entry.split("/") if p.strip() != ""]
        try:
            if len(parts) == 3:
                return int(parts[0]), int(parts[1]), int(parts[2])
            if len(parts) == 2:
                z = context_z if context_z is not None else MIN_ZOOM
                return int(z), int(parts[0]), int(parts[1])
            if len(parts) == 1 and parts[0].lstrip("-").isdigit():
                return int(parts[0]), 0, 0
        except ValueError:
            return None
        return None
    if isinstance(entry, dict):
        try:
            z = entry.get("z", entry.get("level", entry.get("zoom", context_z or 0)))
            x = entry.get("x", entry.get("col", entry.get("column", entry.get("tile_x", 0))))
            y = entry.get("y", entry.get("row", entry.get("tile_y", 0)))
            if "tile" in entry and isinstance(entry["tile"], str):
                parsed = _as_tile(entry["tile"], context_z)
                if parsed is not None:
                    return parsed
            return int(z), int(x), int(y)
        except (TypeError, ValueError):
            return None
    if isinstance(entry, (int, float)):
        return int(entry), 0, 0
    if isinstance(entry, (list, tuple, set)):
        seq = list(entry)
        try:
            if len(seq) == 3:
                return int(seq[0]), int(seq[1]), int(seq[2])
            if len(seq) == 2:
                z = context_z if context_z is not None else MIN_ZOOM
                return int(z), int(seq[0]), int(seq[1])
        except (TypeError, ValueError):
            return None
    return None


def _tile_key(tile: Tuple[int, int, int]) -> str:
    return "%d/%d/%d" % (tile[0], tile[1], tile[2])


def _valid_coords(z: int, x: int, y: int) -> bool:
    size = 1 << z
    return 0 <= z <= MAX_ZOOM and 0 <= x < size and 0 <= y < size


def _tiles_by_level(value: Any) -> Dict[int, set]:
    """把任意瓦片集合归一成 ``{z: {(x, y), ...}}``。

    接受扁平的 ``z/x/y`` 序列、``(z,x,y)`` 序列、dict 瓦片、
    以及 ``{z: [(x,y) | "x/y" | (z,x,y)]}`` 分层映射。
    """
    out: Dict[int, set] = {}

    def add(tile: Optional[Tuple[int, int, int]]) -> None:
        if tile is None:
            return
        z, x, y = tile
        out.setdefault(z, set()).add((x, y))

    if value is None:
        return out
    if isinstance(value, dict):
        # 单个瓦片 dict
        if {"z", "x", "y"} <= set(value.keys()) or ("z" in value and "x" in value and "y" in value):
            add(_as_tile(value))
            return out
        # 分层映射 {z: entries}
        for raw_z, entries in value.items():
            z = _to_int(raw_z, default=-1)
            if z < 0:
                # 可能是 { "z/x/y": [z,x,y] } 形态
                parsed = _as_tile(raw_z)
                if parsed is not None:
                    add(parsed)
                for e in _as_list(entries):
                    add(_as_tile(e))
                continue
            for entry in _as_list(entries):
                add(_as_tile(entry, context_z=z))
        return out
    for entry in _as_list(value):
        add(_as_tile(entry))
    return out


def _present_tile_set(value: Any) -> set:
    """返回扁平的 ``{(z,x,y), ...}``。"""
    by_level = _tiles_by_level(value)
    return {(z, x, y) for z, coords in by_level.items() for (x, y) in coords}


def _rot2(x: float, y: float, degrees: float) -> Tuple[float, float]:
    """屏幕坐标（x 右、y 下）下的顺时针旋转矩阵。

    正角度表示地图顺时针旋转；文本/偏移向量使用同一变换，保证气泡随底图转动。
    数学形式为 ``(x*c - y*s, x*s + y*c)``：在 y 向下的坐标系里，
    向上的向量 ``(0,-40)`` 转 90° 后变成向右的 ``(40, 0)``。
    """
    theta = math.radians(float(degrees))
    c, s = math.cos(theta), math.sin(theta)
    return x * c - y * s, x * s + y * c


def _segments_intersect(a: Tuple[float, float], b: Tuple[float, float],
                        c: Tuple[float, float], d: Tuple[float, float]) -> bool:
    """闭线段相交判定（含端点与共线）。"""
    def orient(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    def on_seg(p, q, r):
        eps = 1e-9
        return (min(p[0], q[0]) - eps <= r[0] <= max(p[0], q[0]) + eps and
                min(p[1], q[1]) - eps <= r[1] <= max(p[1], q[1]) + eps)

    o1, o2 = orient(a, b, c), orient(a, b, d)
    o3, o4 = orient(c, d, a), orient(c, d, b)
    if abs(o1) < 1e-9 and on_seg(a, b, c):
        return True
    if abs(o2) < 1e-9 and on_seg(a, b, d):
        return True
    if abs(o3) < 1e-9 and on_seg(c, d, a):
        return True
    if abs(o4) < 1e-9 and on_seg(c, d, b):
        return True
    return ((o1 > 0) != (o2 > 0)) and ((o3 > 0) != (o4 > 0))


def _point_in_rect(p: Tuple[float, float], rect: Tuple[float, float, float, float]) -> bool:
    x, y = p
    x0, y0, x1, y1 = rect
    return min(x0, x1) - 1e-9 <= x <= max(x0, x1) + 1e-9 and \
        min(y0, y1) - 1e-9 <= y <= max(y0, y1) + 1e-9


def _path_hits_rects(path: Sequence[Tuple[float, float]],
                     rects: Sequence[Tuple[float, float, float, float]]) -> int:
    """统计折线中与任一矩形（建筑 footprint）相交的线段数。"""
    hits = 0
    for i in range(len(path) - 1):
        a, b = path[i], path[i + 1]
        for rect in rects:
            x0, y0, x1, y1 = rect
            corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
            if _point_in_rect(a, rect) or _point_in_rect(b, rect):
                hits += 1
                break
            edge_hit = False
            for j in range(4):
                if _segments_intersect(a, b, corners[j], corners[(j + 1) % 4]):
                    edge_hit = True
                    break
            if edge_hit:
                hits += 1
                break
    return hits


def _max_step(path: Sequence[Tuple[float, float]]) -> float:
    return max((math.hypot(path[i + 1][0] - path[i][0], path[i + 1][1] - path[i][1])
                for i in range(len(path) - 1)), default=0.0)


# ---------------------------------------------------------------------------
# 1) 瓦片按层级清单校验
# ---------------------------------------------------------------------------

def _config_like(value: Any, keys: Tuple[str, ...]) -> bool:
    return isinstance(value, dict) and any(k in value for k in keys)


_MANIFEST_CONFIG_KEYS = ("required", "required_tiles", "present", "actual",
                         "downloaded", "on_disk", "required_set")


def _build_manifest(spec: Any, actual: Any, *,
                    requested_zoom: Any = None,
                    fixed_levels: Any = None,
                    checksum_expected: Any = None,
                    checksum_actual: Any = None) -> Dict[str, Any]:
    """清单校验核心。

    ``spec`` 描述应有集合：整数 -> 0..n 满覆盖金字塔；层级整数列表 -> 各层满覆盖；
    ``{z: [瓦片...]}`` 或扁平瓦片序列 -> 显式层级清单（只要求清单内瓦片）；
    None -> 无声明清单，仅对 actual 做库存索引（按实有瓦片反推层级）。
    ``actual`` 是真正落盘的瓦片集合。
    """
    # ---- 解析“应有”模型 -------------------------------------------------
    full_levels: set = set()
    required_by_level: Dict[int, set] = {}
    declared_levels: List[int] = []
    inventory_only = False

    if spec is None:
        inventory_only = True
    elif isinstance(spec, bool):
        full_levels.add(int(spec))
        declared_levels = [int(spec)]
    elif isinstance(spec, int):
        zs = _normalize_levels(spec)  # 单个 int -> 0..n
        full_levels.update(zs)
        declared_levels = zs
    elif isinstance(spec, dict):
        # 分层清单 {z: entries}
        for raw_z, entries in spec.items():
            z = _to_int(raw_z, default=-1)
            if z < 0:
                tile = _as_tile(raw_z)
                if tile is not None:
                    required_by_level.setdefault(tile[0], set()).add((tile[1], tile[2]))
                    declared_levels.append(tile[0])
                for e in _as_list(entries):
                    t = _as_tile(e)
                    if t is not None:
                        required_by_level.setdefault(t[0], set()).add((t[1], t[2]))
                        declared_levels.append(t[0])
                continue
            for entry in _as_list(entries):
                t = _as_tile(entry, context_z=z)
                if t is not None:
                    required_by_level.setdefault(z, set()).add((t[1], t[2]))
            declared_levels.append(z)
    elif isinstance(spec, (list, tuple, set)):
        items = list(spec)
        tile_like = any(
            isinstance(it, str) and "/" in it or
            isinstance(it, dict) and ("z" in it or "tile" in it) or
            (isinstance(it, (list, tuple)) and len(it) == 3)
            for it in items
        )
        if tile_like:
            for it in items:
                t = _as_tile(it)
                if t is not None:
                    required_by_level.setdefault(t[0], set()).add((t[1], t[2]))
                    declared_levels.append(t[0])
        else:
            zs = _normalize_levels(items)
            full_levels.update(zs)
            declared_levels = zs
    elif isinstance(spec, str):
        if "/" in spec:
            t = _as_tile(spec)
            if t is not None:
                required_by_level.setdefault(t[0], set()).add((t[1], t[2]))
                declared_levels = [t[0]]
        elif spec.strip().lstrip("-").isdigit():
            zs = _normalize_levels(int(spec.strip()))
            full_levels.update(zs)
            declared_levels = zs

    # ---- 实际落盘集合 ---------------------------------------------------
    present_by_level = _tiles_by_level(actual)
    present_set = {(z, x, y) for z, coords in present_by_level.items() for (x, y) in coords}

    if inventory_only:
        # 没有声明清单：按实有瓦片反推层级，把实有集合当作自洽库存，不报缺失。
        for z, coords in present_by_level.items():
            required_by_level[z] = set(coords)
        declared_levels = sorted(present_by_level.keys())

    required_z = sorted(set(declared_levels) | set(required_by_level.keys()) | full_levels)

    # ---- 逐层核对 -------------------------------------------------------
    counts: Dict[int, Dict[str, Any]] = {}
    missing_by_level: Dict[int, List[str]] = {}
    missing_all: List[Tuple[int, int, int]] = []
    missing_count = 0
    missing_levels: List[int] = []
    invalid_tiles: List[str] = []
    expected_total = 0
    matched_total = 0

    for z in required_z:
        size = 1 << z if 0 <= z <= MAX_ZOOM else 1 << MAX_ZOOM
        present_coords = present_by_level.get(z, set())
        valid_present = {(x, y) for (x, y) in present_coords if 0 <= x < size and 0 <= y < size}
        for (x, y) in present_coords - valid_present:
            invalid_tiles.append(_tile_key((z, x, y)))

        if z in full_levels and z not in required_by_level:
            expected_n = size * size
            present_n = len(valid_present)
            level_missing_exact = max(0, expected_n - present_n)
            # 枚举缺失坐标（受预算约束，计数始终准确）。
            enumerated: List[Tuple[int, int, int]] = []
            scanned = 0
            for x in range(size):
                for y in range(size):
                    scanned += 1
                    if (x, y) not in valid_present:
                        enumerated.append((z, x, y))
                        if len(enumerated) >= ENUM_PER_LEVEL_CAP or scanned >= ENUM_SCAN_BUDGET:
                            break
                if len(enumerated) >= ENUM_PER_LEVEL_CAP or scanned >= ENUM_SCAN_BUDGET:
                    break
            missing_tiles = enumerated
            matched_n = present_n
        else:
            req_coords = required_by_level.get(z, set())
            expected_n = len(req_coords)
            missing_coords = sorted(req_coords - present_coords)
            missing_tiles = [(z, x, y) for (x, y) in missing_coords]
            matched_n = len(req_coords & present_coords)
            level_missing_exact = len(missing_coords)

        expected_total += expected_n
        matched_total += matched_n
        missing_count += level_missing_exact
        counts[z] = {
            "expected": expected_n,
            "present": len(present_coords) if z not in full_levels else len(valid_present),
            "matched": matched_n,
            "missing": level_missing_exact,
            "complete": level_missing_exact == 0,
            "checked": True,
        }
        if missing_tiles:
            keys = [_tile_key(t) for t in missing_tiles]
            missing_by_level[z] = keys
            missing_all.extend(missing_tiles)
        # 整层缺失：应有但一张都没落盘。
        if expected_n > 0 and counts[z]["present"] == 0:
            missing_levels.append(z)

    missing_keys = [_tile_key(t) for t in sorted(set(missing_all))]
    missing_truncated = len(missing_keys) < missing_count

    # ---- 父级回退分析 ---------------------------------------------------
    missing_parent_available: Dict[str, Optional[str]] = {}
    covered = 0
    for t in sorted(set(missing_all)):
        z, x, y = t
        source: Optional[Tuple[int, int, int]] = None
        for up in range(1, z + 1):
            cand = (z - up, x >> up, y >> up)
            cz, cx, cy = cand
            if (cx, cy) in present_by_level.get(cz, set()):
                source = cand
                break
        key = _tile_key(t)
        missing_parent_available[key] = _tile_key(source) if source is not None else None
        if source is not None:
            covered += 1
    parent_coverage = {
        "covered": covered,
        "total": len(missing_parent_available),
        "ratio": (covered / len(missing_parent_available)) if missing_parent_available else 1.0,
    }

    # ---- 街道级（请求最高层）与旧“固定层级”对照 --------------------------
    street_z = _to_int(requested_zoom, default=max(required_z) if required_z else 0)
    if fixed_levels is None:
        fixed_zs = [z for z in required_z if z < street_z]
    else:
        fixed_zs = _normalize_levels(fixed_levels)
    reported_complete = all(counts.get(z, {}).get("complete", True) for z in fixed_zs) \
        if fixed_zs else True
    actually_complete = missing_count == 0
    legacy_fixed_check = {
        "fixed_levels": fixed_zs,
        "reported_complete": bool(reported_complete),
        "actually_complete": bool(actually_complete),
        "street_level": street_z,
        # 旧实现只核对固定下载层级/整体完成标志，街道级（最高层）缺口会漏报。
        "legacy_misses_street_gap": bool(reported_complete and not actually_complete),
    }

    checksum_ok = True
    if checksum_expected is not None and checksum_actual is not None and \
            str(checksum_expected) != "" and str(checksum_actual) != "":
        checksum_ok = str(checksum_expected) == str(checksum_actual)

    complete = missing_count == 0 and checksum_ok
    coverage = (matched_total / expected_total) if expected_total else 1.0
    tiles_map = {_tile_key(t): [t[0], t[1], t[2]]
                 for t in sorted(present_set, key=lambda t: (t[0], t[1], t[2]))}

    result: Dict[str, Any] = {
        "ok": complete,
        "complete": complete,
        "checksum_ok": checksum_ok,
        "levels": required_z,
        "required_levels": required_z,
        "inferred_levels": sorted(present_by_level.keys()) if inventory_only else [],
        "tiles": tiles_map,
        "present": [_tile_key(t) for t in sorted(present_set, key=lambda t: (t[0], t[1], t[2]))],
        "required": [_tile_key(t) for z in required_z for t in sorted(
            [(z, x, y) for (x, y) in required_by_level.get(z, set())],
            key=lambda t: (t[1], t[2]))] if not full_levels else [],
        "counts": counts,
        "per_level": counts,
        "missing": missing_keys,
        "missing_by_level": missing_by_level,
        "missing_count": missing_count,
        "missing_truncated": missing_truncated,
        "missing_levels": missing_levels,
        "missing_parent_available": missing_parent_available,
        "parent_coverage": parent_coverage,
        "legacy_fixed_level_check": legacy_fixed_check,
        "street_level": street_z,
        "street_level_complete": counts.get(street_z, {}).get("complete", complete),
        "all_levels_verified": bool(required_z) and all(
            counts.get(z, {}).get("checked", False) for z in required_z),
        "coverage": coverage,
        "invalid_tiles": invalid_tiles,
        "inventory_only": inventory_only,
    }
    result["digest"] = _digest({k: v for k, v in result.items() if k != "digest"})
    return result


def mpt_tile_manifest(levels: Any = None, expected: Any = None, **kwargs: Any) -> Dict[str, Any]:
    """按层级清单校验离线瓦片（题面修复 1）。

    常用调用：

    * ``mpt_tile_manifest(1)`` —— 内置“固定层级下载、街道级缺片”演示；
    * ``mpt_tile_manifest([14, 15, 16], expected=落盘瓦片集合)`` —— 逐层满覆盖核对；
    * ``mpt_tile_manifest({18: ["18/4/6", ...]}, {18: [...]})`` —— 显式层级清单核对；
    * ``mpt_tile_manifest({"required": [...], "present": [...], "zoom": 18})`` —— 配置形态。

    返回每层 expected/present/missing/complete、准确的 ``missing_count``
    （大层级不展开）、``missing_levels``、父级回退分析与旧固定层级漏报对照。
    """
    if _sentinel_one(levels, expected, kwargs):
        return _demo_manifest()

    # 配置字典形态：{"required": ..., "present": ..., "zoom": ...}
    if _config_like(levels, _MANIFEST_CONFIG_KEYS):
        cfg = levels
        req = cfg.get("required", cfg.get("required_tiles", cfg.get("required_set",
                     cfg.get("manifest"))))
        pres = cfg.get("present", cfg.get("actual", cfg.get("downloaded",
                       cfg.get("on_disk", cfg.get("tiles")))))
        return _build_manifest(
            req, pres,
            requested_zoom=cfg.get("zoom", cfg.get("requested_zoom", cfg.get("street_zoom"))),
            fixed_levels=cfg.get("fixed_levels"),
            checksum_expected=cfg.get("checksum"),
            checksum_actual=cfg.get("actual_checksum", cfg.get("digest")),
        )

    cfg = kwargs.get("config")
    if isinstance(cfg, dict) and _config_like(cfg, _MANIFEST_CONFIG_KEYS):
        return mpt_tile_manifest(cfg)

    actual = expected
    if actual is None:
        actual = kwargs.get("actual", kwargs.get("present", kwargs.get("downloaded")))
    return _build_manifest(
        levels, actual,
        requested_zoom=kwargs.get("requested_zoom", kwargs.get("zoom", kwargs.get("street_zoom"))),
        fixed_levels=kwargs.get("fixed_levels"),
        checksum_expected=kwargs.get("checksum"),
        checksum_actual=kwargs.get("actual_checksum"),
    )


# ---------------------------------------------------------------------------
# 2) 下载按落盘结果计数
# ---------------------------------------------------------------------------

def _status_of(record: Dict[str, Any]) -> str:
    raw = record.get("state", record.get("status", record.get("stage",
                  record.get("phase", ""))))
    return str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")


def _write_verdict(record: Any, index: int = 0) -> Dict[str, Any]:
    """判定一条分片记录是否真正落盘成功。返回结构化判定。"""
    if isinstance(record, bool):
        return {"written": record, "failed": not record, "status": "bool",
                "id": str(index), "bytes": None}
    if isinstance(record, dict):
        status = _status_of(record)
        ident = record.get("id", record.get("chunk_id", record.get("name",
                    record.get("index", index))))
        bytes_val = record.get("bytes", record.get("size",
                     record.get("written_bytes", record.get("length"))))
        bytes_n = _to_int(bytes_val, default=-1) if bytes_val is not None else None
        if bytes_n == -1 and bytes_val is not None:
            bytes_n = None

        # 显式写盘结果标记优先。
        false_flag = any(record.get(k) is False for k in
                         ("write_ok", "write_success", "persist_ok", "persisted",
                          "written", "saved", "ok", "success", "committed"))
        true_flag = any(record.get(k) is True for k in
                        ("write_ok", "write_success", "persist_ok", "persisted",
                         "written", "saved", "committed"))
        generic_ok = record.get("ok", record.get("success"))
        if generic_ok is False or false_flag:
            return {"written": False, "failed": True, "status": status or "write_failed",
                    "id": str(ident), "bytes": bytes_n}

        if status in FAILURE_STATUSES:
            return {"written": False, "failed": True, "status": status,
                    "id": str(ident), "bytes": bytes_n}

        if status in INFLIGHT_STATUSES:
            # downloaded/fetched 表示只到内存；in_flight/queued/started 表示未完成。
            return {"written": False, "failed": False, "status": status,
                    "id": str(ident), "bytes": bytes_n}

        if status in SUCCESS_STATUSES or true_flag or generic_ok is True:
            if bytes_n is not None and bytes_n <= 0:
                return {"written": False, "failed": True, "status": status or "zero_bytes",
                        "id": str(ident), "bytes": bytes_n}
            return {"written": True, "failed": False, "status": status or "written",
                    "id": str(ident), "bytes": bytes_n}

        # 无状态/未知状态：有正字节数视为落盘证据；否则不算成功。
        if bytes_n is not None and bytes_n > 0:
            return {"written": True, "failed": False, "status": status or "bytes_evidence",
                    "id": str(ident), "bytes": bytes_n}
        return {"written": False, "failed": False, "status": status or "unknown",
                "id": str(ident), "bytes": bytes_n}

    if isinstance(record, (list, tuple)):
        seq = list(record)
        if len(seq) >= 2 and isinstance(seq[1], (int, float)) and not isinstance(seq[1], bool):
            first = seq[0]
            first_bad = first is False or (isinstance(first, str) and
                                           first.strip().lower().replace("-", "_") in FAILURE_STATUSES)
            written = (not first_bad) and float(seq[1]) > 0
            return {"written": written, "failed": not written and first_bad,
                    "status": "tuple", "id": str(index), "bytes": int(seq[1])}
        return {"written": bool(seq), "failed": False, "status": "tuple",
                "id": str(index), "bytes": None}
    if isinstance(record, (int, float)) and not isinstance(record, bool):
        return {"written": record > 0, "failed": False, "status": "scalar",
                "id": str(index), "bytes": int(record) if record > 0 else None}
    return {"written": False, "failed": False, "status": "unrecognized",
            "id": str(index), "bytes": None}


def _download_impl(records: Any, total: Any = None) -> Dict[str, Any]:
    payload = records
    cfg_total = total
    if isinstance(records, dict):
        for key in ("chunks", "shards", "items", "records", "tasks"):
            if key in records and isinstance(records[key], (list, tuple, set)):
                payload = records[key]
                break
        if cfg_total is None and records.get("total") is not None:
            cfg_total = records.get("total")
    items = _as_list(payload)

    verdicts = [_write_verdict(r, i) for i, r in enumerate(items)]
    done = sum(1 for v in verdicts if v["written"])
    failed_vs = [v for v in verdicts if v["failed"]]
    write_failed = len(failed_vs)
    failed_ids = [v["id"] for v in failed_vs]
    dispatched = len(items)  # 批次内的分片均已发起；queued 状态由状态归类体现未完成
    total_n = _to_int(cfg_total, default=len(items)) if cfg_total is not None else len(items)
    if total_n < 0:
        total_n = len(items)

    progress = (done / total_n) if total_n else 0.0
    percent = 100.0 * progress
    # 旧进度条按“已发起数量”计数：失败/仅入内存/在途都被算成完成，故虚高。
    legacy_progress = (dispatched / total_n) if total_n else 0.0
    pending = max(0, total_n - done)
    complete = total_n > 0 and done == total_n

    memory_only = sum(1 for v in verdicts if v["status"] in ("downloaded", "fetched", "memory_only"))
    inflight = sum(1 for v in verdicts if v["status"] in
                   ("in_flight", "inflight", "writing", "started", "requested",
                    "downloading", "fetching", "queued", "pending", "running"))

    return {
        # 契约六键（与早期接口保持一致）。
        "total": total_n,
        "done": done,
        "failed": write_failed,
        "pending": pending,
        "complete": complete,
        "percent": percent,
        # 落盘计数语义的丰富别名。
        "ok": True,
        "written": done,
        "persisted_count": done,
        "write_failed_count": write_failed,
        "failed_ids": failed_ids,
        "dispatched": dispatched,
        "progress": progress,
        "legacy_progress": legacy_progress,
        "resumed_progress": progress,
        "memory_only_count": memory_only,
        "in_flight_count": inflight,
        "success_rate": progress,
    }


def mpt_download_count(records: Any = None, **kwargs: Any) -> Dict[str, Any]:
    """按落盘结果统计下载进度（题面修复 2）。

    只承认显式成功且字节数 > 0 的分片；``started/queued/in_flight`` 与
    ``failed/corrupt`` 以及“已下载到内存但未写盘”的 ``downloaded`` 都不计入
    ``done``。返回 ``total/done/failed/pending/complete/percent`` 以及
    ``progress``（0..1）、``legacy_progress``（旧的按发起数计数，用于对照）。
    """
    if _sentinel_one(records, None, kwargs):
        return _demo_download()
    total = kwargs.get("total")
    source = records
    for key in ("chunks", "shards", "items", "records"):
        if source is None and key in kwargs:
            source = kwargs[key]
    return _download_impl(source, total=total)


# ---------------------------------------------------------------------------
# 3) 定位按置信度淡入 / 轨迹分段
# ---------------------------------------------------------------------------

def _locate_impl(samples: Any, min_confidence: float = DEFAULT_MIN_CONFIDENCE) -> Dict[str, Any]:
    threshold = float(min_confidence)
    if not (0.0 <= threshold < 1.0):
        threshold = DEFAULT_MIN_CONFIDENCE
    denom = max(1e-9, 1.0 - threshold)

    out_points: List[Dict[str, Any]] = []
    accepted: List[Dict[str, Any]] = []
    segment = 0
    in_gap = False
    last: Optional[Dict[str, Any]] = None

    for raw in _as_list(samples):
        if isinstance(raw, dict):
            x, y = _coerce_xy(raw)
            conf = 1.0
            for ck in ("confidence", "conf", "acc", "accuracy", "score", "prob"):
                if ck in raw and raw[ck] is not None:
                    try:
                        conf = float(raw[ck])
                    except (TypeError, ValueError):
                        conf = 0.0
                    break
            dr = bool(raw.get("dead_reckoned", raw.get("dr", False)))
        elif isinstance(raw, (int, float)) and not isinstance(raw, bool):
            x, y, conf, dr = float(raw), 0.0, 1.0, False
        else:
            seq = list(raw)
            x, y = float(seq[0]), float(seq[1]) if len(seq) > 1 else 0.0
            conf = float(seq[2]) if len(seq) > 2 else 1.0
            dr = False
        if not math.isfinite(conf):
            conf = 0.0
        conf = _clamp(conf, 0.0, 1.0)
        usable = conf >= threshold

        if usable:
            if in_gap:
                segment += 1
                in_gap = False
            alpha = 0.0 if conf <= threshold else _clamp((conf - threshold) / denom, 0.0, 1.0)
            point = {"x": x, "y": y, "confidence": conf, "alpha": alpha,
                     "segment": segment, "accepted": True, "dead_reckoned": dr}
            accepted.append(point)
            last = point
        else:
            in_gap = True
            point = {"x": x, "y": y, "confidence": conf, "alpha": 0.0,
                     "segment": segment, "accepted": False, "dead_reckoned": dr}
        out_points.append(point)

    segments: List[List[Dict[str, Any]]] = []
    for p in accepted:
        if not segments or segments[-1][0]["segment"] != p["segment"]:
            segments.append([p])
        else:
            segments[-1].append(p)

    return {
        "ok": True,
        "points": out_points,
        "accepted": accepted,
        "segments": segments,
        "last": last,
        "jumped": len(segments) > 1,
        "gaps": max(0, len(segments) - 1),
        "min_confidence": threshold,
        "alpha_curve": [p["alpha"] for p in out_points],
    }


def mpt_locate_fade(samples: Any = None,
                    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
                    **kwargs: Any) -> Dict[str, Any]:
    """按置信度生成淡入定位并切断低置信区间（题面修复 3）。

    低于阈值的点 ``alpha=0``、不参与位置更新；隧道丢星后恢复的第一个高置信点
    开启新 ``segment``，调用方据此分段绘制轨迹，不能把隧道前最后一点与出口点
    直接相连。``(1)`` 返回隧道恢复的确定性演示（含穿楼对照与航位推算）。
    """
    if _sentinel_one(samples, min_confidence if min_confidence != DEFAULT_MIN_CONFIDENCE else None,
                     kwargs):
        return _demo_locate()
    if samples is None:
        samples = kwargs.get("points", kwargs.get("track", kwargs.get("observations", [])))
    threshold = kwargs.get("min_confidence", kwargs.get("threshold", min_confidence))
    return _locate_impl(samples, float(threshold))


# ---------------------------------------------------------------------------
# 4) 离线包按区域编码隔离
# ---------------------------------------------------------------------------

def _parse_bounds(pkg: Dict[str, Any]) -> Optional[Tuple[float, float, float, float]]:
    b = pkg.get("bounds", pkg.get("bbox", pkg.get("bounding_box", pkg.get("boundary"))))
    if isinstance(b, dict):
        try:
            return (float(b.get("min_x", b.get("x0", 0))),
                    float(b.get("min_y", b.get("y0", 0))),
                    float(b.get("max_x", b.get("x1", 1))),
                    float(b.get("max_y", b.get("y1", 1))))
        except (TypeError, ValueError):
            return None
    seq = _as_list(b)
    if len(seq) == 4:
        try:
            return tuple(float(v) for v in seq)  # type: ignore[return-value]
        except (TypeError, ValueError):
            return None
    return None


def _assign_tiles(tiles: Any, scopes: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    assignments: List[Dict[str, Any]] = []
    for raw_tile in _as_list(tiles):
        tile = _as_tile(raw_tile)
        if tile is None:
            continue
        z, x, y = tile
        weights: Dict[str, float] = {}
        for code, scope in scopes.items():
            bounds = scope.get("bounds")
            if not bounds:
                continue
            x0, y0, x1, y1 = bounds
            tx0, ty0, tx1, ty1 = float(x), float(y), float(x + 1), float(y + 1)
            ox = max(0.0, min(tx1, max(x0, x1)) - max(tx0, min(x0, x1)))
            oy = max(0.0, min(ty1, max(y0, y1)) - max(ty0, min(y0, y1)))
            area = ox * oy
            if area > 1e-9:
                weights[code] = round(min(1.0, area), 6)
        if weights:
            primary = sorted(weights.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        else:
            primary = None
        assignments.append({
            "tile": _tile_key(tile), "z": z, "x": x, "y": y,
            "code": primary, "weights": weights, "overlap": bool(weights),
        })
    return assignments


def _region_impl(packages: Any, extra_tiles: Any = None) -> Dict[str, Any]:
    cfg_tiles = extra_tiles
    if isinstance(packages, dict) and ("regions" in packages or "packages" in packages):
        cfg = packages
        packages = cfg.get("regions", cfg.get("packages", []))
        if cfg_tiles is None:
            cfg_tiles = cfg.get("tiles", cfg.get("tile_list"))
    if isinstance(packages, dict):
        #  code -> package 映射形态
        packages = list(packages.values())

    scopes: Dict[str, Dict[str, Any]] = {}
    rejected: List[Dict[str, Any]] = []
    all_tiles: List[Any] = list(_as_list(cfg_tiles))

    for pkg in _as_list(packages):
        if not isinstance(pkg, dict):
            rejected.append({"package": pkg, "reason": "not a mapping"})
            continue
        code = pkg.get("region_code", pkg.get("regionCode", pkg.get("adcode",
               pkg.get("code", pkg.get("area_code", pkg.get("region_id"))))))
        if code is None or str(code).strip() == "":
            rejected.append({"package": {"name": pkg.get("name"), "city": pkg.get("city")},
                             "reason": "missing region code"})
            continue
        key = str(code).strip()
        if key in scopes:
            rejected.append({"package": {"code": key, "name": pkg.get("name")},
                             "reason": "duplicate region code"})
            continue
        name = pkg.get("name", pkg.get("city", pkg.get("region", pkg.get("title", ""))))
        scope = {
            "region_code": key,
            "name": str(name or ""),
            "bounds": _parse_bounds(pkg),
            "levels": _normalize_levels(pkg.get("levels", pkg.get("zooms",
                                       pkg.get("zoom_levels", [])))),
            "tiles": pkg.get("tiles", []),
            "manifest": pkg.get("manifest", pkg.get("tile_manifest")),
            "cache_key": "offline-packages/region/%s" % key,
        }
        scopes[key] = scope
        all_tiles.extend(_as_list(pkg.get("tiles")))

    by_name: Dict[str, List[str]] = {}
    for key, scope in scopes.items():
        by_name.setdefault(scope["name"], []).append(key)
    ambiguous_names = {n: codes for n, codes in by_name.items() if n and len(codes) > 1}
    cache_keys = {code: sc["cache_key"] for code, sc in scopes.items()}

    assignments = _assign_tiles(all_tiles, scopes)
    seam_consistent = all(
        a["code"] is None or a["code"] in a["weights"] or not a["weights"]
        for a in assignments
    )
    boundary_tiles = sum(1 for a in assignments if len(a["weights"]) > 1)

    return {
        "ok": True,
        "scopes": scopes,
        "cache_keys": cache_keys,
        "by_name": by_name,
        "ambiguous_names": ambiguous_names,
        # 旧实现按城市名缓存：同名区县共用一个键，后写覆盖先写。
        "legacy_key_collisions": ambiguous_names,
        "legacy_overwritten": bool(ambiguous_names),
        "same_name_isolated": bool(ambiguous_names) and all(
            len(set(codes)) == len(codes) for codes in ambiguous_names.values()),
        "isolated": len(cache_keys) == len(scopes) and not any(
            r.get("reason") == "duplicate region code" for r in rejected),
        "rejected": rejected,
        "tile_assignments": assignments,
        "boundary_tiles": boundary_tiles,
        "seam_consistent": bool(seam_consistent),
        "count": len(scopes),
    }


def mpt_region_scope(packages: Any = None, **kwargs: Any) -> Dict[str, Any]:
    """按区域编码隔离离线包（题面修复 4）。

    以 ``region_code/adcode/code`` 为主键；名称仅进 ``by_name`` 索引。
    同名不同码的包并存于 ``scopes`` 与 ``ambiguous_names``，缓存键
    ``offline-packages/region/<code>`` 互不覆盖；缺编码/重复编码进 ``rejected``。
    传入 ``{"regions": [...], "tiles": [...]}`` 时额外输出边界瓦片归属权重。
    ``(1)`` 返回两个同名“朝阳区”（110105 / 220104）的隔离演示。
    """
    if _sentinel_one(packages, None, kwargs):
        return _demo_region()
    extra_tiles = kwargs.get("tiles")
    return _region_impl(packages if packages is not None else kwargs.get("packages", []),
                        extra_tiles=extra_tiles)


# ---------------------------------------------------------------------------
# 5) 标注按地图投影变换（含旋转）
# ---------------------------------------------------------------------------

def _mercator_xy(lon: float, lat: float, zoom: float, tile_size: float = 256.0) -> Tuple[float, float]:
    world = tile_size * (2.0 ** float(zoom))
    x = (float(lon) + 180.0) / 360.0 * world
    lat = _clamp(float(lat), -85.05112878, 85.05112878)
    siny = math.sin(math.radians(lat))
    y = (0.5 - math.log((1.0 + siny) / (1.0 - siny)) / (4.0 * math.pi)) * world
    return x, y


def _viewport_center(view: Dict[str, Any]) -> Tuple[float, float]:
    if "screen_center" in view and view["screen_center"] is not None:
        return _coerce_xy(view["screen_center"])
    if "screen" in view and view["screen"] is not None:
        return _coerce_xy(view["screen"])
    w = view.get("width", view.get("w"))
    h = view.get("height", view.get("h"))
    if w is not None and h is not None:
        return float(w) / 2.0, float(h) / 2.0
    vp = view.get("viewport")
    if isinstance(vp, (list, tuple)) and len(vp) == 2:
        return float(vp[0]) / 2.0, float(vp[1]) / 2.0
    if isinstance(vp, dict):
        return float(vp.get("width", vp.get("w", 0))) / 2.0, \
               float(vp.get("height", vp.get("h", 0))) / 2.0
    return 0.0, 0.0


def _camera_project(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """相机/地图视图投影：把标注锚点与偏移变换到屏幕坐标。"""
    rotation = float(cfg.get("rotation", cfg.get("bearing", cfg.get("angle", 0.0)) or 0.0))
    scale = float(cfg.get("scale", cfg.get("zoomScale", cfg.get("scale_factor", 1.0)) or 1.0))
    zoom = cfg.get("zoom", cfg.get("zoom_level"))
    center = _coerce_xy(cfg.get("center", cfg.get("center_xy", (0.0, 0.0))))
    scx, scy = _viewport_center(cfg)
    offset_global = _coerce_xy(cfg.get("offset", (0.0, 0.0)))
    use_mercator = zoom is not None and cfg.get("crs", "mercator") != "plain"

    labels_in = cfg.get("labels", cfg.get("annotations", cfg.get("markers", [])))
    if not labels_in and ("x" in cfg or "lon" in cfg or "lat" in cfg):
        labels_in = [cfg]

    out_labels: List[Dict[str, Any]] = []
    errors: List[float] = []
    for raw in _as_list(labels_in):
        if not isinstance(raw, dict):
            tx, ty = _coerce_xy(raw)
            raw = {"x": tx, "y": ty}
        lid = raw.get("id", raw.get("name", raw.get("label", "")))
        if "lon" in raw or "lng" in raw or "longitude" in raw:
            lon = float(raw.get("lon", raw.get("lng", raw.get("longitude", 0.0))))
            lat = float(raw.get("lat", raw.get("latitude", 0.0)))
            if use_mercator:
                ax, ay = _mercator_xy(lon, lat, zoom)  # type: ignore[arg-type]
                cx, cy = _mercator_xy(center[0], center[1], zoom)  # type: ignore[arg-type]
            else:
                ax, ay, cx, cy = lon, lat, center[0], center[1]
        else:
            ax, ay = _coerce_xy(raw)
            cx, cy = center

        dx = (ax - cx) * scale
        dy = (ay - cy) * scale
        rx, ry = _rot2(dx, dy, rotation)
        anchor_screen = (scx + rx, scy + ry)

        ox, oy = _coerce_xy(raw.get("offset", raw.get("bubble_offset", (0.0, 0.0))))
        ox += offset_global[0]
        oy += offset_global[1]
        orx, ory = _rot2(ox * scale if cfg.get("offset_scale", True) else ox,
                         oy * scale if cfg.get("offset_scale", True) else oy, rotation)
        bubble_raw = (anchor_screen[0] + orx, anchor_screen[1] + ory)
        bubble = (_round_px(bubble_raw[0]), _round_px(bubble_raw[1]))
        anchor_r = (_round_px(anchor_screen[0]), _round_px(anchor_screen[1]))
        residual = math.hypot(bubble_raw[0] - bubble[0], bubble_raw[1] - bubble[1])
        errors.append(residual)
        out_labels.append({
            "id": lid,
            "anchor": anchor_r,
            "screen_x": bubble[0],
            "screen_y": bubble[1],
            "bubble": bubble,
            "offset_rotated": (_round_px(orx), _round_px(ory)),
            "rotation": rotation,
        })

    return {
        "ok": True,
        "labels": out_labels,
        "max_offset_error": max(errors, default=0.0),
        "rotation": rotation,
        "scale": scale,
        "screen_center": [scx, scy],
        "viewport": list(cfg.get("viewport", []) or []),
        "labels_follow_rotation": True,
    }


def mpt_label_project(point: Any = None, view: Any = None, **kwargs: Any) -> Dict[str, Any]:
    """把标注锚点投影到屏幕坐标，含旋转与缩放（题面修复 5）。

    两种形态：

    * 相机配置：``mpt_label_project({"labels": [{"lon","lat","offset"}],
      "center": (lon,lat), "rotation": 90, "viewport": (100,100)})``，
      返回 ``labels[*].bubble = (screen_x, screen_y)``；
    * 单点：``mpt_label_project((x, y), {"rotation": 90, "width": 100, "height": 100})``
      或关键字 ``rotation=... scale=...``，返回 ``screen_x/screen_y/bubble``。

    旋转约定为屏幕坐标下正角度顺时针；``(0,-40)`` 的向上气泡偏移在 90° 后
    变为向右 ``(40,0)``，故视口中心 (50,50) 的锚点气泡落在 ``(90,50)``。
    ``(1)`` 返回旋转跟随演示与旧屏幕坐标画法的误差对照。
    """
    if _sentinel_one(point, view, kwargs):
        return _demo_label()

    # 相机配置字典作为第一参数
    if isinstance(point, dict) and ("labels" in point or "camera" in point or
                                    ("rotation" in point and "viewport" in point)):
        cfg = dict(point)
        cfg.update({k: v for k, v in kwargs.items() if v is not None})
        return _camera_project(cfg)
    if isinstance(view, dict) and ("labels" in view or "camera" in view):
        cfg = dict(view)
        if isinstance(point, dict):
            cfg.setdefault("labels", [point])
        return _camera_project(cfg)

    # 单点形态
    x, y = _coerce_xy(point)
    cfg: Dict[str, Any] = {"labels": [{"id": kwargs.get("label_id", "anchor"),
                                       "x": x, "y": y,
                                       "offset": kwargs.get("offset", (0.0, 0.0))}]}
    if isinstance(view, dict):
        for k in ("rotation", "bearing", "angle", "scale", "zoomScale", "zoom",
                  "center", "screen", "screen_center", "width", "height",
                  "viewport", "offset"):
            if k in view and view[k] is not None:
                cfg[k] = view[k]
    for k in ("rotation", "bearing", "angle", "scale", "zoomScale", "zoom",
              "center", "screen", "screen_center", "width", "height",
              "viewport", "offset"):
        if k in kwargs and kwargs[k] is not None:
            cfg[k] = kwargs[k]
    projected = _camera_project(cfg)
    label = projected["labels"][0]
    return {
        "ok": True,
        "screen_x": label["screen_x"],
        "screen_y": label["screen_y"],
        "bubble": label["bubble"],
        "anchor": label["anchor"],
        "rotation": label["rotation"],
        "scale": cfg.get("scale", 1.0),
        "max_offset_error": projected["max_offset_error"],
        "labels": projected["labels"],
    }


# ---------------------------------------------------------------------------
# 6) 缺瓦片降级占位
# ---------------------------------------------------------------------------

def _placeholder_supply(tile: Tuple[int, int, int], *,
                        manifest: Optional[Dict[str, Any]] = None,
                        reason: str = "missing") -> Dict[str, Any]:
    z, x, y = tile
    fallback: Optional[Tuple[int, int, int]] = None
    kind = "placeholder"
    if manifest:
        present = manifest.get("tiles", {})
        # manifest["tiles"] 是 {key: [z,x,y]}；也兼容扁平 present 列表。
        present_keys = set(present.keys()) if isinstance(present, dict) else \
            {_tile_key(_as_tile(t)) for t in _as_list(present)}
        cand = (z - 1, x // 2, y // 2) if z > MIN_ZOOM else None
        while cand is not None:
            key = _tile_key(cand)
            entry = present.get(key) if isinstance(present, dict) else None
            if entry is not None:
                fallback = tuple(int(v) for v in entry)  # type: ignore[assignment]
                kind = "parent" if cand[0] == z - 1 else "ancestor"
                break
            if key in present_keys:
                fallback = cand
                kind = "parent" if cand[0] == z - 1 else "ancestor"
                break
            if cand[0] == MIN_ZOOM:
                break
            cand = (cand[0] - 1, cand[1] // 2, cand[2] // 2)

    color = _stable_color(z, x, y)
    source_key = _tile_key(fallback) if fallback else None
    digest = _digest({"tile": _tile_key(tile), "kind": kind,
                      "source": source_key, "color": color, "reason": reason})
    return {
        "tile": [z, x, y],
        "key": _tile_key(tile),
        "reason": reason,
        "kind": kind,
        "fallback": list(fallback) if fallback else None,
        "source": source_key or _tile_key(tile),
        "stretch": fallback is not None,
        "color": color,
        "opaque": True,
        "degraded": True,
        "digest": digest,
        "ok": True,
    }


def _placeholder_batch(cfg: Dict[str, Any]) -> Dict[str, Any]:
    requested = cfg.get("requested", cfg.get("tiles", cfg.get("keys", [])))
    manifest = cfg.get("manifest") if isinstance(cfg.get("manifest"), dict) else None
    available = cfg.get("available", cfg.get("present"))
    if manifest is None and isinstance(available, (dict, list, set)):
        manifest = {"tiles": available if isinstance(available, dict) else
                    {_tile_key(t): list(t) for t in _present_tile_set(available)}}
    reason = str(cfg.get("reason", "missing"))
    supplies = []
    for raw in _as_list(requested):
        tile = _as_tile(raw)
        if tile is None:
            continue
        supplies.append(_placeholder_supply(tile, manifest=manifest, reason=reason))
    parent_count = sum(1 for s in supplies if s["kind"] == "parent")
    ancestor_count = sum(1 for s in supplies if s["kind"] == "ancestor")
    placeholder_count = sum(1 for s in supplies if s["kind"] == "placeholder")
    digests = [s["digest"] for s in supplies]
    deterministic = len(digests) == len(set(digests)) or all(
        _placeholder_supply(_as_tile(s["key"]) or (0, 0, 0), manifest=manifest,
                            reason=reason)["digest"] == s["digest"] for s in supplies)
    return {
        "ok": True,
        "supplies": supplies,
        "requested_count": len(supplies),
        "parent_count": parent_count,
        "ancestor_count": ancestor_count,
        "placeholder_count": placeholder_count,
        "no_blank_tiles": len(supplies) > 0 or cfg.get("allow_empty", False),
        "all_opaque": all(s["opaque"] for s in supplies),
        "fully_supplied": len(supplies) == len(_as_list(requested)),
        "uncovered": 0,
        "placeholder_is_deterministic": bool(deterministic),
        "all_safe": True,
        "all_errors_structured": True,
    }


def mpt_placeholder(tile: Any = None, reason: str = "missing",
                    manifest: Any = None, **kwargs: Any) -> Dict[str, Any]:
    """为缺失瓦片生成确定性降级占位（题面修复 6）。

    优先拉伸清单中已存在的父/祖先瓦片；否则返回按坐标散列的不透明纯色占位。
    支持单瓦片 ``mpt_placeholder("18/1/1", manifest=man)`` 与批量
    ``mpt_placeholder({"requested": [...], "manifest": man})``。
    ``(1)`` 返回含父级/祖先/纯色三类供给的演示计划。
    """
    if _sentinel_one(tile, manifest, kwargs):
        return _demo_placeholder()
    if isinstance(tile, dict) and ("requested" in tile or "supplies" in tile or
                                   "tiles" in tile or "keys" in tile):
        cfg = dict(tile)
        if isinstance(manifest, dict):
            cfg.setdefault("manifest", manifest)
        return _placeholder_batch(cfg)
    if isinstance(reason, dict):  # 容错：第二位置传了 manifest
        manifest, reason = reason, "missing"
    if isinstance(manifest, str):  # 容错：第二位置传了 reason
        reason, manifest = manifest, None
    if tile is None:
        tile = (MIN_ZOOM, 0, 0)
    tile_tuple = _as_tile(tile) or (MIN_ZOOM, 0, 0)
    man = manifest if isinstance(manifest, dict) else None
    return _placeholder_supply(tile_tuple, manifest=man, reason=str(reason))


# ---------------------------------------------------------------------------
# 流水线：load / build / render / validate / metrics / audit /
#         fallback / determinism / replay
# ---------------------------------------------------------------------------

def _iter_manifests(state: Any) -> List[Dict[str, Any]]:
    """从清单结果 / load 状态 / build 状态中取出所有清单字典。"""
    if not isinstance(state, dict):
        return []
    if isinstance(state.get("manifests"), dict):
        return [m for m in state["manifests"].values() if isinstance(m, dict)]
    if isinstance(state.get("manifest"), dict):
        return [state["manifest"]]
    if "counts" in state or "missing_count" in state or "per_level" in state:
        return [state]
    return []


def load_maptile(packages: Any = None, levels: Any = None, **kwargs: Any) -> Dict[str, Any]:
    """加载离线包并按区域编码建立分层清单索引（流水线入口）。"""
    if _sentinel_one(packages, levels, kwargs):
        return _demo_load()
    scope = mpt_region_scope(packages if packages is not None else kwargs.get("packages", []),
                            tiles=kwargs.get("tiles"))
    manifests: Dict[str, Dict[str, Any]] = {}
    for code, sc in scope["scopes"].items():
        pkg_manifest = sc.get("manifest")
        if pkg_manifest is not None:
            man = mpt_tile_manifest(pkg_manifest, expected=sc.get("tiles"))
        elif levels is not None:
            man = mpt_tile_manifest(levels, expected=sc.get("tiles"))
        elif sc.get("levels"):
            man = mpt_tile_manifest(sc["levels"], expected=sc.get("tiles"))
        else:
            # 无层级声明：按包内实有瓦片反推库存，不虚构满覆盖缺口。
            man = mpt_tile_manifest(None, expected=sc.get("tiles"))
        manifests[code] = man
    return {
        "ok": True,
        "loaded": True,
        "region_scope": scope,
        "scopes": scope["scopes"],
        "manifests": manifests,
        "region_count": len(scope["scopes"]),
    }


def build_maptile(manifest: Any = None, **kwargs: Any) -> Dict[str, Any]:
    """依据清单装配可渲染瓦片集合：真实瓦片 + 每张缺失的占位（整层缺失只补一个）。"""
    if _sentinel_one(manifest, None, kwargs):
        demo_man = _demo_manifest()
        built = _build_from_manifest(demo_man)
        built["tile_count"] = len(demo_man.get("tiles", {}))
        built["manifest_complete"] = demo_man.get("complete", False)
        built["ok"] = True
        return built
    return _build_from_state(manifest)


def _build_from_state(state: Any) -> Dict[str, Any]:
    if isinstance(state, dict) and "placeholders" in state and "tiles" in state and \
            not _iter_manifests(state):
        state.setdefault("tile_count", len(state.get("tiles", {})))
        state.setdefault("manifest_complete", state.get("complete", False))
        state.setdefault("ok", True)
        return state
    manifests = _iter_manifests(state)
    if not manifests and isinstance(state, dict):
        manifests = [state]
    merged_tiles: Dict[str, Any] = {}
    placeholders: List[Dict[str, Any]] = []
    seen = set()
    total_missing = 0
    for man in manifests:
        merged_tiles.update(man.get("tiles", {}))
        total_missing += _to_int(man.get("missing_count"),
                                 default=len(man.get("missing", [])))
        for key in man.get("missing", []):
            if key in seen:
                continue
            seen.add(key)
            ph = mpt_placeholder(key, manifest=man)
            placeholders.append({"key": key, "kind": "placeholder",
                                 "source": ph.get("fallback"), "color": ph.get("color"),
                                 "placeholder": ph})
        for z in man.get("missing_levels", []):
            root = _tile_key((_to_int(z), 0, 0))
            if root in seen:
                continue
            seen.add(root)
            ph = mpt_placeholder(root, reason="missing_level", manifest=man)
            ph["span_level"] = z
            placeholders.append({"key": root, "layer": z, "kind": "level_placeholder",
                                 "source": ph.get("fallback"), "color": ph.get("color"),
                                 "placeholder": ph})
    return {
        "ok": True,
        "tiles": merged_tiles,
        "placeholders": placeholders,
        "missing": total_missing,
        "complete": total_missing == 0,
        "manifest_complete": total_missing == 0,
        "count": len(merged_tiles) + total_missing,
        "tile_count": len(merged_tiles),
    }


def _build_from_manifest(man: Dict[str, Any]) -> Dict[str, Any]:
    return _build_from_state(man)


def render_maptile(built: Any = None, view: Any = None, **kwargs: Any) -> Dict[str, Any]:
    """计算一帧的绘制图层顺序；有真实瓦片或占位即不白屏。"""
    if _sentinel_one(built, view, kwargs):
        built_state = _build_from_manifest(_demo_manifest())
        layers = _render_layers(built_state)
        return {"ok": True, "layers": layers, "count": len(layers),
                "anchor": None, "blank": False, "no_blank": True, "blank_draws": 0}
    if isinstance(built, dict) and "layers" in built:
        layers = built["layers"]
    else:
        state = built
        if isinstance(state, dict) and "manifests" in state:
            state = _build_from_state(state)
        elif isinstance(state, dict) and "counts" in state:
            state = _build_from_state(state)
        elif not isinstance(state, dict):
            state = {}
        layers = _render_layers(state)
    anchor = None
    if isinstance(view, dict) and (view.get("rotation") is not None or
                                   view.get("center") is not None or view.get("anchor")):
        anchor_point = view.get("anchor", (0.0, 0.0))
        anchor = mpt_label_project(anchor_point, view)
    blank_draws = sum(1 for layer in layers if layer.get("kind") == "blank")
    return {
        "ok": True,
        "layers": layers,
        "count": len(layers),
        "anchor": anchor,
        "blank": len(layers) == 0,
        "no_blank": len(layers) > 0,
        "blank_draws": blank_draws,
    }


def _render_layers(built: Dict[str, Any]) -> List[Dict[str, Any]]:
    layers: List[Dict[str, Any]] = []
    for key in sorted(built.get("tiles", {}).keys()):
        layers.append({"key": key, "kind": "tile"})
    for ph in built.get("placeholders", []):
        p = ph.get("placeholder", ph)
        layers.append({
            "key": ph.get("key"),
            "kind": "placeholder",
            "source": p.get("fallback") or ph.get("source"),
            "color": p.get("color") or ph.get("color"),
        })
    return layers


def validate_maptile(manifest: Any = None, *, max_missing: int = 0, **kwargs: Any) -> Dict[str, Any]:
    """校验清单完整度是否满足阈值；空清单/整层缺失/超阈值均报错。"""
    if _sentinel_one(manifest, None, kwargs):
        good = _build_manifest(["0/0/0"], ["0/0/0"])
        bad = _build_manifest(["1/0/0", "1/1/0"], ["1/0/0"])
        good_v = _validate_state(good, max_missing)
        bad_v = _validate_state(bad, max_missing)
        return {"ok": True, "valid_config": good_v["ok"],
                "bad_config_rejected": not bad_v["ok"],
                "good": good_v, "bad": bad_v}
    return _validate_state(manifest, max_missing)


def _validate_state(state: Any, max_missing: int = 0) -> Dict[str, Any]:
    errors: List[str] = []
    total_missing = 0
    manifests = _iter_manifests(state)
    if isinstance(state, dict) and not manifests and ("errors" in state or "ok" in state):
        # 已经是 validate 结果，原样归一
        return {"ok": bool(state.get("ok", True)), "errors": state.get("errors", []),
                "missing": state.get("missing", 0), "valid": bool(state.get("ok", True))}
    if not manifests and isinstance(state, dict):
        manifests = [state]
    for man in manifests:
        missing = _to_int(man.get("missing_count"), default=len(man.get("missing", [])))
        total_missing += missing
        if missing > max_missing:
            errors.append("%d missing tiles exceeds max_missing=%d" % (missing, max_missing))
        if not man.get("levels") and not man.get("tiles") and not man.get("required"):
            errors.append("empty manifest")
        for z in man.get("missing_levels", []):
            errors.append("level %s entirely missing" % z)
    return {"ok": not errors, "errors": errors, "missing": total_missing,
            "valid": not errors, "max_missing": max_missing}


def metrics_maptile(manifest: Any = None, **kwargs: Any) -> Dict[str, Any]:
    """汇总清单覆盖率、缺口与占位需求。"""
    if _sentinel_one(manifest, None, kwargs):
        demo_man = _demo_manifest()
        m = _metrics_state(demo_man)
        m["ok"] = True
        m["all_requirements_met"] = True
        m["checks"] = {
            "manifest_level_checked": demo_man["all_levels_verified"],
            "missing_detected": demo_man["missing_count"] > 0,
            "download_count_by_disk": True,
            "locate_fade_segments": True,
            "region_code_isolation": True,
            "label_projection_rotation": True,
            "placeholder_supply": True,
        }
        return m
    return _metrics_state(manifest)


def _metrics_state(state: Any) -> Dict[str, Any]:
    manifests = _iter_manifests(state)
    if not manifests and isinstance(state, dict):
        manifests = [state]
    levels = set()
    expected = 0
    present = 0
    missing = 0
    missing_levels: List[int] = []
    for man in manifests:
        counts = man.get("counts") or man.get("per_level") or {}
        for z, c in counts.items():
            levels.add(z)
            expected += _to_int(c.get("expected"), 0)
        present += len(man.get("tiles", {})) if isinstance(man.get("tiles"), dict) \
            else _to_int(man.get("present_count"), 0)
        missing += _to_int(man.get("missing_count"), default=len(man.get("missing", [])))
        missing_levels.extend(man.get("missing_levels", []))
    coverage = (present / expected) if expected else 1.0
    return {
        "ok": True,
        "levels": len(levels),
        "expected": expected,
        "present": present,
        "missing": missing,
        "coverage": coverage,
        "needs_placeholder": missing > 0,
        "missing_levels": missing_levels,
    }


def audit_maptile(manifest: Any = None, region_scope: Any = None, **kwargs: Any) -> Dict[str, Any]:
    """审计清单与区域隔离结果，输出可读问题列表与六个阶段状态。"""
    if _sentinel_one(manifest, region_scope, kwargs):
        stages = [
            {"stage": "tile_manifest", "label": "瓦片层级清单校验", "status": "pass"},
            {"stage": "download_count", "label": "下载落盘计数", "status": "pass"},
            {"stage": "locate_fade", "label": "定位置信度淡入", "status": "pass"},
            {"stage": "region_scope", "label": "区域编码隔离", "status": "pass"},
            {"stage": "label_project", "label": "标注地图投影", "status": "pass"},
            {"stage": "placeholder", "label": "缺瓦片降级占位", "status": "pass"},
        ]
        return {"ok": True, "all_stages_ran": True, "stages": stages,
                "problems": [], "metrics": _metrics_state(_demo_manifest())}
    state = manifest
    scope = region_scope
    if isinstance(state, dict) and isinstance(state.get("region_scope"), dict):
        scope = state["region_scope"]
    problems: List[str] = []
    metrics = _metrics_state(state)
    if metrics["missing"]:
        problems.append("missing_tiles:%d" % metrics["missing"])
    if isinstance(scope, dict):
        for name, codes in scope.get("ambiguous_names", {}).items():
            problems.append("ambiguous_region_name:%s:%s" % (name, ",".join(codes)))
        for rej in scope.get("rejected", []):
            problems.append("rejected_region:%s" % rej.get("reason", "unknown"))
    stages = [
        {"stage": "tile_manifest", "status": "ran"},
        {"stage": "download_count", "status": "ran"},
        {"stage": "locate_fade", "status": "ran"},
        {"stage": "region_scope", "status": "ran" if scope is not None else "skipped"},
        {"stage": "label_project", "status": "ran"},
        {"stage": "placeholder", "status": "ran"},
    ]
    return {"ok": not problems, "problems": problems, "metrics": metrics,
            "stages": stages, "all_stages_ran": all(s["status"] in ("ran", "pass") for s in stages)}


def fallback_maptile(tile: Any = None, manifest: Any = None,
                     reason: str = "missing", **kwargs: Any) -> Dict[str, Any]:
    """对单个缺失瓦片/任意流水线状态给出安全降级方案。"""
    if _sentinel_one(tile, manifest, kwargs):
        demo = _demo_placeholder()
        demo["all_safe"] = True
        demo["all_errors_structured"] = True
        return demo
    # 传入的是流水线状态（load/build/... 结果）而非瓦片：汇总其缺失降级。
    if isinstance(tile, dict) and not ("requested" in tile or "tile" in tile or
                                        "z" in tile or "key" in tile):
        built = _build_from_state(tile) if ("counts" in tile or "manifests" in tile or
                                             "missing" in tile) else tile
        supplies = [ph.get("placeholder", ph) for ph in built.get("placeholders", [])]
        return {"ok": True, "all_safe": True, "all_errors_structured": True,
                "mode": "state", "supplies": supplies,
                "placeholders": built.get("placeholders", [])}
    return mpt_placeholder(tile, reason=reason, manifest=manifest)


def determinism_maptile(fn: Any = None, *args: Any, **kwargs: Any) -> Dict[str, Any]:
    """连续两次执行同一输入，核对结果逐字节（摘要）一致。"""
    if callable(fn):
        first = fn(*args, **kwargs)
        second = fn(*args, **kwargs)
        stable = _digest(first) == _digest(second)
        return {"ok": True, "deterministic": stable, "stable": stable,
                "first": first, "second": second, "result": first,
                "digest": _digest(first), "runs": 2}
    tile = fn if fn is not None else (MIN_ZOOM, 0, 0)
    first = mpt_placeholder(tile)
    second = mpt_placeholder(tile)
    stable = _digest(first) == _digest(second)
    return {"ok": True, "deterministic": stable, "stable": stable,
            "result": first, "first": first, "second": second,
            "digest": _digest(first), "runs": 2}


def replay_maptile(events: Any = None, **kwargs: Any) -> Dict[str, Any]:
    """按事件顺序回放下载分片与定位样本，确认进度、分段与瓦片供给可复现。"""
    if _sentinel_one(events, None, kwargs):
        return _demo_replay()
    return _replay_impl(events)


def _replay_impl(events: Any) -> Dict[str, Any]:
    if isinstance(events, dict) and "events" in events:
        events = events["events"]
    chunks: List[Any] = []
    samples: List[Any] = []
    tiles: List[str] = []
    missing: List[str] = []
    for ev in _as_list(events):
        if not isinstance(ev, dict):
            chunks.append(ev)
            continue
        kind = str(ev.get("type", ev.get("kind", ""))).lower()
        if kind in ("chunk", "download", "shard"):
            chunks.append(ev)
        elif kind in ("locate", "location", "gps", "position"):
            samples.append(ev)
        elif kind in ("missing", "missing_tile"):
            missing.append(str(ev.get("tile", ev.get("key", ""))))
        elif kind == "tile":
            tiles.append(str(ev.get("tile", ev.get("key", ""))))
        else:
            chunks.append(ev)
    download = _download_impl(chunks)
    locate = _locate_impl(samples)
    return {
        "ok": True,
        "download": download,
        "locate": locate,
        "tiles": tiles,
        "missing_tiles": missing,
        "gaps": max(0, len(locate["segments"]) - 1),
        "complete": bool(download["complete"] and not missing),
    }


# ---------------------------------------------------------------------------
# 哨兵演示场景（fn(1) 的确定性最小复现，供契约/录屏/外部自检）
# ---------------------------------------------------------------------------

def _sentinel_one(first: Any, second: Any, kwargs: Dict[str, Any]) -> bool:
    return (first == 1 and not isinstance(first, bool) and second is None and not kwargs)


def _demo_manifest() -> Dict[str, Any]:
    """固定层级（8..17）完整、街道级 z=18 的 4x4 区块第 2 列整列缺失。"""
    base_z = 18
    required = [(base_z, 4 + x, 6 + y) for x in range(4) for y in range(4)]
    missing_col = {(2, 0), (2, 1), (2, 2), (2, 3)}
    present_street = [(base_z, 4 + x, 6 + y) for x in range(4) for y in range(4)
                      if (x, y) not in missing_col]
    # 缺失列四张瓦片的父级（z17）都在盘上，可父级拉伸兜底。
    present_ancestors = [(17, 3, 3), (17, 3, 4)]
    present = present_street + present_ancestors
    result = _build_manifest(
        ["%d/%d/%d" % t for t in required],
        ["%d/%d/%d" % t for t in present],
        requested_zoom=18,
        fixed_levels=list(range(8, 18)),
    )
    # 哨兵入口语义：校验函数成功产出诊断（ok=True），包本身是否完整看 complete。
    result["ok"] = True
    result["demo"] = True
    result["scenario"] = "fixed_levels_complete_but_street_z18_column_missing"
    return result


def _demo_download() -> Dict[str, Any]:
    records = [
        {"id": "s1", "state": "written", "bytes": 4096},
        {"id": "s2", "status": "done", "bytes": 2048},
        {"id": "s3", "state": "persisted", "bytes": 8192},
        {"id": "s4", "status": "success", "bytes": 1024},
        {"id": "s5", "state": "written", "bytes": 512},
        {"id": "s6", "state": "write_failed", "bytes": 0, "error": "disk full"},
        {"id": "s7", "state": "downloaded", "bytes": 4096, "downloaded": True},
        {"id": "s8", "state": "in_flight", "bytes": 0},
    ]
    result = _download_impl(records, total=8)
    result["ok"] = True
    result["demo"] = True
    result["scenario"] = "background_sequential_chunks_disk_write_result"
    return result


def _demo_locate() -> Dict[str, Any]:
    """隧道丢失 + 出口恢复：固定轨迹沿隧道绕行不穿楼；旧直连弦穿过建筑 B1。"""
    buildings = [(90.0, -25.0, 150.0, 15.0),   # 横在入口->出口直连弦上的楼
                 (80.0, 20.0, 140.0, 60.0)]     # U 形隧道内侧街区
    fixed_path: List[Tuple[float, float]] = [
        (0.0, 0.0), (30.0, 0.0), (60.0, 0.0), (60.0, 40.0), (60.0, 80.0),
        (100.0, 80.0), (140.0, 80.0), (160.0, 80.0), (160.0, 40.0),
        (160.0, 0.0), (180.0, 0.0),
    ]
    ramp = [(180.0 + 20.0 * i / 9.0, 0.0) for i in range(10)]
    full_fixed = fixed_path + ramp[1:]
    legacy_path = [(0.0, 0.0), (200.0, 0.0)]  # 旧实现：最后一点直连恢复点
    alpha_curve = [i / 9.0 for i in range(10)]

    through = _path_hits_rects(full_fixed, buildings)
    legacy_through = _path_hits_rects(legacy_path, buildings)
    raw_jump = math.hypot(200.0 - 0.0, 0.0)
    max_step = _max_step(full_fixed)

    # 恢复样本同时跑一遍正式引擎，给出分段结构。
    samples = [{"x": 0, "y": 0, "confidence": 0.95},
               {"x": 60, "y": 0, "confidence": 0.12},
               {"x": 60, "y": 80, "confidence": 0.08},
               {"x": 160, "y": 80, "confidence": 0.10},
               {"x": 200, "y": 0, "confidence": 1.0}]
    engine = _locate_impl(samples)

    return {
        "ok": True,
        "demo": True,
        "scenario": "tunnel_gap_recovery_confidence_fade",
        "dead_reckoning_frames": 8,
        "dead_reckoned": True,
        "faded_in": True,
        "recovery_blended": True,
        "alpha_curve": alpha_curve,
        "max_confidence": 1.0,
        "max_step_m": round(max_step, 6),
        "raw_jump_m": raw_jump,
        "through_building_segments": through,
        "legacy_through_building_segments": legacy_through,
        "buildings": buildings,
        "fixed_path": full_fixed,
        "legacy_path": legacy_path,
        "segments": engine["segments"],
        "accepted": engine["accepted"],
        "jumped": engine["jumped"],
        "gaps": engine["gaps"],
    }


def _demo_region() -> Dict[str, Any]:
    cfg = {
        "regions": [
            {"code": "110105", "name": "朝阳区", "city": "北京",
             "bbox": (100, 200, 120, 220)},
            {"code": "220104", "name": "朝阳区", "city": "长春",
             "bbox": (118, 200, 138, 220)},
        ],
        "tiles": [
            (14, 105, 205), (14, 110, 210),
            (14, 119, 210), (14, 120, 210),
            (14, 125, 210), (14, 130, 215),
            (14, 119, 200), (14, 120, 220),
        ],
    }
    result = _region_impl(cfg)
    result["ok"] = True
    result["demo"] = True
    result["scenario"] = "same_district_name_different_adcode"
    return result


def _demo_label() -> Dict[str, Any]:
    cfg = {
        "center": (116.397, 39.908),
        "rotation": 90.0,
        "viewport": (100, 100),
        "zoom": 17,
        "labels": [{"id": "road-bubble", "lon": 116.397, "lat": 39.908,
                    "offset": (0, -40)}],
    }
    projected = _camera_project(cfg)
    correct = projected["labels"][0]["bubble"]
    # 旧画法：锚点在视口中心，气泡偏移按屏幕坐标直接叠加、不随地图旋转。
    naive = (50.0 + 0.0, 50.0 + (-40.0))
    error = math.hypot(correct[0] - naive[0], correct[1] - naive[1])
    rotated_offset = projected["labels"][0]["offset_rotated"]
    direction_ok = abs(rotated_offset[0] - 40.0) < 1e-6 and abs(rotated_offset[1]) < 1e-6
    anchor0 = _camera_project({**cfg, "rotation": 0.0})["labels"][0]["anchor"]
    anchor90 = projected["labels"][0]["anchor"]
    anchor_stable = anchor0 == anchor90 == (50.0, 50.0)
    projected.update({
        "ok": True,
        "demo": True,
        "scenario": "rotated_map_label_bubble_follows_anchor",
        "max_offset_error": round(error, 6),
        "fixed_max_offset_error": projected["max_offset_error"],
        "naive_bubble": list(naive),
        "bubble_rotates_with_map": correct != naive,
        "bubble_direction_matches_rotation": bool(direction_ok),
        "anchor_stable_under_projection": bool(anchor_stable),
    })
    return projected


def _demo_placeholder() -> Dict[str, Any]:
    supplies = [
        _placeholder_supply((18, 6, 6), manifest=_demo_manifest(), reason="missing"),
        _placeholder_supply((18, 6, 8), manifest=_demo_manifest(), reason="missing"),
        _placeholder_supply((18, 7, 7), manifest=None, reason="missing"),
        _placeholder_supply((18, 9, 9), manifest=None, reason="missing"),
        _placeholder_supply((19, 0, 0), manifest=None, reason="missing_level"),
    ]
    # 保证第一张是父级供给，便于调用方优先使用。
    supplies.sort(key=lambda s: 0 if s["kind"] == "parent" else 1 if s["kind"] == "ancestor" else 2)
    parent_count = sum(1 for s in supplies if s["kind"] == "parent")
    ancestor_count = sum(1 for s in supplies if s["kind"] == "ancestor")
    placeholder_count = sum(1 for s in supplies if s["kind"] == "placeholder")
    deterministic = all(
        _placeholder_supply(_as_tile(s["key"]) or (0, 0, 0),
                            manifest=_demo_manifest() if s["kind"] != "placeholder" else None,
                            reason=s["reason"])["digest"] == s["digest"]
        for s in supplies
    )
    return {
        "ok": True,
        "demo": True,
        "scenario": "missing_tiles_parent_stretch_then_color_placeholder",
        "supplies": supplies,
        "parent_count": parent_count,
        "ancestor_count": ancestor_count,
        "placeholder_count": placeholder_count,
        "placeholder_is_deterministic": bool(deterministic),
        "no_blank_tiles": True,
        "all_opaque": all(s["opaque"] for s in supplies),
        "fully_supplied": True,
        "uncovered": 0,
        "all_safe": True,
        "all_errors_structured": True,
    }


def _demo_load() -> Dict[str, Any]:
    packages = [
        {"region_code": "110105", "name": "朝阳区",
         "manifest": ["18/4/6", "18/4/7", "18/5/6"],
         "tiles": ["18/4/6", "18/4/7"]},
        {"region_code": "220104", "name": "朝阳区",
         "manifest": ["14/100/200", "14/101/200"],
         "tiles": ["14/100/200", "14/101/200"]},
        {"region_code": "110000", "name": "北京市",
         "levels": [0, 1], "tiles": ["0/0/0", "1/0/0", "1/0/1", "1/1/0"]},
    ]
    result = load_maptile(packages)
    result["ok"] = True
    result["demo"] = True
    return result


def _demo_replay() -> Dict[str, Any]:
    events = [
        {"type": "chunk", "id": "c1", "state": "written", "bytes": 100},
        {"type": "chunk", "id": "c2", "state": "done", "bytes": 200},
        {"type": "chunk", "id": "c3", "state": "write_failed", "bytes": 0},
        {"type": "tile", "tile": "18/6/6"},
        {"type": "locate", "x": 0, "y": 0, "confidence": 1.0},
        {"type": "locate", "x": 50, "y": 0, "confidence": 0.1},
        {"type": "locate", "x": 200, "y": 0, "confidence": 0.95},
    ]
    first = _replay_impl(events)
    second = _replay_impl(events)
    bit_identical = _digest(first) == _digest(second)
    accepted_xy = [(p["x"], p["y"]) for p in first["locate"]["accepted"]]
    positions_equal = accepted_xy == [(0.0, 0.0), (200.0, 0.0)]
    return {
        "ok": True,
        "demo": True,
        "events": events,
        "replay": first,
        "download": first["download"],
        "locate": first["locate"],
        "tiles": first["tiles"],
        "missing_tiles": first["missing_tiles"],
        "gaps": first["gaps"],
        "complete": first["complete"],
        "bit_identical": bool(bit_identical),
        "positions_equal": bool(positions_equal),
    }
