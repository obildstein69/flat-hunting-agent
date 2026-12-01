"""Settings from environment variables and the YAML files in config/."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader so the app needs no extra dependency."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


@dataclass
class Settings:
    db_path: Path
    config_dir: Path
    raw_dir: Path
    imap_host: str = ""
    imap_user: str = ""
    imap_password: str = ""
    imap_folder: str = "INBOX"
    imap_allowed_senders: list[str] = field(default_factory=list)
    contact: str = ""

    @property
    def user_agent(self) -> str:
        ua = "flathunt/0.1 (private flat search; polite, low-frequency)"
        if self.contact:
            ua += f" contact: {self.contact}"
        return ua

    def yaml(self, name: str) -> dict[str, Any]:
        with open(self.config_dir / name) as fh:
            return yaml.safe_load(fh) or {}

    @property
    def criteria(self) -> dict[str, Any]:
        return self.yaml("criteria.yaml")

    @property
    def sources(self) -> list[dict[str, Any]]:
        return self.yaml("sources.yaml").get("sources", [])


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    _load_dotenv(ROOT / ".env")
    db = Path(os.environ.get("FLATHUNT_DB", ROOT / "data" / "flathunt.db"))
    cfg = Path(os.environ.get("FLATHUNT_CONFIG_DIR", ROOT / "config"))
    if not db.is_absolute():
        db = ROOT / db
    if not cfg.is_absolute():
        cfg = ROOT / cfg
    senders = os.environ.get("IMAP_ALLOWED_SENDERS", "")
    return Settings(
        db_path=db,
        config_dir=cfg,
        raw_dir=db.parent / "raw",
        imap_host=os.environ.get("IMAP_HOST", ""),
        imap_user=os.environ.get("IMAP_USER", ""),
        imap_password=os.environ.get("IMAP_PASSWORD", ""),
        imap_folder=os.environ.get("IMAP_FOLDER", "INBOX"),
        imap_allowed_senders=[s.strip().lower() for s in senders.split(",") if s.strip()],
        contact=os.environ.get("FLATHUNT_CONTACT", ""),
    )
