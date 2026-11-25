import pytest
import gameplay.platformer_jump as mod

CASES = [
    ("contact_persist_check", (1,)),
    ("physics_step_buffer", (1,)),
    ("oneway_phase", (1,)),
    ("carry_transform_snapshot", (1,)),
    ("subframe_sample", (1,)),
    ("deterministic_replay", (1,)),
    ("load_level_pf", (1,)),
    ("step_player", (1,)),
    ("resolve_jump", (1,)),
    ("present_player", (1,)),
    ("validate_player", (1,)),
    ("metrics_player", (1,)),
    ("audit_player", (1,)),
    ("fallback_player", (1,)),
    ("determinism_player", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
