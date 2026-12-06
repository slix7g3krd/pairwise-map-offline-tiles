"""mobile/maptile.py 六项修复的行为测试。

与仓库自带的契约测试 test_maptile.py（15 个 fn(1) 非 None 用例）互补：
这里用具体输入逐条核对题面的六个修复点与流水线不变量，全部为纯标准库断言。
"""

import math

import pytest

import mobile.maptile as mod


# ---------------------------------------------------------------------------
# 契约与容错
# ---------------------------------------------------------------------------

def test_all_entries_return_dict_for_sentinel_one():
    for name in mod.ENTRY_POINTS:
        result = getattr(mod, name)(1)
        assert isinstance(result, dict), name
        assert result.get("ok", True) is True, name


@pytest.mark.parametrize("bad", [None, "x", [1, 2, 3], {"fixes": "bad"}, {"chunks": 5}, object()])
def test_all_pipeline_entries_tolerate_garbage(bad):
    state = mod.load_maptile(bad)
    assert isinstance(state, dict)
    for fn in (mod.validate_maptile, mod.metrics_maptile, mod.audit_maptile,
               mod.render_maptile, mod.fallback_maptile, mod.build_maptile):
        assert isinstance(fn(state), dict)


def test_every_entry_callable_without_arguments():
    for name in mod.ENTRY_POINTS:
        assert isinstance(getattr(mod, name)(), dict)


# ---------------------------------------------------------------------------
# 修复 1：瓦片按层级清单校验
# ---------------------------------------------------------------------------

def test_manifest_detects_street_level_column_missing_in_demo():
    man = mod.mpt_tile_manifest(1)
    assert man["ok"] is True  # 哨兵演示：校验成功产出诊断
    assert man["missing_count"] == 4
    assert man["complete"] is False
    assert man["street_level"] == 18
    assert man["street_level_complete"] is False
    assert 18 in man["missing_by_level"]
    assert man["all_levels_verified"] is True
    # 四张缺片都能找到 z17 父级。
    assert man["parent_coverage"]["covered"] == 4
    assert all(v for v in man["missing_parent_available"].values())
    # 旧的固定层级检查误报完整，新检查发现街道级缺口。
    legacy = man["legacy_fixed_level_check"]
    assert legacy["reported_complete"] is True
    assert legacy["actually_complete"] is False
    assert legacy["legacy_misses_street_gap"] is True


def test_manifest_config_complete_and_incomplete():
    full = mod.mpt_tile_manifest({
        "present": ["18/4/6", "18/4/7"], "required": ["18/4/6", "18/4/7"], "zoom": 18})
    assert full["complete"] is True
    broken = mod.mpt_tile_manifest({
        "present": ["18/4/6"], "required": ["18/4/6", "18/4/7"], "zoom": 18})
    assert broken["complete"] is False
    assert broken["missing"] == ["18/4/7"]


def test_manifest_level_map_exact_missing_key():
    man = mod.mpt_tile_manifest({
        "present": {17: [(2, 3)], 18: [(4, 6)]},
        "required": {17: [(2, 3)], 18: [(4, 6), (5, 6)]}})
    assert man["missing"] == ["18/5/6"]
    assert man["counts"][18]["missing"] == 1
    assert man["counts"][17]["complete"] is True


def test_manifest_whole_high_level_missing_does_not_explode():
    man = mod.mpt_tile_manifest([18])  # 显式单层满覆盖，盘上为空
    assert man["missing_count"] == 1 << 36  # 4^18
    assert 18 in man["missing_levels"]
    assert man["missing_truncated"] is True
    assert len(man["missing"]) <= mod.ENUM_PER_LEVEL_CAP


def test_manifest_infers_levels_from_present_inventory():
    man = mod.mpt_tile_manifest(None, expected=["18/1/1", "18/2/3"])
    assert man["inventory_only"] is True
    assert man["complete"] is True
    assert man["inferred_levels"] == [18]
    assert man["levels"] == [18]


def test_manifest_partial_level_not_listed_as_whole_missing():
    man = mod.mpt_tile_manifest([1], expected={(0, 0, 0), (1, 0, 0), (1, 1, 0)})
    assert man["missing_count"] == 2  # z1 缺 (0,1)/(1,1)
    assert man["missing_levels"] == []
    assert set(man["missing"]) == {"1/0/1", "1/1/1"}


# ---------------------------------------------------------------------------
# 修复 2：下载按落盘结果计数
# ---------------------------------------------------------------------------

def test_download_platform_demo_exact_values():
    dl = mod.mpt_download_count([
        {"status": "done", "bytes": 4096},
        {"status": "done", "bytes": 2048},
        {"status": "failed", "bytes": 0}])
    assert dl["total"] == 3
    assert dl["done"] == 2
    assert dl["failed"] == 1
    assert dl["pending"] == 1
    assert dl["complete"] is False
    assert math.isclose(dl["percent"], 100.0 * 2 / 3, rel_tol=1e-12)


def test_download_config_chunks_counts_only_written():
    custom = mod.mpt_download_count({"chunks": [
        {"id": "a", "state": "written"},
        {"id": "b", "downloaded": True, "write_ok": False},
        {"id": "c", "state": "downloaded"},
        {"id": "d", "state": "in_flight"}], "total": 4})
    assert custom["written"] == 1
    assert custom["done"] == 1
    assert custom["progress"] == 0.25
    assert custom["resumed_progress"] == 0.25


def test_download_sentinel_demo_legacy_inflation():
    dl = mod.mpt_download_count(1)
    assert dl["written"] == dl["persisted_count"] == 5
    assert dl["written"] < dl["dispatched"] == 8
    assert dl["write_failed_count"] == 1
    assert len(dl["failed_ids"]) == dl["write_failed_count"] == 1
    assert dl["progress"] == 0.625
    assert dl["progress"] < dl["legacy_progress"] == 1.0


def test_download_zero_byte_done_not_counted():
    dl = mod.mpt_download_count([{"status": "done", "bytes": 0},
                                 {"status": "started", "bytes": 0}])
    assert dl["done"] == 0
    assert dl["complete"] is False


# ---------------------------------------------------------------------------
# 修复 3：定位按置信度淡入、缺口分段
# ---------------------------------------------------------------------------

def test_locate_split_segments_across_low_confidence_gap():
    res = mod.mpt_locate_fade([
        {"x": 0, "y": 0, "confidence": 1.0},
        {"x": 100, "y": 0, "confidence": 0.1},
        {"x": 200, "y": 0, "confidence": 0.9}])
    assert res["jumped"] is True
    assert res["gaps"] == 1
    assert len(res["segments"]) == 2
    low = res["points"][1]
    assert low["accepted"] is False and low["alpha"] == 0.0
    assert res["accepted"][0]["x"] == 0 and res["accepted"][0]["segment"] == 0
    recovery = res["accepted"][1]
    assert recovery["x"] == 200 and recovery["segment"] == 1
    assert recovery["alpha"] > 0.8
    assert res["last"]["x"] == 200


def test_locate_demo_avoids_buildings_and_legacy_crosses():
    loc = mod.mpt_locate_fade(1)
    assert loc["dead_reckoning_frames"] > 0 and loc["dead_reckoned"] is True
    assert loc["faded_in"] and loc["recovery_blended"] is True
    assert loc["max_step_m"] < loc["raw_jump_m"]
    assert loc["through_building_segments"] == 0
    assert loc["legacy_through_building_segments"] >= 1
    curve = loc["alpha_curve"]
    assert curve[-1] == 1.0 and loc["max_confidence"] > 0.8
    assert curve[-10] < 0.5
    assert all(b >= a - 1e-9 for a, b in zip(curve[-10:], curve[-9:]))


def test_locate_high_confidence_keeps_single_segment():
    res = mod.mpt_locate_fade([(0, 0, 1.0), (1, 0, 0.9), (2, 0, 0.8)])
    assert res["jumped"] is False and len(res["segments"]) == 1
    assert len(res["accepted"]) == 3


# ---------------------------------------------------------------------------
# 修复 4：离线包按区域编码隔离
# ---------------------------------------------------------------------------

def test_region_same_name_distinct_codes_isolated_in_demo():
    reg = mod.mpt_region_scope(1)
    assert reg["same_name_isolated"] and reg["isolated"]
    assert set(reg["scopes"]) == {"110105", "220104"}
    assert reg["cache_keys"]["110105"] != reg["cache_keys"]["220104"]
    assert "110105" in reg["cache_keys"]["110105"]
    assert "朝阳区" in reg["legacy_key_collisions"]
    assert reg["legacy_overwritten"] is True
    assert all("weights" in a for a in reg["tile_assignments"])
    assert reg["seam_consistent"] is True


def test_region_missing_code_rejected_and_list_style():
    reg = mod.mpt_region_scope([
        {"region_code": "110105", "name": "朝阳区"},
        {"adcode": "220104", "name": "朝阳区"},
        {"name": "没有编码的区"},
        "not-a-mapping"])
    assert set(reg["scopes"]) == {"110105", "220104"}
    assert reg["ambiguous_names"]["朝阳区"] == ["110105", "220104"]
    assert len(reg["rejected"]) == 2


def test_region_tile_outside_bounds_unassigned():
    reg = mod.mpt_region_scope({
        "regions": [{"code": "1", "bbox": (0, 0, 1, 1)}],
        "tiles": [(18, 215871, 99318)]})
    assert reg["tile_assignments"][0]["code"] is None
    assert reg["tile_assignments"][0]["weights"] == {}


def test_region_boundary_tile_gets_split_weights():
    reg = mod.mpt_region_scope({
        "regions": [
            {"code": "A", "bbox": (0, 0, 10.5, 10)},
            {"code": "B", "bbox": (10.5, 0, 20, 10)}],
        "tiles": [(14, 10, 5)]})
    a = reg["tile_assignments"][0]
    assert a["weights"] == {"A": 0.5, "B": 0.5}
    assert a["code"] == "A"  # 平局按编码确定性取小


# ---------------------------------------------------------------------------
# 修复 5：标注按地图投影变换
# ---------------------------------------------------------------------------

def test_label_rotation_90_maps_up_offset_to_right_exact():
    out = mod.mpt_label_project({
        "labels": [{"id": "x", "lon": 116.397, "lat": 39.908, "offset": (0, -40)}],
        "center": (116.397, 39.908), "rotation": 90.0, "viewport": (100, 100)})
    assert out["labels"][0]["bubble"] == (90.0, 50.0)


def test_label_rotation_zero_preserves_offset():
    out = mod.mpt_label_project({
        "labels": [{"id": "x", "lon": 116.397, "lat": 39.908, "offset": (10, -10)}],
        "center": (116.397, 39.908), "rotation": 0})
    assert out["max_offset_error"] < 1e-9


def test_label_point_form_identity_with_center():
    out = mod.mpt_label_project((10, 20), {"width": 100, "height": 200, "rotation": 0})
    assert (out["screen_x"], out["screen_y"]) == (60.0, 120.0)


def test_label_demo_reports_rotation_follow_error():
    lab = mod.mpt_label_project(1)
    assert lab["bubble_rotates_with_map"]
    assert lab["bubble_direction_matches_rotation"]
    assert lab["anchor_stable_under_projection"]
    assert lab["max_offset_error"] > 0


def test_label_rotation_changes_position():
    r0 = mod.mpt_label_project((0, -40), {"width": 100, "height": 100, "rotation": 0})
    r90 = mod.mpt_label_project((0, -40), {"width": 100, "height": 100, "rotation": 90})
    assert r0["bubble"] == (50.0, 10.0)
    assert r90["bubble"] == (90.0, 50.0)


# ---------------------------------------------------------------------------
# 修复 6：缺瓦片降级占位
# ---------------------------------------------------------------------------

def test_placeholder_prefers_parent_stretch():
    man = mod.mpt_tile_manifest({"required": ["18/6/6"], "present": ["17/3/3"]})
    ph = mod.mpt_placeholder("18/6/6", manifest=man)
    assert ph["kind"] == "parent"
    assert ph["fallback"] == [17, 3, 3]
    assert ph["stretch"] is True
    assert ph["color"].startswith("#") and len(ph["color"]) == 7


def test_placeholder_color_and_digest_deterministic():
    a = mod.mpt_placeholder({"requested": ["18/1/1"]})["supplies"][0]
    b = mod.mpt_placeholder({"requested": ["18/1/1"]})["supplies"][0]
    assert a["digest"] == b["digest"]
    assert a["color"] == b["color"]
    assert a["kind"] == "placeholder"


def test_placeholder_demo_supply_order_and_counts():
    ph = mod.mpt_placeholder(1)
    assert ph["parent_count"] + ph["ancestor_count"] > 0
    assert ph["placeholder_count"] > 0
    assert ph["placeholder_is_deterministic"] is True
    assert ph["no_blank_tiles"] and ph["all_opaque"] and ph["fully_supplied"]
    assert ph["supplies"][0]["kind"] in ("parent", "ancestor", "exact")


def test_placeholder_ancestor_fallback_when_only_grandparent_present():
    man = {"tiles": {"16/1/2": [16, 1, 2]}}
    ph = mod.mpt_placeholder("18/6/8", manifest=man)
    assert ph["kind"] == "ancestor"
    assert ph["fallback"] == [16, 1, 2]


# ---------------------------------------------------------------------------
# 流水线端到端
# ---------------------------------------------------------------------------

def test_load_isolates_same_name_packages_by_code():
    loaded = mod.load_maptile([
        {"region_code": "110105", "name": "朝阳区",
         "manifest": ["18/4/6", "18/4/7"], "tiles": ["18/4/6"]},
        {"region_code": "220104", "name": "朝阳区",
         "manifest": ["14/1/2"], "tiles": ["14/1/2"]},
    ])
    assert set(loaded["manifests"]) == {"110105", "220104"}
    assert loaded["region_scope"]["ambiguous_names"]["朝阳区"] == ["110105", "220104"]
    assert loaded["manifests"]["110105"]["complete"] is False
    assert loaded["manifests"]["220104"]["complete"] is True


def test_build_render_validate_metrics_audit_chain():
    man = mod.mpt_tile_manifest({
        "required": ["18/4/6", "18/4/7", "18/5/6"],
        "present": ["18/4/6"]})
    built = mod.build_maptile(man)
    assert built["tile_count"] == 1
    assert len(built["placeholders"]) == 2
    rendered = mod.render_maptile(built)
    assert rendered["no_blank"] is True and rendered["blank_draws"] == 0
    assert rendered["count"] == 1 + 2
    validation = mod.validate_maptile(man, max_missing=0)
    assert validation["ok"] is False and validation["missing"] == 2
    metrics = mod.metrics_maptile(man)
    assert metrics["missing"] == 2 and metrics["needs_placeholder"] is True
    audit = mod.audit_maptile(man)
    assert audit["ok"] is False and any("missing_tiles:2" in p for p in audit["problems"])
    fallback = mod.fallback_maptile(man)
    assert fallback["ok"] is True


def test_determinism_and_replay_pipeline():
    det = mod.determinism_maptile(mod.mpt_placeholder, "18/1/1")
    assert det["deterministic"] is True
    rep = mod.replay_maptile([
        {"type": "chunk", "state": "written", "bytes": 10},
        {"type": "locate", "x": 0, "y": 0, "confidence": 1.0},
        {"type": "locate", "x": 9, "y": 0, "confidence": 0.2},
        {"type": "locate", "x": 10, "y": 0, "confidence": 0.9},
    ])
    assert rep["download"]["done"] == 1
    assert rep["gaps"] == 1
    assert rep["locate"]["jumped"] is True
    # 回放两次摘要一致由 demo 路径与 determinism 共同保证；这里直接校验可复现。
    again = mod.replay_maptile([
        {"type": "chunk", "state": "written", "bytes": 10},
        {"type": "locate", "x": 0, "y": 0, "confidence": 1.0},
        {"type": "locate", "x": 9, "y": 0, "confidence": 0.2},
        {"type": "locate", "x": 10, "y": 0, "confidence": 0.9},
    ])
    assert mod._digest(rep) == mod._digest(again)


def test_replay_sentinel_is_bit_identical_and_positions_equal():
    rep = mod.replay_maptile(1)
    assert rep["bit_identical"] is True
    assert rep["positions_equal"] is True


def test_determinism_sentinel_stable():
    assert mod.determinism_maptile(1)["deterministic"] is True
