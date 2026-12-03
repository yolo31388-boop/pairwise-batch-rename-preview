import pytest
import desktop.batchrename as mod

CASES = [
    ("brp_dry_run", (1,)),
    ("brp_case_conflict", (1,)),
    ("brp_ext_keep", (1,)),
    ("brp_undo_log", (1,)),
    ("brp_atomic_batch", (1,)),
    ("brp_collision_prompt", (1,)),
    ("load_batchrename", (1,)),
    ("build_batchrename", (1,)),
    ("render_batchrename", (1,)),
    ("validate_batchrename", (1,)),
    ("metrics_batchrename", (1,)),
    ("audit_batchrename", (1,)),
    ("fallback_batchrename", (1,)),
    ("determinism_batchrename", (1,)),
    ("replay_batchrename", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
