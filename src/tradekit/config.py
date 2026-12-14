"""Settings and configuration management for tradekit."""

import os
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from pydantic import Field
from pydantic_settings import BaseSettings

from tradekit.paths import cache_dir as _default_cache_dir

ET = ZoneInfo("America/New_York")


def now_et() -> datetime:
    """Get current time in US Eastern."""
    return datetime.now(ET)


def previous_session(today: date | None = None) -> date:
    """The last weekday before ``today`` (New York date by default). Market holidays are not skipped."""
    day = (today or now_et().date()) - timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def _project_root() -> Path:
    """Walk up from this file to find the project root (where pyproject.toml lives)."""
    p = Path(__file__).resolve().parent
    while p != p.parent:
        if (p / "pyproject.toml").exists():
            return p
        p = p.parent
    return Path.cwd()


PROJECT_ROOT = _project_root()


def env_file_candidates() -> list[Path]:
    """Build the .env load chain, in precedence order (lowest → highest).

        1. ./.env                 — project-local standalone
        2. ~/.claude/.env         — Claude Code default
        3. $PAI_DIR/.env          — PAI ecosystem shared config

    Public because it is the only sanctioned way to locate credentials on disk.
    Anything that needs a key should search this chain rather than reaching into
    a sibling repository's checkout, which is not portable across machines.
    """
    candidates: list[Path] = [
        PROJECT_ROOT / ".env",
        Path.home() / ".claude" / ".env",
    ]
    pai_dir = os.environ.get("PAI_DIR")
    if pai_dir:
        candidates.append(Path(os.path.expandvars(pai_dir)).expanduser() / ".env")
    seen: set[str] = set()
    ordered: list[Path] = []
    for p in candidates:
        key = str(p)
        if key in seen:
            continue
        seen.add(key)
        ordered.append(p)
    return ordered


def env_credential(name: str) -> str:
    """Read ``name`` from the process env, falling back to the shared .env chain.

    The settings fields are ``backtest_access_key`` / ``backtest_secret_key``, but the
    shared .env stores these under the vendor's own ``MASSIVE_S3_*`` names. Pydantic maps
    a field to an env var by field name, so it never sees them — and loading a .env into
    pydantic settings does **not** populate ``os.environ``, so a plain ``os.environ.get``
    fallback misses too. Both lookups therefore returned empty and the call failed as an
    unauthenticated ``ClientError``, which the fetch handler reports as a bare exception
    type (CWE-209). The result was a silent, blank-charted blotter.

    ``env_file_candidates()`` is the sanctioned way to locate credentials on disk, so use
    it rather than adding a pydantic alias — aliases resolve inconsistently against
    ``env_file`` sources.
    """
    val = os.environ.get(name, "")
    if val:
        return val
    for path in env_file_candidates():
        try:
            if not path.exists():
                continue
            for line in path.read_text().splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, raw = line.partition("=")
                if key.strip().removeprefix("export ") == name:
                    return raw.split("  #")[0].strip().strip("\"'")
        except OSError:
            continue
    return ""


def _resolve_env_files() -> list[str]:
    """String form of ``env_file_candidates`` for pydantic-settings."""
    return [str(p) for p in env_file_candidates()]


def shared_env_path() -> Path:
    """Return the recommended shared .env path for write operations.

    Used by `tradekit init` to decide where to persist keys. Prefers
    $PAI_DIR/.env when PAI_DIR is set, otherwise ~/.claude/.env if the
    directory exists, otherwise a project-local .env.
    """
    pai_dir = os.environ.get("PAI_DIR")
    if pai_dir:
        return Path(os.path.expandvars(pai_dir)).expanduser() / ".env"
    claude_dir = Path.home() / ".claude"
    if claude_dir.exists():
        return claude_dir / ".env"
    return PROJECT_ROOT / ".env"


_ENV_FILES = _resolve_env_files()


class DataSettings(BaseSettings):
    model_config = {"env_file": _ENV_FILES, "env_file_encoding": "utf-8", "extra": "ignore"}

    alphavantage_api_key: str = ""
    massive_api_key: str = ""
    finviz_api_key: str = ""
    yahoo_cache_ttl_minutes: int = 5
    finviz_cache_ttl_minutes: int = 10
    cache_dir: Path = Field(default_factory=_default_cache_dir)
    backtest_access_key: str = ""
    backtest_secret_key: str = ""
    backtest_bucket: str = "flatfiles"
    backtest_endpoint: str = "https://files.massive.com"
    # Separate credential from `massive_api_key` (MCP path, used by MassiveProvider)
    # and from `backtest_access_key`/`backtest_secret_key` (S3 flat files), despite
    # being the same vendor (Massive IS Polygon — see docs/SPEC.md Known Gaps).
    # Used for the direct REST aggs endpoint (api.polygon.io) by reports/blotter.py's
    # same-day fallback and data/massive_rest.py (regime inputs). Consolidating these
    # three schemes is tracked, not done here.
    polygon_api_key: str = ""


class ScreenerSettings(BaseSettings):
    min_gap_pct: float = 2.0
    min_premarket_volume: int = 200_000
    min_price: float = 2.0
    max_price: float = 200.0
    min_avg_volume: int = 500_000
    max_results: int = 20


class AlertSettings(BaseSettings):
    slack_webhook_url: str = ""
    smtp_host: str = ""
    smtp_user: str = ""
    smtp_password: str = ""
    alert_score_threshold: int = 75


class Settings(BaseSettings):
    model_config = {
        "env_file": _ENV_FILES,
        "env_file_encoding": "utf-8",
        "extra": "ignore",
    }

    data: DataSettings = Field(default_factory=DataSettings)
    screener: ScreenerSettings = Field(default_factory=ScreenerSettings)
    alerts: AlertSettings = Field(default_factory=AlertSettings)
    config_dir: Path = PROJECT_ROOT / "config"
    data_source: str = "yahoo"
    massive_mcp_package: str = "git+https://github.com/massive-com/mcp_massive@v0.7.0"

    def load_watchlists(self) -> dict[str, list[str]]:
        path = self.config_dir / "watchlists.yaml"
        if not path.exists():
            return {"default": []}
        with open(path) as f:
            data = yaml.safe_load(f) or {}
        # Normalize: ensure all values are lists
        return {k: (v if isinstance(v, list) else []) for k, v in data.items()}

    def load_screener_presets(self) -> dict:
        path = self.config_dir / "screener.yaml"
        if not path.exists():
            return {}
        with open(path) as f:
            return yaml.safe_load(f) or {}

    def load_indicator_presets(self) -> dict:
        path = self.config_dir / "indicators.yaml"
        if not path.exists():
            return {}
        with open(path) as f:
            return yaml.safe_load(f) or {}


def get_settings() -> Settings:
    return Settings()
