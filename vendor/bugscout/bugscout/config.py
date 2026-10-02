"""All tunables live here so a run is fully described by one object."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


@dataclass
class Config:
    # --- target -----------------------------------------------------------
    package: str = ""
    out_dir: str = "bugscout_out"

    # --- exploration ------------------------------------------------------
    max_steps: int = 150            # device actions spent on exploration
    settle_s: float = 1.2           # wait after each action before looking
    policy: str = "heuristic"       # "heuristic" (free) or "llm"
    seed: int = 0
    list_samples: int = 5           # rows worth tapping per list, per screen
    max_nav_steps: int = 12         # navigation-only steps before giving up and resetting
    max_resets_without_progress: int = 3

    # --- safety -----------------------------------------------------------
    sandbox: bool = False           # True = the account is disposable, lift guardrails

    # --- judge ------------------------------------------------------------
    max_verify: int = 25            # findings the judge will try to reproduce
    record_video: bool = True       # screenrecord the reproduction run (best effort)

    # --- oracles ----------------------------------------------------------
    visual_oracle: bool = False     # LLM looks at each new screen (costs tokens)
    min_touch_dp: int = 32          # flag tap targets smaller than this
    visual_min_confidence: float = 0.8

    # --- test data --------------------------------------------------------
    # e.g. {"email": "...", "username": "...", "password": "..."}
    credentials: dict = field(default_factory=dict)

    # --- models -----------------------------------------------------------
    # Cheap model picks actions on every step; strong model only judges screens.
    cheap_model: str = field(
        default_factory=lambda: os.environ.get("BUGSCOUT_CHEAP_MODEL", "claude-haiku-4-5-20251001")
    )
    strong_model: str = field(
        default_factory=lambda: os.environ.get("BUGSCOUT_STRONG_MODEL", "claude-sonnet-5")
    )
    # Optional, for cost estimates in the report: USD per million tokens.
    # Left empty on purpose; prices change, so set them yourself.
    # e.g. {"claude-haiku-4-5-20251001": (1.0, 5.0)}
    prices_per_mtok: dict = field(default_factory=dict)
