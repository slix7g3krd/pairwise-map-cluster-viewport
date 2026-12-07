import pytest
import web.mapcluster as mod

CASES = [
    ("mpc_zoom_cluster", (1,)),
    ("mpc_expand_screen", (1,)),
    ("mpc_viewport_recalc", (1,)),
    ("mpc_first_focus", (1,)),
    ("mpc_permission_cache", (1,)),
    ("mpc_visible_render", (1,)),
    ("load_mapcluster", (1,)),
    ("build_mapcluster", (1,)),
    ("render_mapcluster", (1,)),
    ("validate_mapcluster", (1,)),
    ("metrics_mapcluster", (1,)),
    ("audit_mapcluster", (1,)),
    ("fallback_mapcluster", (1,)),
    ("determinism_mapcluster", (1,)),
    ("replay_mapcluster", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
