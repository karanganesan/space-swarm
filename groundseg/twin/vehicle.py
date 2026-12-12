"""Vehicle model built from a server blueprint (telemetry `blueprints[...]`) or a design spec."""
from __future__ import annotations

from dataclasses import dataclass, field

from .physics import LOX_FRAC, FUEL_COMMODITY, isp_vac, stage_dry_floor


@dataclass
class StageModel:
    name: str
    propellant: str
    prop_t: float
    engines: int
    thrust_per_engine_kn: float
    eps: float
    reusable: bool
    dry_t: float

    @property
    def isp_vac(self) -> float:
        return isp_vac(self.propellant, self.eps)

    @property
    def thrust_vac_kn(self) -> float:
        return self.engines * self.thrust_per_engine_kn

    def commodity_split(self, prop_t: float | None = None) -> dict[str, float]:
        p = self.prop_t if prop_t is None else prop_t
        lf = LOX_FRAC[self.propellant]
        out = {FUEL_COMMODITY[self.propellant]: p * (1.0 - lf)}
        if lf > 0:
            out["lox"] = p * lf
        return out


@dataclass
class VehicleModel:
    name: str
    stages: list[StageModel]
    fairing: dict | None = None
    heatshield: dict | None = None
    other_dry_t: float = 0.0           # frame/avionics mass riding on the final stage
    cargo_capacity_t: float = 0.0
    extras: dict = field(default_factory=dict)

    @property
    def reusable(self) -> bool:
        """The booster recovery program applies to the first stage only."""
        return bool(self.stages and self.stages[0].reusable)

    @classmethod
    def from_blueprint(cls, bp: dict) -> "VehicleModel":
        stages = []
        for s in bp.get("stages") or []:
            dry = float(s.get("dry_mass_t") or 0.0)
            if dry <= 0:
                dry = stage_dry_floor(float(s["propellant_mass_t"]), s["propellant"], int(s["engine_count"]),
                                      float(s["thrust_per_engine_kn"]), float(s["nozzle_expansion_ratio"]),
                                      bool(s.get("reusable")))
            stages.append(StageModel(s.get("name", f"S{len(stages)+1}"), s["propellant"], float(s["propellant_mass_t"]),
                                     int(s["engine_count"]), float(s["thrust_per_engine_kn"]),
                                     float(s["nozzle_expansion_ratio"]), bool(s.get("reusable")), dry))
        fairing = bp.get("fairing") or None
        if fairing and float(fairing.get("diameter_m") or 0) <= 0:
            fairing = None
        hs = bp.get("heatshield") or None
        if hs and float(hs.get("diameter_m") or 0) <= 0:
            hs = None
        total_dry = float(bp.get("dry_mass_t") or 0.0)
        accounted = sum(s.dry_t for s in stages) + (float(fairing.get("mass_t") or 0.0) if fairing else 0.0)
        return cls(bp.get("name", bp.get("id", "vehicle")), stages, fairing, hs,
                   max(0.0, total_dry - accounted), float(bp.get("cargo_capacity_t") or 0.0),
                   {"blueprint_id": bp.get("id")})

    def propellant_order(self, fuel_fraction: float = 1.0) -> dict[str, float]:
        """Tonnes of each commodity needed to fill every stage (refuel/spot_trade planning)."""
        out: dict[str, float] = {}
        for s in self.stages:
            for k, v in s.commodity_split(s.prop_t * fuel_fraction).items():
                out[k] = out.get(k, 0.0) + v
        return out

    @property
    def gross_mass_t(self) -> float:
        return (sum(s.dry_t + s.prop_t for s in self.stages) + self.other_dry_t
                + (float(self.fairing.get("mass_t") or 0.0) if self.fairing else 0.0))
