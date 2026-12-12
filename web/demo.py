"""Labeled synthetic flight log for local UI review. Never writes a disk database."""
from __future__ import annotations

import json
import math
import random
import sqlite3
from contextlib import contextmanager

from groundseg.db import SCHEMA

TICK = 2048


@contextmanager
def example():
    db = sqlite3.connect(":memory:")
    try:
        db.row_factory=sqlite3.Row
        db.executescript(SCHEMA)
        _populate(db)
        db.commit()
        db.execute("PRAGMA query_only=ON")
        yield db
    finally:
        db.close()


def _populate(db):
    def market(tick, kind, data):
        db.execute("INSERT INTO market_snapshots VALUES(?,?,?,?)",
                   (tick,kind,json.dumps({"tick":tick,**data}),0))

    db.execute("INSERT INTO meta VALUES('company_id',?)",(json.dumps("example-1"),))
    db.execute("INSERT INTO telemetry_pulses VALUES (1,1,?,3142880,0,0,0,1,0,'earth_jiuquan')",(TICK,))
    rng = random.Random(56)
    names = ["Albion", "Kepler Works", "Aster Labs", "Far Horizon", "Meridian"]
    score = [4.1,4.4,3.5,3.0,4.68]
    for i in range(120):
        entries = []
        for j,name in enumerate(names):
            score[j] += [0.037,0.023,0.024,0.03,0.042][j] + rng.uniform(-0.10,0.10)
            entries.append({"score":{"name":name,"company_id":f"example-{j+1}",
                                     "net_economic_value":round(score[j]*1e6,2)}})
        entries.sort(key=lambda item:-item["score"]["net_economic_value"])
        for rank, entry in enumerate(entries,1):
            entry["rank"]=rank
        market(TICK-119+i,"leaderboard",{"leaderboard":entries})

    sectors = {}
    for key,volume,cap,base in [("beamed_energy",92.3,125,480), ("orbital_compute",85,98,620),
                                ("zero_g_manufacturing",26.6,86,175000),("rare_metals",76.8,192,105000)]:
        sectors[key]={"tick_world_supply":volume, "demand_capacity":cap,
                      "base_price_usd":base, "clearing_price_usd":base/(1+0.65*volume/cap)}
    market(TICK,"macro",{"sectors":sectors})
    market(TICK,"rfps",{"rfps":[],"public_utilities":[
        {"company_id":"example-2","node_id":"leo_return","label":"Kepler relay",
         "assembly_id":"demo-hub","tariff":{"public_access":True,"relay_price_per_cmd":8,"depot_price_per_t":{"lox":1100}}}]})
    market(TICK,"p2p_listings",{"listings":[{"id":"demo-listing","company_id":"example-3","node_id":"llo_depot",
           "unit_price":1260,"service_kind":"depot_fuel","capacity":14,"description":"LOX storage","updated_tick":TICK}]})
    market(TICK,"orderbook",{"orders":[],"clearing_fee_bps":50})
    for i,(label,node,temp,power,health,link,wait,battery,fault) in enumerate([
        ("Lifter Mk-I","earth_jiuquan",291.4,1,1,"high_gain_pass",0,53,0),
        ("Pioneer","shackleton_rim",223.6,.54,.81,"low_rate_beacon",4,21,1),
        ("Meridian 02","leo_return",302.5,.95,.99,"high_gain_pass",0,45,0),
        ("Faraday","geo_ring",318.2,.87,.96,"high_gain_pass",0,88,0),
        ("Kestrel","low_mars_orbit",265.8,.76,.98,"occluded_blackout",12,74,0),
    ]):
        db.execute("INSERT INTO assembly_telemetry VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (TICK,f"demo-{i}",label,node,0,link,health,battery,0,power,temp,fault,TICK+wait,"{}"))
    for i,(scope,label,usd) in enumerate([
        ("hitl","Flight qualification · Ascent",2000),
        ("spend","Propellant purchase · Jiuquan",18460),
        ("launch","Transfer to low Earth orbit",0),
    ]):
        db.execute("""INSERT INTO approval_requests(id,scopes,intent,summary,estimated_usd,status,created_at)
                      VALUES(?,?,?,?,?,'pending',?)""",
                   (f"demo-{i+1:03d}",json.dumps([scope]),label,label,usd,i))
    for body,lat,lon in [("moon",-84.5,24.0),("mars",18.5,77.2)]:
        for i in range(10):
            for j in range(18):
                shade = math.exp(-((i-6)**2+(j-11)**2)/14)
                ore = math.exp(-((i-3)**2+(j-4)**2)/11)
                grades={"water_ice":round(.005+.094*shade+.03*ore+rng.random()*.012,5),
                        "rare_earths":round(.0003+.008*ore+rng.random()*.002,6),
                        "regolith":round(.70+.18*(1-shade)+.04*rng.random(),4)}
                db.execute("INSERT INTO geoscan_cells VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (body,lat+i*.25,lon+j*.25,TICK-3,.04,json.dumps(grades),round(22*rng.random(),2),
                            round(rng.random()*.4,2),.8,0,120000,1,1))
