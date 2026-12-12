import pytest

from groundseg import actions as A
from groundseg.fsw import registry
from groundseg.twin.vm import VmCompileError, VmProgram, VmRuntimeError, lint


def test_all_48_actions_known():
    assert len(A.action_specs()) == 48


def test_unknown_field_rejected():
    errs = A.validate_action({"kind": "spot_trade", "node_id": "earth", "commodity": "lox", "delta_tonnes": 5,
                              "price": 1})
    assert any("unknown field 'price'" in e for e in errs)


def test_missing_required_and_ranges():
    assert any("missing required" in e for e in A.validate_action({"kind": "refuel_assembly"}))
    assert A.validate_action(A.spot_trade("earth", "lox", 600)) != []
    assert A.validate_action(A.spot_trade("earth", "unobtanium", 5)) != []
    bad_launch = {"kind": "launch_transit", "assembly_id": "a", "destination_node": "mars", "tof_hours": 0.5}
    assert any("tof_hours" in e for e in A.validate_action(bad_launch))
    assert A.validate_action({"kind": "launch_transit", "assembly_id": "a"}) != []


def test_spot_buy_split_caps_at_500():
    parts = A.spot_buy_split("earth", "lox", 1234.5)
    assert [p["delta_tonnes"] for p in parts] == [500.0, 500.0, 234.5]
    assert all(A.validate_action(p) == [] for p in parts)


def test_idempotency_key_deterministic():
    b = [A.spot_trade("earth", "lox", 10)]
    assert A.idempotency_key("s", b) == A.idempotency_key("s", [dict(b[0])])
    assert A.idempotency_key("s", b, "attempt0") != A.idempotency_key("s", b, "attempt1")
    assert len(A.idempotency_key("s" * 300, b)) <= 128


@pytest.mark.parametrize("src,needle", [
    ("def step(telem, mem):\n    if telem is None:\n        return {}\n    return {}\n", "is"),
    ("def step(telem, mem):\n    f = lambda x: x\n    return {}\n", "lambda"),
    ("def step(telem, mem):\n    try:\n        x = 1\n    except Exception:\n        x = 2\n    return {}\n", "try"),
    ("import os\ndef step(telem, mem):\n    return {}\n", "import"),
    ("def step(telem, mem):\n    x = 5\n    x //= 2\n    return {}\n", "//="),
    ("def step(telem, mem):\n    return [i for i in range(3)]\n", "comprehension"),
    ("def step(telem):\n    return {}\n", "exactly"),
])
def test_vm_lint_rejects(src, needle):
    rep = lint(src)
    assert not rep.ok and any(needle in e for e in rep.errors), rep.errors


def test_vm_runs_and_enforces_budget():
    ok = VmProgram("import math\ndef step(telem, mem):\n    mem['n'] = mem.get('n', 0) + 1\n"
                   "    return {'throttle': clamp(telem['x'], 0.32, 1.0), 'pitch_deg': degrees(math.pi / 2)}\n")
    mem = {}
    assert ok({"x": 2.0}, mem) == {"throttle": 1.0, "pitch_deg": 90.0} and mem == {"n": 1}
    hog = VmProgram("def step(telem, mem):\n    i = 0\n    while i < 100000:\n        i += 1\n    return {}\n")
    with pytest.raises(VmRuntimeError):
        hog({}, {})
    with pytest.raises(VmCompileError):
        VmProgram("def step(telem, mem):\n    return lambda: 1\n")


def _ascent_telem(**kw):
    t = {"t": 0.0, "alt_m": 0.0, "r_m": 6371000.0, "body_radius_m": 6371000.0, "body_mu_m3_s2": 3.986004418e14,
         "v_radial_ms": 0.0, "v_tangential_ms": 288.6, "v_rel_tangential_ms": 0.0, "v_air_ms": 0.0,
         "v_surface_ms": 0.0, "dyn_pressure_pa": 0.0, "max_q_limit_pa": 54000.0, "mass_t": 567.4,
         "stage_idx": 0, "stage_fuel_t": 410.0, "max_thrust_kn": 6865.0, "isp_eff_s": 305.0,
         "target_alt_m": 400000.0, "fairing_attached": True, "local_g_ms2": 9.82, "engine_count": 9,
         "single_engine_thrust_kn": 762.8}
    t.update(kw)
    return t


def test_manifest_programs_lint_and_produce_valid_commands():
    from groundseg.fsw.contract import check_command
    progs = registry.load_manifest()
    assert {p.phase or p.kind for p in progs} >= {"ascent", "booster_landing", "powered_descent",
                                                   "atmospheric_reentry", "orbital_docking", "site"}
    for p in progs:
        rep = p.lint()
        assert rep.ok, (p.name, rep.errors)
        assert rep.size_bytes <= 24_576
        assert A.validate_action(p.upload_action()) == []
        assert A.validate_action(p.bind_action("asm_starter_lifter_1")) == []
        prog = VmProgram(p.source, p.entry)
        for telem in (_ascent_telem(), {}):  # also an empty dict: no key may be required
            cmd = prog(telem, {})
            assert check_command(p.phase or "site", cmd, 9) == [], (p.name, cmd)
        assert '"""' not in p.source  # docstrings stripped before upload


def test_ascent_program_meco_and_seco_logic():
    prog = VmProgram(registry.get("albion-ascent").source)
    mem = {}
    prog(_ascent_telem(), mem)
    mem["mode"] = "gravity"
    cmd = prog(_ascent_telem(t=150.0, alt_m=60000.0, v_air_ms=2000.0, v_radial_ms=500.0,
                             v_rel_tangential_ms=1800.0, stage_fuel_t=40.0), mem)
    assert cmd["throttle"] == 0.0 and cmd["stage_sep"] is True
    # circular 400 km orbit reached on stage 2 -> explicit SECO
    mem["mode"] = "closed"
    r = 6371000.0 + 400000.0
    vc = (3.986004418e14 / r) ** 0.5
    cmd = prog(_ascent_telem(t=500.0, alt_m=400000.0, r_m=r, v_tangential_ms=vc, stage_idx=1, stage_fuel_t=20.0,
                             fairing_attached=False, mass_t=40.0, max_thrust_kn=1160.0, isp_eff_s=463.0), mem)
    assert cmd["throttle"] == 0.0 and mem["mode"] == "seco"
