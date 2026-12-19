from __future__ import annotations

import json
import os
from pathlib import Path

from pydantic import BaseModel, Field, HttpUrl


class WatchedProduct(BaseModel):
    name: str
    url: HttpUrl
    official_domains: list[str] = Field(min_length=1)


class SourceConfig(BaseModel):
    name: str
    kind: str
    url: HttpUrl
    enabled: bool = True
    limit: int = Field(default=10, ge=1, le=50)
    products: list[WatchedProduct] = Field(default_factory=list)
    lookback_days: int = Field(default=21, ge=1, le=90)
    min_comments: int = Field(default=5, ge=0)
    min_points: int = Field(default=0, ge=0)


class WorkflowConfig(BaseModel):
    sources: list[SourceConfig]
    max_candidates: int = Field(default=20, ge=1, le=100)
    select_count: int = Field(default=1, ge=1, le=3)
    research_candidate_limit: int = Field(default=8, ge=1, le=20)
    min_score: float = Field(default=3.1, ge=0, le=5)
    min_evidence_items: int = Field(default=1, ge=1, le=5)
    prefer_adopted_apps: bool = False
    product_cooldown_days: int = Field(default=56, ge=1, le=365)
    emerging_window: int = Field(default=4, ge=2, le=12)
    application_product_only: bool = True
    application_categories: list[str] = Field(
        default_factory=lambda: [
            "education",
            "healthcare",
            "legal",
            "marketing",
            "ecommerce",
            "aigc",
            "productivity",
            "design_and_coding",
            "consumer",
            "robotics",
            "enterprise_application",
        ],
        min_length=1,
        max_length=20,
    )
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_fast_model: str = "deepseek-v4-flash"
    deepseek_quality_model: str = "deepseek-v4-pro"
    request_timeout_seconds: int = Field(default=25, ge=5, le=120)

    @classmethod
    def load(cls, path: Path) -> "WorkflowConfig":
        return cls.model_validate(json.loads(path.read_text(encoding="utf-8")))

    @property
    def api_key(self) -> str | None:
        return os.getenv("DEEPSEEK_API_KEY")
