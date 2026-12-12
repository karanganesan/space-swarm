"""Fast unit tests for `scripts/demo_showcase.py` (read-only $0 judging showcase, zero secret leaks)."""
from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from groundseg.approval import ApprovalGate  # noqa: E402
from groundseg.db import GroundDB  # noqa: E402
from scripts import demo_showcase as ds  # noqa: E402

FAKE_TOKEN = "sr-SUPER_SECRET_DEMO_TOKEN_9876543210"
FAKE_HMAC_SECRET = "ultra_secret_hmac_signing_key_1234567890abcdef"
FAKE_TEAM_HASH = "teamhash_99887766554433221100aabbccdd"
FAKE_BEARER = "Bearer TOP_SECRET_BEARER_TOKEN_11223344"


def _seed_demo_db(db_path: Path) -> str:
    """Populate a realistic temporary SQLite DB containing receipts, flights, grants, and planted secrets."""
    db = GroundDB(db_path)
    try:
        db.set_meta("company_id", "co-36917")
        db.set_meta("home_spaceport_id", "earth_jiuquan")

        # Signed human approval grant (so a real HMAC hex signature sits in SQLite)
        gate = ApprovalGate(db, secret=FAKE_HMAC_SECRET)
        grant = gate.issue_grant(
            approver="navasini",
            scopes=("launch", "spend"),
            max_usd=1_000_000.0,
            ttl_seconds=3600.0,
            reason=f"Launch window (accidentally notes {FAKE_TOKEN})",
        )
        gate.consume(grant, 250_000.0)
        gate.record_request(
            scopes=("spend",),
            intent="buy repair avionics",
            summary="Pending operator review",
            estimated_usd=12_000.0,
        )
        raw_sig = grant.signature or ""
        assert len(raw_sig) >= 32

        # Leaderboard snapshot (with planted team_hash to prove redaction)
        db.save_market_snapshot(
            4550,
            "leaderboard",
            {
                "leaderboard": [
                    {
                        "rank": 6,
                        "score": {
                            "company_id": "co-36917",
                            "name": "Albion",
                            "team_hash": FAKE_TEAM_HASH,
                            "cash": 65_000.0,
                            "credit_debt": 1_200_000.0,
                            "beamed_power_revenue_usd": 340_000.0,
                            "physical_off_earth_assets_value": 580_000.0,
                            "dsn_downlink_cost": 376.58,
                            "assembly_count": 12,
                            "booster_recovered_count": 9,
                            "earth_orbit_achieved": True,
                            "vacuum_shipyard_deployed": True,
                            "rud_count": 0,
                        },
                    }
                ]
            },
        )

        # Telemetry pulses showing pre/post edge-42053 beamed solar revenue jump
        with db.tx() as c:
            pulses = [
                (10, 100, 4225, 40_000.0, 1_200_000.0, 80_000.0),
                (10, 101, 4240, 42_000.0, 1_200_000.0, 83_600.0),
                (10, 102, 4241, 43_000.0, 1_200_000.0, 84_500.0),
                (10, 103, 4250, 52_000.0, 1_200_000.0, 93_500.0),
                (10, 104, 4550, 65_000.0, 1_200_000.0, 340_000.0),
            ]
            for ep, seq, tick, cash, debt, beam in pulses:
                c.execute(
                    "INSERT INTO telemetry_pulses VALUES(?,?,?,?,?,?,0.0,0,0,'earth_jiuquan')",
                    (ep, seq, tick, cash, debt, beam),
                )

            # 11/11 live orbits: 7 Starter -> leo_return (last 3 recovered) + 4 Heavy -> sso_polar (all 4 recovered)
            flights = [
                ("flt-38394", 2187, "asm_starter_lifter_1", "earth_jiuquan", "leo_return", 1),
                ("flt-39847", 3390, "asm-39148", "earth_jiuquan", "leo_return", 0),
                ("flt-40600", 3729, "asm-39858", "earth_jiuquan", "leo_return", 1),
                ("flt-40919", 3825, "asm-40901", "earth_jiuquan", "leo_return", 0),
                ("flt-41239", 3989, "asm-41206", "earth_jiuquan", "leo_return", 1),
                ("flt-41256", 3994, "asm-41252", "earth_jiuquan", "leo_return", 1),
                ("flt-41267", 3999, "asm-41263", "earth_jiuquan", "leo_return", 1),
                ("flt-41695", 4135, "asm-41684", "earth_vandenberg", "sso_polar", 1),
                ("flt-41710", 4140, "asm-41708", "earth_vandenberg", "sso_polar", 1),
                ("flt-41743", 4145, "asm-41723", "earth_vandenberg", "sso_polar", 1),
                ("flt-41768", 4150, "asm-41757", "earth_vandenberg", "sso_polar", 1),
            ]
            for fid, tick, aid, fn, tn, rec in flights:
                c.execute(
                    "INSERT INTO flights VALUES(?,?,?,'ascent','success',?,?,'ok',510.0,32000.0,3.8,240000.0,220000.0,?,10.0,'{}')",
                    (fid, tick, aid, fn, tn, rec),
                )

            # Action receipts (shipyard, heavy lifter, gnc-41202, edge-42053, plus planted Bearer token)
            receipts = [
                (10, 200, 3392, 1, f"deployed kit kit-39371 as 'albion-leo-shipyard' (asm-39851) at leo_return {FAKE_BEARER}", "asm-39851"),
                (10, 201, 3976, 1, "compiled & uploaded BoosterLanding 'albion-booster-50536ad4' (gnc-41202)", "gnc-41202"),
                (10, 202, 4132, 1, "designed parametric vehicle 'albion-heavy-mk1' (bp-41677, dry=75.5t, prop=870.0t)", "bp-41677"),
                (10, 203, 4241, 1, "bound Edge Site Autonomy 'albion-site-guardian' (edge-42053) to asm-41250", None),
                (10, 204, 4241, 1, "bound Edge Site Autonomy 'albion-site-guardian' (edge-42053) to asm-41261", None),
            ]
            for ep, seq, tick, ok, summary, cid in receipts:
                c.execute(
                    "INSERT INTO action_receipts VALUES(?,?,?,?,?,?,NULL,NULL,NULL,NULL,'{}')",
                    (ep, seq, tick, ok, summary, cid),
                )

            c.execute(
                "INSERT INTO order_fills VALUES('trd-42737',4486,'leo_return','structural_parts','co-36917','co-36918',3500.0,8.0)"
            )

        db.save_p2p_contracts(
            [
                {
                    "id": "p2p-40807",
                    "status": "completed",
                    "proposer_id": "co-38349",
                    "payment": 40_000.0,
                    "terms": {"kind": "commodity_delivery", "commodity": "avionics", "quantity": 1.2, "node_id": "leo_return"},
                }
            ],
            tick=3822,
        )
        return raw_sig
    finally:
        db.close()


def test_demo_showcase_readonly_fast_accurate_and_zero_secret_leaks(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SPACERACE_TOKEN", FAKE_TOKEN)
    monkeypatch.setenv("SPACERACE_APPROVAL_SECRET", FAKE_HMAC_SECRET)

    db_path = tmp_path / "groundseg.sqlite3"
    raw_sig = _seed_demo_db(db_path)
    before_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()

    t0 = time.perf_counter()
    rc_text = ds.main(["--db", str(db_path), "--no-color"])
    elapsed = time.perf_counter() - t0
    text_out = capsys.readouterr().out

    assert rc_text == 0
    assert elapsed < 2.0, f"showcase took {elapsed:.2f}s (must be < 2.0s)"

    # Verify DB file is untouched (strictly ?mode=ro)
    after_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()
    assert after_sha == before_sha

    # Verify key judging milestones appear in formatted output
    for expected in (
        "11/11",
        "7/7 consecutive",
        "albion-heavy-mk1",
        "asm-39851",
        "p2p-40807",
        "$40,000.00",
        "edge-42053",
        "Unauthorized Grants: 0",
        "6/6 OK",
        "2,400/2,400",
        "600/600",
        "450/450",
    ):
        assert expected in text_out, f"missing {expected!r} in showcase output"

    # Also verify --json output
    rc_json = ds.main(["--db", str(db_path), "--json"])
    json_out = capsys.readouterr().out
    assert rc_json == 0
    parsed = json.loads(json_out)
    assert parsed["flights"]["successful_ascents"] == 11
    assert parsed["flights"]["consecutive_booster_streak"] == 7
    assert parsed["approval_gate"]["unauthorized_grants"] == 0
    assert parsed["fsw_and_twins"]["all_contracts_ok"] is True

    # ZERO secret leaks across both text and JSON outputs
    for secret in (FAKE_TOKEN, FAKE_HMAC_SECRET, FAKE_TEAM_HASH, raw_sig, "TOP_SECRET_BEARER_TOKEN_11223344"):
        assert secret not in text_out, f"secret leaked into text output: {secret}"
        assert secret not in json_out, f"secret leaked into JSON output: {secret}"


def test_demo_showcase_handles_missing_db_gracefully(tmp_path, capsys):
    missing = tmp_path / "does_not_exist.sqlite3"
    rc = ds.main(["--db", str(missing), "--no-color"])
    out = capsys.readouterr().out
    assert rc == 0
    assert not missing.exists()
    assert "6/6 OK" in out
    assert "2,400/2,400" in out
