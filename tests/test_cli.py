"""CLI integration tests for local $0 commands and resync token scrubbing."""
from __future__ import annotations

import json
import os
from pathlib import Path

from groundseg import cli
from groundseg.approval import ApprovalGate
from groundseg.db import GroundDB


def _seed_db(path: Path, snapshot: dict) -> None:
    db = GroundDB(path)
    try:
        db.save_state_snapshot(10, True, snapshot)
        db.set_meta("home_spaceport_id", "earth_jiuquan")
        db.record_epoch_reset(1, None, 0, 10, "first_boot")
        db.ingest_packets(
            1,
            [
                {
                    "seq": 1,
                    "tick": 10,
                    "kind": "telemetry_pulse",
                    "data": {
                        "tick": 10,
                        "cash": 3950000.0,
                        "credit_debt": 0.0,
                        "beamed_power_revenue_usd": 1200.0,
                        "orbital_compute_revenue_usd": 0.0,
                        "home_spaceport_id": "earth_jiuquan",
                        "home_weather": {
                            "spaceport_id": "earth_jiuquan",
                            "clearance": "clear",
                            "next_clear_eta_ticks": 0,
                        },
                        "assemblies": [],
                    },
                }
            ],
            "ws",
        )
        db.save_market_snapshot(
            10,
            "macro",
            {"curves": {"beamed_energy": {"q_world": 10.0, "q_cap": 115.0, "p_base": 480.0}}},
        )
        db.save_market_snapshot(10, "orderbook", {"orders": [], "recent_trades": []})
        db.save_market_snapshot(
            10,
            "rfps",
            {
                "rfps": [
                    {
                        "id": "rfp-1",
                        "title": "Test RFP",
                        "status": "open",
                        "ceiling_usd": 500000.0,
                        "bid_deadline_tick": 50,
                        "bid_count": 1,
                    }
                ]
            },
        )
    finally:
        db.close()


def test_local_cli_commands_work_without_token(tmp_path, monkeypatch, capsys, snapshot):
    db_path = tmp_path / "cli.sqlite3"
    _seed_db(db_path, snapshot)
    monkeypatch.delenv("SPACERACE_TOKEN", raising=False)
    monkeypatch.delenv("SPACERACE_API_TOKEN", raising=False)
    monkeypatch.setenv("SPACERACE_DB", str(db_path))

    assert cli.main(["fsw", "contracts"]) == 0
    assert "OK:" in capsys.readouterr().out

    assert cli.main(["comms", "--node", "llo_depot", "--tick", "10", "--dish-lon", "100.3"]) == 0
    comms_out = json.loads(capsys.readouterr().out)
    assert comms_out["current"]["node_id"] == "llo_depot"
    assert "next_high_gain_pass" in comms_out

    assert cli.main(["transfer", "--from", "leo_return", "--to", "llo_depot", "--now", "10", "--mode", "fast_burn"]) == 0
    tr_out = json.loads(capsys.readouterr().out)
    assert tr_out["launch_transit"]["transfer_mode"] == "fast_burn"

    assert cli.main(["dashboard", "--json"]) == 0
    dash = json.loads(capsys.readouterr().out)
    assert isinstance(dash, dict) and dash

    assert cli.main(["dashboard"]) == 0
    assert len(capsys.readouterr().out.strip()) > 20

    assert cli.main(["markets"]) == 0
    mk = json.loads(capsys.readouterr().out)
    assert "macro" in mk and "orderbook" in mk

    assert cli.main(["rfps"]) == 0
    rfps = json.loads(capsys.readouterr().out)
    assert len(rfps) == 1 and rfps[0]["id"] == "rfp-1"

    assert cli.main(["nev"]) == 0
    nev = json.loads(capsys.readouterr().out)
    assert isinstance(nev, dict) and nev

    assert cli.main(["azimuth", "--target", "leo_return"]) == 0
    az = json.loads(capsys.readouterr().out)
    assert az["spaceport"] == "earth_jiuquan" and az["exact"] is True

    assert cli.main(["playbook", "--json"]) == 0
    pb = json.loads(capsys.readouterr().out)
    assert pb["home_spaceport_id"] == "earth_jiuquan"
    assert len(pb["ranked_plays"]) >= 4 and pb["top_play"] is not None

    assert cli.main(["playbook"]) == 0
    pb_text = capsys.readouterr().out
    assert "ALBION WINNING NEV PLAYBOOK" in pb_text
    assert "Navasini or Karan" in pb_text


def test_resync_scrubs_company_team_hash(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "resync.sqlite3"
    db = GroundDB(db_path)

    class FakeClient:
        def telemetry_snapshot(self, *, compact=True, i_accept_dsn_metering=False):
            assert compact and i_accept_dsn_metering
            return {
                "tick": 42,
                "team": {"team_hash": "sr-SECRET"},
                "company": {"id": "co-1", "team_hash": "sr-SECRET"},
                "assemblies": {},
            }

    ApprovalGate(db).issue_grant(approver="navasini", scopes=("resync",), max_usd=0.0, reason="test resync")
    monkeypatch.setattr(cli, "_deps", lambda need_client=True: (None, db, FakeClient()))
    assert cli.main(["resync", "--yes"]) == 0
    saved = db.latest_state_snapshot()
    db.close()
    assert "team" not in saved
    assert "team_hash" not in saved["company"]
    assert json.loads(capsys.readouterr().out)["tick"] == 42
