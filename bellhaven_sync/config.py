"""Configuration: environment variables, with an optional .env file for local use."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from . import normalize as N

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SITE = "https://analyst-assessment-production.up.railway.app"


def load_dotenv(path: Path | None = None) -> None:
    """Minimal .env reader (KEY=VALUE per line). Real environment variables win."""
    path = path or PROJECT_ROOT / ".env"
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


@dataclass(frozen=True)
class Config:
    site_base_url: str = DEFAULT_SITE
    crm_api_base: str = DEFAULT_SITE + "/api/v1"
    crm_token: str = ""
    # The operator whose website is the source of truth for "who owns what".
    operator_name: str = "Bellhaven Senior Living"
    db_path: Path = PROJECT_ROOT / "data" / "state.db"
    reviewer: str = "reviewer"
    # Safety valve: abort a run if the scrape returns fewer than this share of
    # the locations seen on the previous successful run (site outage / redesign
    # must not look like a wave of closures).
    min_location_ratio: float = 0.8
    request_delay: float = 0.1
    max_pages: int = 500

    @property
    def brand_tokens(self) -> frozenset[str]:
        """Distinctive words of the operator name, e.g. {'bellhaven'}."""
        return frozenset(t for t in N.name_tokens(self.operator_name) if t not in N.GENERIC_NAME_WORDS)

    def crm_browser_url(self, account_id: str) -> str | None:
        """Link to the read-only CRM browser. Built at render time, never stored."""
        if not self.crm_token or not account_id:
            return None
        return f"{self.site_base_url.rstrip('/')}/crm/{self.crm_token}/accounts/{account_id}"

    @classmethod
    def from_env(cls, *, dotenv: bool = True) -> "Config":
        if dotenv:
            load_dotenv()
        env = os.environ
        site = env.get("SITE_BASE_URL", DEFAULT_SITE).rstrip("/")
        db = Path(env["STATE_DB"]) if env.get("STATE_DB") else PROJECT_ROOT / "data" / "state.db"
        return cls(
            site_base_url=site,
            crm_api_base=env.get("CRM_API_BASE", site + "/api/v1").rstrip("/"),
            crm_token=env.get("CRM_API_TOKEN", ""),
            operator_name=env.get("OPERATOR_NAME", "Bellhaven Senior Living"),
            db_path=db,
            reviewer=env.get("REVIEWER_NAME", "reviewer"),
            min_location_ratio=float(env.get("MIN_LOCATION_RATIO", "0.8")),
            request_delay=float(env.get("REQUEST_DELAY", "0.1")),
        )
