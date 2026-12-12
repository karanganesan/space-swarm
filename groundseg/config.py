"""Configuration: reads SPACERACE_* from the environment, falling back to ./.env.

The token is never logged. `Config.redacted()` is safe to print.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


@dataclass(frozen=True)
class Config:
    token: str
    base_url: str
    db_path: Path
    docs_dir: Path
    source_tag: str = "daemon"

    @property
    def ws_base(self) -> str:
        return self.base_url.replace("https://", "wss://", 1).replace("http://", "ws://", 1)

    def redacted(self) -> dict:
        t = self.token
        return {
            "token": (t[:7] + "…") if t else "(missing)",
            "base_url": self.base_url,
            "db_path": str(self.db_path),
        }


def load_config(env_file: Path | None = None) -> Config:
    dot = _load_dotenv(env_file or ROOT / ".env")

    def get(name: str, default: str = "") -> str:
        return os.environ.get(name) or dot.get(name) or default

    token = get("SPACERACE_TOKEN") or get("SPACERACE_API_TOKEN")
    if not token.startswith("sr-"):
        raise SystemExit("SPACERACE_TOKEN (sr-...) is not set; put it in .env or the environment")
    return Config(
        token=token,
        base_url=get("SPACERACE_BASE", "https://space-race.durableintel.com").rstrip("/"),
        db_path=Path(get("SPACERACE_DB", str(ROOT / "data" / "groundseg.sqlite3"))),
        docs_dir=Path(get("SPACERACE_DOCS", str(ROOT / "spacerace-docs"))),
        source_tag=get("SPACERACE_SOURCE_TAG", "daemon"),
    )
