"""Settings from the environment. Every value has a default that works on a laptop."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from fieldkit.config import Common, env_int, env_str


@dataclass(frozen=True)
class Settings:
    # The settings every collector app shares; the recipient stays in SAKUGA_DIGEST_TO.
    common: Common = field(
        default_factory=lambda: Common.load("SAKUGA", mail_to="SAKUGA_DIGEST_TO")
    )
    # Sweeps: twice a day, the morning one an hour ahead of the digest, since a busy one can take
    # over half of it. Digest: once a day, of the cels first seen since the last one.
    schedule: str = field(default_factory=lambda: env_str("SAKUGA_SCHEDULE", "0 7,19 * * *"))
    digest_schedule: str = field(default_factory=lambda: env_str("SAKUGA_DIGEST", "0 8 * * *"))
    # eBay Browse API app keys; without them eBay is not searched.
    ebay_client_id: str = field(default_factory=lambda: os.environ.get("EBAY_CLIENT_ID", ""))
    ebay_client_secret: str = field(
        default_factory=lambda: os.environ.get("EBAY_CLIENT_SECRET", "")
    )
    ebay_marketplace: str = field(
        default_factory=lambda: env_str("SAKUGA_EBAY_MARKETPLACE", "EBAY_GB")
    )
    tries: int = field(default_factory=lambda: env_int("SAKUGA_TRIES", 3))
    # Names the pages answer to besides the public URL's, comma-separated. With neither set,
    # any Host is answered.
    allowed_hosts: str = field(default_factory=lambda: env_str("SAKUGA_ALLOWED_HOSTS"))
    headless: bool = field(default_factory=lambda: os.environ.get("SAKUGA_HEADLESS", "1") != "0")

    @property
    def img_dir(self) -> Path:
        return self.common.data_dir / "img"


def load() -> Settings:
    s = Settings()
    s.img_dir.mkdir(parents=True, exist_ok=True)
    return s
