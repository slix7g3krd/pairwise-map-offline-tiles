"""离线地图瓦片清单与定位恢复。

本模块收敛线上暴露的一组问题：

* 瓦片：下载完成后按层级清单校验，缺失瓦片走父级/占位降级；
* 下载：进度只按真正落盘成功的分片计数；
* 定位：低置信度区间淡出且不插值，避免恢复时拉出穿楼长线；
* 离线包：以区域编码而非地名隔离，同名区县互不覆盖；
* 标注：气泡按地图投影（含旋转）而不是屏幕坐标定位；
* 降级：整层缺失时用整层占位而不是逐张枚举，界面不留白。

所有函数均为纯函数：不读写全局状态，同一输入得到同一输出，便于回放。
"""

from __future__ import annotations

import math
from typing import Any, Dict, Iterable, List, Optional, Tuple

# 定位置信度低于该值时视为不可用：瓦片/轨迹都不应跨过该点插值。
LOCATE_MIN_CONFIDENCE = 0.35
# 瓦片清单的合法性边界。
MIN_ZOOM = 0
MAX_ZOOM = 30


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------

def _as_levels(levels: Any) -> List[int]:
    """把调用方传入的层级描述归一成升序去重的整数列表。"""
    if levels is None:
        return []
    if isinstance(levels, int):
        if levels < 0:
            raise ValueError("level must be >= 0")
        # 传单个整数时理解为“覆盖 0..level”。
        return list(range(levels + 1))
    if isinstance(levels, dict):
        seq: Iterable[Any] = levels.keys()
    else:
        seq = levels
    out = set()
    for item in seq:
        if isinstance(item, bool):
            raise ValueError("bool is not a valid zoom level")
        if isinstance(item, (list, tuple, set)):
            out.update(_as_levels(item))
            continue
        z = int(item)
        if z < MIN_ZOOM or z > MAX_ZOOM:
            raise ValueError("zoom level out of range: %s" % z)
        out.add(z)
    return sorted(out)


def _tile_at(level: int, x: int, y: int) -> Tuple[int, int, int]:
    size = 1 << level
    if not (0 <= x < size and 0 <= y < size):
        raise ValueError("tile (%s,%s) outside level %s" % (x, y, level))
    return (level, x, y)


def _parent(tile: Tuple[int, int, int]) -> Optional[Tuple[int, int, int]]:
    z, x, y = tile
    if z == MIN_ZOOM:
        return None
    return (z - 1, x // 2, y // 2)


def _as_manifest(value: Any) -> Dict[str, Any]:
    """把任意输入归一成清单结构；非清单输入视为空清单。"""
    if isinstance(value, dict):
        return value
    return {"tiles": {}, "missing": [], "levels": [], "counts": {}}


def _as_tile(tile: Any) -> Tuple[int, int, int]:
    """把 ``z/x/y`` 字符串、dict、序列或单个层级归一为三元组。"""
    if isinstance(tile, str):
        parts = tile.split("/")
        if len(parts) == 3:
            return (int(parts[0]), int(parts[1]), int(parts[2]))
        if len(parts) == 1:
            return (int(parts[0]), 0, 0)
        raise ValueError("bad tile key: %s" % tile)
    if isinstance(tile, dict):
        return int(tile["z"]), int(tile["x"]), int(tile["y"])
    if isinstance(tile, bool):
        raise ValueError("bool is not a tile")
    if isinstance(tile, (int, float)):
        return int(tile), 0, 0
    if len(tile) == 3:
        return int(tile[0]), int(tile[1]), int(tile[2])
    if len(tile) == 2:
        # 单层内的 (x, y)，视为 0 级。
        return MIN_ZOOM, int(tile[0]), int(tile[1])
    raise ValueError("bad tile: %r" % (tile,))


def _tile_key(tile: Tuple[int, int, int]) -> str:
    return "%d/%d/%d" % tile


def _coerce_point(point: Any) -> Tuple[float, float]:
    if isinstance(point, dict):
        return float(point.get("x", point.get("lon", 0.0))), float(
            point.get("y", point.get("lat", 0.0))
        )
    if isinstance(point, (int, float)) and not isinstance(point, bool):
        # 标量按一维坐标处理（y 取 0），便于契约层直接传数字。
        return float(point), 0.0
    if len(point) != 2:
        raise ValueError("point must be (x, y)")
    return float(point[0]), float(point[1])


def _as_list(value: Any) -> List[Any]:
    """把可迭代值/标量归一为列表；None 返回空列表。"""
    if value is None:
        return []
    if isinstance(value, (str, bytes, dict)):
        return [value]
    if isinstance(value, Iterable):
        return list(value)
    return [value]


# ---------------------------------------------------------------------------
# 瓦片清单
# ---------------------------------------------------------------------------

def _present_by_level(value: Any) -> Dict[int, set]:
    """把声明/已落盘的瓦片集合归一成 ``{z: {(x, y), ...}}``。

    接受 ``{z: [瓦片...]}``、扁平的瓦片序列；瓦片可写成
    ``"z/x/y"``、``"x/y"``（配合所在层）、``(x, y)``、``(z, x, y)``
    或 ``{"z":.., "x":.., "y":..}``。
    """
    out: Dict[int, set] = {}
    if value is None:
        return out

    def add(z: int, x: int, y: int) -> None:
        size = 1 << z
        if 0 <= x < size and 0 <= y < size:
            out.setdefault(z, set()).add((x, y))

    def add_entry(entry: Any, level: Optional[int]) -> None:
        if isinstance(entry, dict):
            z = int(entry["z"]) if "z" in entry else (level or 0)
            if level is not None and "z" in entry and int(entry["z"]) != level:
                return
            add(z, int(entry["x"]), int(entry["y"]))
        elif isinstance(entry, str):
            parts = entry.split("/")
            if len(parts) == 3:
                add(int(parts[0]), int(parts[1]), int(parts[2]))
            elif len(parts) == 2 and level is not None:
                add(level, int(parts[0]), int(parts[1]))
            else:
                raise ValueError("bad tile entry: %r" % (entry,))
        elif isinstance(entry, (list, tuple)):
            if len(entry) == 3:
                add(int(entry[0]), int(entry[1]), int(entry[2]))
            elif len(entry) == 2:
                # 未带层级的 (x, y) 与 _as_tile 一致，按 0 级解释。
                add(level if level is not None else MIN_ZOOM,
                    int(entry[0]), int(entry[1]))
            else:
                raise ValueError("bad tile entry: %r" % (entry,))
        else:
            raise ValueError("bad tile entry: %r" % (entry,))

    if isinstance(value, dict):
        for z, entries in value.items():
            level = int(z)
            for entry in _as_list(entries):
                add_entry(entry, level)
    else:
        for entry in _as_list(value):
            add_entry(entry, None)
    return out


def mpt_tile_manifest(levels: Any, expected: Optional[Any] = None) -> Dict[str, Any]:
    """按层级清单校验瓦片。

    ``levels`` 是必需的层级（整数表示 0..N）；``expected`` 是实际
    已下载/落盘的瓦片集合，也可把 ``{z: [瓦片...]}`` 直接作为
    ``levels`` 传入。每个必需层级默认要求满覆盖（``4**z`` 张），
    缺图时逐层给出缺失数与缺失清单，调用方据此决定降级还是重下。

    旧实现只按“下载完成”这个整体状态判断，从不逐层核对，所以放大到
    街道级才发现整层缺失。这里把完整性锚定在层级清单上。
    """
    if isinstance(levels, dict):
        declared = levels
        zs = _as_levels(levels.keys())
    else:
        declared = None
        zs = _as_levels(levels)
    if not zs and declared is None:
        return {
            "levels": [], "tiles": {}, "counts": {}, "missing": [],
            "missing_count": 0, "missing_levels": [], "complete": True,
        }

    present = _present_by_level(declared)
    if expected is not None:
        for z, coords in _present_by_level(expected).items():
            present.setdefault(z, set()).update(coords)

    # 扫描上限：整层缺失时不能展开 4^z 条坐标，超出后只报数量。
    scan_budget = 1 << 20
    missing: List[str] = []
    missing_count = 0
    missing_levels: List[int] = []
    counts: Dict[int, Dict[str, int]] = {}
    for z in zs:
        size = 1 << z
        required = size * size
        got = len(present.get(z, ()))
        level_missing = max(0, required - got)
        counts[z] = {
            "expected": required,
            "present": got,
            "missing": level_missing,
            "complete": level_missing == 0,
        }
        missing_count += level_missing
        if level_missing and got == 0:
            missing_levels.append(z)
            # 整层缺失时只记录层级，不展开 4^z 条坐标。
            continue
        if not level_missing:
            continue
        # 部分缺失才逐张枚举，仍受扫描预算约束。
        found = []
        scanned = 0
        have = present.get(z, set())
        for x in range(size):
            for y in range(size):
                if (x, y) not in have:
                    missing.append(_tile_key((z, x, y)))
                    found.append((z, x, y))
                scanned += 1
                if len(found) >= 4096 or scanned >= scan_budget:
                    break
            if len(found) >= 4096 or scanned >= scan_budget:
                break

    return {
        "levels": zs,
        "tiles": {
            _tile_key((z, x, y)): [z, x, y]
            for z in sorted(present)
            for (x, y) in sorted(present[z])
        },
        "counts": counts,
        "missing": missing,
        # missing 受扫描预算截断，missing_count 始终是准确的缺口总数。
        "missing_count": missing_count,
        "missing_truncated": len(missing) < missing_count,
        "missing_levels": missing_levels,
        "complete": missing_count == 0,
    }


# ---------------------------------------------------------------------------
# 下载计数
# ---------------------------------------------------------------------------

def _write_ok(record: Any) -> bool:
    """判断一条下载分片记录是否真正落盘成功。

    只有显式成功标记且字节数 > 0 才算；排队/发起/失败/校验失败都不算。
    ``started`` 之类的字段一律忽略，这正是旧进度条虚高的原因。
    """
    if isinstance(record, bool):
        return record
    if isinstance(record, dict):
        status = str(record.get("status", "")).lower()
        if status in {"queued", "started", "pending", "requested", "failed",
                      "error", "corrupt", "rejected"}:
            return False
        ok = record.get("ok", record.get("success", record.get("written")))
        if ok is False:
            return False
        if ok is None and status not in {"", "done", "success", "written",
                                        "committed", "persisted"}:
            return False
        if "bytes" in record and record["bytes"] is not None:
            return int(record["bytes"]) > 0
        return True
    if isinstance(record, (tuple, list)):
        if len(record) >= 2 and isinstance(record[1], (int, float)):
            # 旧接口的 (started, bytes) 形态：bytes 为 0 视为未落盘。
            return record[0] is not False and record[1] > 0
        return bool(record)
    return bool(record)


def mpt_download_count(records: Any) -> Dict[str, Any]:
    """按落盘结果统计下载进度。

    传入分片记录序列（dict 或旧式元组），返回总数、成功数、失败/未完成数
    与进度。失败分片不会被计入 ``done``，``percent`` 因此不会提前到 100。
    """
    if records is None:
        records = []
    if isinstance(records, dict):
        records = records.get("chunks", records.get("shards", records.get("items", [])))
    items = _as_list(records)

    done = sum(1 for r in items if _write_ok(r))
    total = len(items)
    failed = 0
    for r in items:
        if _write_ok(r):
            continue
        status = str(r.get("status", "")).lower() if isinstance(r, dict) else ""
        if status in {"failed", "error", "corrupt", "rejected"} or (
            isinstance(r, dict) and r.get("ok") is False
        ):
            failed += 1

    return {
        "total": total,
        "done": done,
        "failed": failed,
        "pending": total - done,
        "complete": total > 0 and done == total,
        "percent": (100.0 * done / total) if total else 0.0,
    }


# ---------------------------------------------------------------------------
# 定位淡入与轨迹恢复
# ---------------------------------------------------------------------------

def mpt_locate_fade(samples: Any, min_confidence: float = LOCATE_MIN_CONFIDENCE) -> Dict[str, Any]:
    """按置信度生成淡入的定位点，并切断低置信度区间。

    每个输入点变成 ``{"x", "y", "confidence", "alpha", "segment"}``。
    ``alpha`` 在最低置信度处为 0、达到 1 后保持 1。低于阈值的点不参与
    位置更新；恢复定位后开启新的 ``segment``，调用方据此断开轨迹，
    不能从隧道前最后一个点直接连到出口点。
    ``accepted`` 仅保留可用于绘制轨迹的点。
    """
    if samples is None:
        samples = []
    if min_confidence <= 0:
        raise ValueError("min_confidence must be > 0")

    out: List[Dict[str, Any]] = []
    accepted: List[Dict[str, Any]] = []
    segment = 0
    in_gap = False
    last: Optional[Dict[str, Any]] = None

    for raw in _as_list(samples):
        if isinstance(raw, dict):
            x, y = _coerce_point(raw)
            conf = float(raw.get("confidence", raw.get("acc", raw.get("accuracy", 1.0))))
        else:
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                x, y, conf = float(raw), 0.0, 1.0
            else:
                if len(raw) < 2:
                    raise ValueError("sample must have at least (x, y)")
                x, y = float(raw[0]), float(raw[1])
                conf = float(raw[2]) if len(raw) > 2 else 1.0

        if not math.isfinite(conf):
            conf = 0.0
        conf = min(1.0, max(0.0, conf))
        usable = conf >= min_confidence

        if usable:
            if in_gap:
                segment += 1
                in_gap = False
            alpha = 0.0 if conf <= min_confidence else (conf - min_confidence) / (1.0 - min_confidence)
            alpha = min(1.0, max(0.0, alpha))
            point = {
                "x": x,
                "y": y,
                "confidence": conf,
                "alpha": alpha,
                "segment": segment,
                "accepted": True,
            }
            accepted.append(point)
            last = point
        else:
            # 低置信点只作为淡出占位，不更新最后有效位置。
            in_gap = True
            point = {
                "x": x,
                "y": y,
                "confidence": conf,
                "alpha": 0.0,
                "segment": segment,
                "accepted": False,
            }
        out.append(point)

    segments: List[List[Dict[str, Any]]] = []
    for p in accepted:
        if not segments or segments[-1][0]["segment"] != p["segment"]:
            segments.append([p])
        else:
            segments[-1].append(p)

    return {
        "points": out,
        "accepted": accepted,
        "segments": segments,
        "last": last,
        "jumped": len(segments) > 1,
    }


# ---------------------------------------------------------------------------
# 离线包区域隔离
# ---------------------------------------------------------------------------

def mpt_region_scope(packages: Any) -> Dict[str, Any]:
    """按区域编码隔离离线包，地名只作为展示字段。

    同名区县（如两个“朝阳区”）的边界不同，以城市名做缓存键会互相覆盖。
    这里以 ``region_code`` / ``adcode`` 为主键；缺少编码时拒绝该包而不是
    退化成按名称合并，并把冲突记录到 ``rejected``。
    """
    if packages is None:
        packages = []
    if isinstance(packages, dict):
        packages = list(packages.values())
    else:
        packages = _as_list(packages)

    scopes: Dict[str, Dict[str, Any]] = {}
    rejected: List[Dict[str, Any]] = []
    for pkg in packages:
        if not isinstance(pkg, dict):
            rejected.append({"package": pkg, "reason": "not a mapping"})
            continue
        code = pkg.get("region_code", pkg.get("adcode", pkg.get("code")))
        if code is None or str(code).strip() == "":
            rejected.append({"package": pkg, "reason": "missing region code"})
            continue
        key = str(code).strip()
        if key in scopes:
            rejected.append({"package": pkg, "reason": "duplicate region code"})
            continue
        scopes[key] = {
            "region_code": key,
            "name": pkg.get("name", pkg.get("city", "")),
            "bounds": pkg.get("bounds"),
            "levels": _as_levels(pkg.get("levels", pkg.get("zooms", []))),
            "tiles": pkg.get("tiles", []),
        }

    name_index: Dict[str, List[str]] = {}
    for key, scope in scopes.items():
        name_index.setdefault(scope["name"], []).append(key)

    return {
        "scopes": scopes,
        "by_name": name_index,
        # 同名但编码不同：合法，但提示调用方不要按名称合并。
        "ambiguous_names": {n: keys for n, keys in name_index.items() if len(keys) > 1},
        "rejected": rejected,
    }


# ---------------------------------------------------------------------------
# 标注投影
# ---------------------------------------------------------------------------

def mpt_label_project(point: Any, view: Optional[Any] = None, *,
                      rotation: float = 0.0, scale: float = 1.0,
                      offset: Any = (0.0, 0.0)) -> Dict[str, float]:
    """把标注的地理/地图坐标投影到屏幕，含旋转与缩放。

    旧实现直接把经纬度当屏幕坐标，地图旋转后气泡留在原地、飘出路网。
    这里按 ``p' = R(-rotation) * (p - center) * scale + screen_center + offset``
    做变换；旋转单位为度，正值为地图顺时针旋转，气泡随之反向旋转以保持
    钉在锚点上。
    """
    x, y = _coerce_point(point)

    center = (0.0, 0.0)
    screen_center = (0.0, 0.0)
    if view is not None:
        if isinstance(view, dict):
            rotation = float(view.get("rotation", view.get("bearing", rotation)))
            scale = float(view.get("scale", view.get("zoomScale", scale)))
            if "center" in view:
                center = _coerce_point(view["center"])
            if "screen" in view:
                screen_center = _coerce_point(view["screen"])
            elif "width" in view and "height" in view:
                screen_center = (float(view["width"]) / 2.0, float(view["height"]) / 2.0)
            offset = view.get("offset", offset)
        else:
            center = _coerce_point(view)
    ox, oy = _coerce_point(offset)

    dx = (x - center[0]) * scale
    dy = (y - center[1]) * scale
    theta = math.radians(rotation)
    cos_t, sin_t = math.cos(theta), math.sin(theta)
    # 逆旋转地图内容，使标注跟随底图旋转。
    rx = dx * cos_t + dy * sin_t
    ry = -dx * sin_t + dy * cos_t

    return {
        "screen_x": rx + screen_center[0] + ox,
        "screen_y": ry + screen_center[1] + oy,
        "rotation": rotation,
        "scale": scale,
    }


# ---------------------------------------------------------------------------
# 缺瓦片降级
# ---------------------------------------------------------------------------

def mpt_placeholder(tile: Any, reason: str = "missing",
                    manifest: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """为缺失瓦片生成确定性的降级占位。

    优先使用清单中同位置、更低层级且存在的父瓦片；没有父瓦片时返回
    纯色占位。占位是确定性的：同一 tile 每次得到同一描述，便于缓存和回放。
    """
    tile = _as_tile(tile)
    z, x, y = tile
    tile = _tile_at(z, x, y)

    fallback: Optional[Tuple[int, int, int]] = None
    if manifest:
        present = manifest.get("tiles", {})
        cand = _parent(tile)
        while cand is not None:
            key = _tile_key(cand)
            entry = present.get(key)
            if entry is not None:
                fallback = tuple(int(v) for v in entry)
                break
            cand = _parent(cand)

    # 固定调色板，按 tile 坐标散列，保证同一瓦片颜色稳定。
    palette = ("#d9d9d9", "#cfd8dc", "#e0e0e0", "#d6d2c4", "#c8d6e5")
    color = palette[(x * 73856093 ^ y * 19349663 ^ z * 83492791) % len(palette)]

    return {
        "tile": [z, x, y],
        "reason": reason,
        "fallback": list(fallback) if fallback else None,
        "stretch": fallback is not None,
        "color": color,
        "degraded": True,
    }


# ---------------------------------------------------------------------------
# 流水线辅助函数（保持纯函数、可回放）
# ---------------------------------------------------------------------------

def load_maptile(packages: Any, levels: Any = None) -> Dict[str, Any]:
    """加载离线包描述并建立按区域编码索引的清单。

    ``tiles`` 可以是 ``{z: [瓦片...]}`` 的分层形式，也可以是扁平的
    ``z/x/y`` 序列；两者都交给清单校验，不会按名称合并。
    """
    scope = mpt_region_scope(packages)
    manifests = {}
    for code, pkg in scope["scopes"].items():
        required = levels if levels is not None else pkg.get("levels", [])
        manifests[code] = mpt_tile_manifest(required, expected=pkg.get("tiles"))
    return {"region_scope": scope, "manifests": manifests}


def build_maptile(manifest: Any, levels: Any = None) -> Dict[str, Any]:
    """依据清单补齐占位瓦片，生成可渲染的瓦片集合。

    清单里列出的缺失瓦片逐张生成占位（优先用父级拉伸）；若整层缺失
    导致缺失清单被截断，额外用该层根瓦片生成一个整层占位，避免界面
    留白。``complete`` 以准确的缺口数为准，而不是被截断的列表长度。
    """
    manifest = _as_manifest(manifest)
    out = []
    seen = set()
    for key in manifest.get("missing", []):
        ph = mpt_placeholder(key, manifest=manifest)
        out.append({"key": key, "source": ph["fallback"] and "/".join(map(str, ph["fallback"])) or key,
                    "placeholder": ph})
        seen.add(tuple(ph["tile"]))
    # 整层缺失时只插入一个整层占位（父级拉伸或纯色），不逐张展开。
    for z in manifest.get("missing_levels", []):
        root = _tile_key((z, 0, 0))
        if (z, 0, 0) in seen:
            continue
        ph = mpt_placeholder(root, reason="missing_level", manifest=manifest)
        ph["span"] = len(manifest.get("tiles", {})) or 0
        out.append({"key": root, "source": root, "layer": z, "placeholder": ph})
    total_missing = manifest.get("missing_count", len(manifest.get("missing", [])))
    partial = total_missing - sum(
        max(0, manifest.get("counts", {}).get(z, {}).get("expected", 0)
            - manifest.get("counts", {}).get(z, {}).get("present", 0))
        for z in manifest.get("missing_levels", [])
    )
    return {
        "tiles": manifest.get("tiles", {}),
        "placeholders": out,
        "missing": total_missing,
        "missing_partial": max(0, partial),
        "complete": total_missing == 0,
        "count": len(manifest.get("tiles", {})) + total_missing,
    }


def render_maptile(built: Any, view: Any = None) -> Dict[str, Any]:
    """计算一帧应绘制的瓦片顺序（占位优先用父瓦片拉伸）。"""
    built = _as_manifest(built)
    layers = []
    for key, tile in sorted(built.get("tiles", {}).items()):
        layers.append({"key": key, "kind": "tile"})
    for ph in built.get("placeholders", []):
        layers.append({
            "key": ph["key"],
            "kind": "placeholder",
            "source": ph["placeholder"].get("fallback"),
            "color": ph["placeholder"].get("color"),
        })
    if view is not None:
        projected = mpt_label_project(view.get("anchor", (0.0, 0.0)), view)
    else:
        projected = None
    return {
        "layers": layers,
        "count": len(layers),
        "anchor": projected,
        # 一帧无任何瓦片又无占位才可能留白；有占位即已降级。
        "blank": built.get("count", 0) == 0 and not built.get("tiles")
        and not built.get("placeholders"),
    }


def validate_maptile(manifest: Any, *, max_missing: int = 0) -> Dict[str, Any]:
    """校验清单是否满足完整度要求。"""
    manifest = _as_manifest(manifest)
    missing = manifest.get("missing_count", len(manifest.get("missing", [])))
    errors = []
    if missing > max_missing:
        errors.append("%d missing tiles" % missing)
    if not manifest.get("levels") and not manifest.get("tiles"):
        errors.append("empty manifest")
    for z in manifest.get("missing_levels", []):
        errors.append("level %d entirely missing" % z)
    return {"ok": not errors, "errors": errors, "missing": missing}


def metrics_maptile(manifest: Any) -> Dict[str, Any]:
    """汇总清单覆盖率、缺失数与占位需求。"""
    manifest = _as_manifest(manifest)
    counts = manifest.get("counts", {})
    expected = sum(c.get("expected", 0) for c in counts.values())
    present = len(manifest.get("tiles", {}))
    missing = manifest.get("missing_count", len(manifest.get("missing", [])))
    return {
        "levels": len(counts),
        "expected": expected,
        "present": present,
        "missing": missing,
        "coverage": (present / expected) if expected else 1.0,
        "needs_placeholder": missing > 0,
        "missing_levels": list(manifest.get("missing_levels", [])),
    }


def audit_maptile(manifest: Any, region_scope: Any = None) -> Dict[str, Any]:
    """审计清单与区域隔离结果，输出可读问题列表。"""
    problems: List[str] = []
    m = metrics_maptile(manifest)
    if m["missing"]:
        problems.append("missing_tiles:%d" % m["missing"])
    if region_scope:
        for name, codes in region_scope.get("ambiguous_names", {}).items():
            problems.append("ambiguous_region_name:%s:%s" % (name, ",".join(codes)))
        for rej in region_scope.get("rejected", []):
            problems.append("rejected_region:%s" % rej.get("reason"))
    return {"ok": not problems, "problems": problems, "metrics": m}


def fallback_maptile(tile: Any, manifest: Any = None,
                     reason: str = "missing") -> Dict[str, Any]:
    """对单个缺失瓦片给出降级方案。"""
    return mpt_placeholder(tile, reason=reason, manifest=_as_manifest(manifest))


def determinism_maptile(fn: Any = None, *args: Any, **kwargs: Any) -> Dict[str, Any]:
    """检查某一步是否确定：连续两次调用结果一致。

    ``fn`` 可省略；省略或传入非可调用值时，默认检查占位降级本身。
    """
    def _run():
        if not callable(fn):
            tile = fn if fn is not None else (args[0] if args else (0, 0, 0))
            return mpt_placeholder(tile)
        return fn(*args, **kwargs)

    first = _run()
    second = _run()
    return {"stable": first == second, "result": first}


def replay_maptile(events: Any) -> Dict[str, Any]:
    """按事件顺序回放下载/定位状态，确认进度与轨迹可复现。"""
    if events is None:
        events = []
    chunks: List[Any] = []
    samples: List[Any] = []
    tiles: List[str] = []
    missing: List[str] = []
    for ev in _as_list(events):
        if not isinstance(ev, dict):
            chunks.append(ev)
            continue
        kind = ev.get("type", ev.get("kind", ""))
        if kind in {"chunk", "download", "shard"}:
            chunks.append(ev)
        elif kind in {"locate", "location", "gps"}:
            samples.append(ev)
        elif kind in {"missing", "missing_tile"}:
            missing.append(ev.get("tile"))
        elif kind == "tile":
            tiles.append(ev.get("tile"))
        else:
            chunks.append(ev)
    download = mpt_download_count(chunks)
    locate = mpt_locate_fade(samples)
    # 整包可用 = 分片全部落盘且没有缺失瓦片；隧道造成的分段是正常现象，
    # 只作为 "gaps" 上报，不判为失败。
    return {
        "download": download,
        "locate": locate,
        "tiles": tiles,
        "missing_tiles": missing,
        "gaps": max(0, len(locate["segments"]) - 1),
        "complete": download["complete"] and not missing,
    }
