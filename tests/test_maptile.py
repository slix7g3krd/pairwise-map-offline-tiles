import pytest
import mobile.maptile as mod

CASES = [
    ("mpt_tile_manifest", (1,)),
    ("mpt_download_count", (1,)),
    ("mpt_locate_fade", (1,)),
    ("mpt_region_scope", (1,)),
    ("mpt_label_project", (1,)),
    ("mpt_placeholder", (1,)),
    ("load_maptile", (1,)),
    ("build_maptile", (1,)),
    ("render_maptile", (1,)),
    ("validate_maptile", (1,)),
    ("metrics_maptile", (1,)),
    ("audit_maptile", (1,)),
    ("fallback_maptile", (1,)),
    ("determinism_maptile", (1,)),
    ("replay_maptile", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
