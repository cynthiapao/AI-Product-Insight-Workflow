from __future__ import annotations

import re

from datetime import datetime, timezone
from enum import Enum
from hashlib import sha256
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def canonicalize_url(value: str) -> str:
    parts = urlsplit(value.strip())
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ValueError("URL must use http or https")
    blocked = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "ref"}
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query) if k.lower() not in blocked])
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, query, ""))


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CandidateScore(StrictModel):
    relevance: int = Field(ge=0, le=5)
    novelty: int = Field(ge=0, le=5)
    product_depth: int = Field(ge=0, le=5)
    evidence: int = Field(ge=0, le=5)
    total: float = Field(ge=0, le=5)
    reason: str = Field(min_length=10, max_length=300)

    @model_validator(mode="after")
    def total_matches_dimensions(self) -> "CandidateScore":
        expected = round(
            self.relevance * 0.35
            + self.novelty * 0.25
            + self.product_depth * 0.25
            + self.evidence * 0.15,
            2,
        )
        if abs(self.total - expected) > 0.02:
            self.total = expected
        return self


class ProductCandidate(StrictModel):
    candidate_id: str = ""
    name: str = Field(min_length=1, max_length=160)
    url: HttpUrl
    source: str = Field(min_length=1, max_length=80)
    summary: str = Field(default="", max_length=1200)
    hn_story_id: int | None = Field(default=None, ge=1)
    market_segment: Literal["established", "emerging"] = "emerging"
    announcement_url: HttpUrl | None = None
    official_domains: list[str] = Field(default_factory=list)
    discussion_points: int = Field(default=0, ge=0)
    discussion_comments: int = Field(default=0, ge=0)
    published_at: datetime | None = None
    discovered_at: datetime = Field(default_factory=utc_now)
    author_notes: str = Field(default="", max_length=8000)
    manual: bool = False
    score: CandidateScore | None = None

    @field_validator("url", mode="before")
    @classmethod
    def normalize_url(cls, value: object) -> object:
        return canonicalize_url(str(value))

    @model_validator(mode="after")
    def populate_id(self) -> "ProductCandidate":
        if not self.candidate_id:
            raw = f"{self.name.casefold()}|{canonicalize_url(str(self.announcement_url or self.url))}"
            self.candidate_id = sha256(raw.encode("utf-8")).hexdigest()[:16]
        return self


class CandidateAssessment(StrictModel):
    candidate_id: str
    application_fit: bool = False
    application_category: str = Field(default="non_application", min_length=2, max_length=60)
    score: CandidateScore


class CandidateSelection(StrictModel):
    assessments: list[CandidateAssessment]
    selected_ids: list[str] = Field(default_factory=list, max_length=3)


class EvidenceItem(StrictModel):
    title: str = Field(min_length=1, max_length=240)
    url: HttpUrl
    excerpt: str = Field(min_length=20, max_length=5000)
    source_type: Literal["official", "release", "report", "community", "feed", "manual"]
    retrieved_at: datetime = Field(default_factory=utc_now)


class EvidenceQuality(str, Enum):
    insufficient = "insufficient"
    usable = "usable"
    strong = "strong"


class ResearchPack(StrictModel):
    adoption_evidence_urls: list[HttpUrl] = Field(default_factory=list, max_length=5)
    update_evidence_urls: list[HttpUrl] = Field(default_factory=list, max_length=5)
    candidate: ProductCandidate
    evidence: list[EvidenceItem]
    verified_facts: list[str] = Field(default_factory=list, max_length=12)
    open_questions: list[str] = Field(default_factory=list, max_length=8)
    quality: EvidenceQuality
    collection_diagnostics: list[str] = Field(default_factory=list, max_length=20)


class ResearchAnalysis(StrictModel):
    adoption_evidence_urls: list[HttpUrl] = Field(default_factory=list, max_length=5)
    update_evidence_urls: list[HttpUrl] = Field(default_factory=list, max_length=5)
    verified_facts: list[str] = Field(default_factory=list, max_length=12)
    open_questions: list[str] = Field(default_factory=list, max_length=8)
    quality: EvidenceQuality


class DesignPattern(StrictModel):
    name: str = Field(min_length=2, max_length=80)
    principle: str = Field(min_length=20, max_length=500)
    applies_when: str = Field(min_length=10, max_length=300)


class EditorialAngle(StrictModel):
    reader_problem: str = Field(min_length=10, max_length=400)
    primary_mechanism: str = Field(min_length=10, max_length=400)
    task_changes: list[str] = Field(min_length=1, max_length=5)
    supporting_mechanisms: list[str] = Field(default_factory=list, max_length=3)
    evidence_urls: list[HttpUrl] = Field(min_length=1, max_length=8)
    author_lens: str = Field(default="", max_length=1000)
    boundaries: list[str] = Field(min_length=1, max_length=5)


class ProductInsight(StrictModel):
    editorial_angle: EditorialAngle | None = None
    one_line: str = Field(min_length=20, max_length=180)
    core_mechanism: str = Field(min_length=40, max_length=800)
    why_it_works: str = Field(min_length=40, max_length=800)
    limitations: list[str] = Field(min_length=1, max_length=4)
    personal_judgment: str = Field(min_length=40, max_length=700)
    patterns: list[DesignPattern] = Field(min_length=1, max_length=4)


class ArticleDraft(StrictModel):
    slug: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    title: str = Field(min_length=8, max_length=80)
    summary: str = Field(
        min_length=20,
        max_length=90,
        description="用于首页产品洞察模块、产品洞察列表页及文章页导语的一行说明",
    )
    read_minutes: int = Field(default=5, ge=3, le=6)
    tags: list[str] = Field(min_length=1, max_length=4)
    opening: str = Field(min_length=40, max_length=500)
    core_experience: str = Field(min_length=80, max_length=1000)
    why_it_works: str = Field(min_length=80, max_length=1000)
    boundaries: str = Field(min_length=60, max_length=800)
    personal_judgment: str = Field(min_length=80, max_length=900)
    transferable_methods: list[DesignPattern] = Field(min_length=1, max_length=4)
    product_takeaway: str = Field(
        default="",
        max_length=300,
        description="面向 AI 产品经理的一段简洁产品启示",
    )
    author_notes: str = Field(default="", max_length=8000)
    sources: list[EvidenceItem] = Field(min_length=1)
    review_status: Literal["draft", "approved"] = "draft"
    generated_at: datetime = Field(default_factory=utc_now)


class ArticleContent(StrictModel):
    slug: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    title: str = Field(min_length=8, max_length=80)
    summary: str = Field(
        min_length=20,
        max_length=90,
        description="用于首页产品洞察模块、产品洞察列表页及文章页导语的一行说明",
    )
    read_minutes: int = Field(default=5, ge=3, le=6)
    tags: list[str] = Field(min_length=1, max_length=4)
    opening: str = Field(min_length=40, max_length=500)
    core_experience: str = Field(min_length=80, max_length=1000)
    why_it_works: str = Field(min_length=80, max_length=1000)
    boundaries: str = Field(min_length=60, max_length=800)
    personal_judgment: str = Field(min_length=80, max_length=900)
    transferable_methods: list[DesignPattern] = Field(min_length=1, max_length=4)
    product_takeaway: str = Field(
        default="",
        max_length=300,
        description="面向 AI 产品经理的一段简洁产品启示",
    )


class ComparisonRow(StrictModel):
    label: str = Field(min_length=1, max_length=40)
    strength: str = Field(min_length=2, max_length=140)
    gap: str = Field(min_length=2, max_length=140)


def x_preflight_length(text: str) -> int:
    """Conservative budget, not a replacement for X's own weighted counter."""
    size = sum(1 if ord(char) < 128 else 2 for char in text)
    for url in re.findall(r"https?://\S+", text):
        size += max(0, 23 - sum(1 if ord(char) < 128 else 2 for char in url))
    return size


class XThreadPost(StrictModel):
    text: str = Field(min_length=20, max_length=280)
    image_kind: Literal["cover", "screenshot", "none"] = "none"
    screenshot_id: str | None = Field(default=None, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    alt_text: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def image_reference(self) -> "XThreadPost":
        if (self.image_kind == "screenshot") != (self.screenshot_id is not None):
            raise ValueError("Only screenshot posts must supply screenshot_id")
        if self.image_kind != "none" and not self.alt_text.strip():
            raise ValueError("Image posts require alt_text")
        return self


class OfficialMention(StrictModel):
    product_name: str = Field(min_length=1, max_length=80)
    handle: str = Field(pattern=r"^@[A-Za-z0-9_]{1,15}$")
    profile_url: HttpUrl
    verification_status: Literal["verified_from_evidence", "needs_review"] = "needs_review"

    @model_validator(mode="after")
    def profile_matches_handle(self) -> "OfficialMention":
        parsed = urlsplit(str(self.profile_url))
        if (parsed.hostname or "").lower() not in {"x.com", "www.x.com", "twitter.com", "www.twitter.com"}:
            raise ValueError("Official account profile must use x.com or twitter.com")
        profile_name = parsed.path.strip("/").split("/", 1)[0]
        if profile_name.casefold() != self.handle[1:].casefold():
            raise ValueError("Official account profile path must match the handle")
        return self


class XPost(StrictModel):
    format: Literal["thread", "single"] = "thread"
    text: str = Field(min_length=20, max_length=280)
    headline: str = Field(min_length=4, max_length=80)
    image_recommended: bool = True
    image_brief: str = Field(min_length=10, max_length=300)
    alt_text: str = Field(min_length=10, max_length=300)
    visual_caption: str = Field(default="", max_length=180)
    comparison_rows: list[ComparisonRow] = Field(default_factory=list, max_length=4)
    thread: list[XThreadPost] = Field(default_factory=list, max_length=8)
    mentions_applicable: bool = False
    official_mentions: list[OfficialMention] = Field(default_factory=list, max_length=8)
    unresolved_product_mentions: list[str] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def validate_thread(self) -> "XPost":
        if self.format == "single" and self.thread:
            raise ValueError("Single-post mode must not include thread posts")
        if self.thread and len(self.thread) < 3:
            raise ValueError("X threads require 3-8 posts")
        if self.thread and self.thread[0].image_kind != "cover":
            raise ValueError("The first post must use the 16:9 cover")
        for index, post in enumerate(self.thread, 1):
            if x_preflight_length(f"{index}/{len(self.thread)}\n{post.text}") > 280:
                raise ValueError(f"X thread post {index} exceeds the 280 preflight budget; shorten it")
        if self.mentions_applicable and not (self.official_mentions or self.unresolved_product_mentions):
            raise ValueError("Product mentions must include an official handle or an unresolved review item")
        content = "\n".join([self.text, *(post.text for post in self.thread)]).casefold()
        for mention in self.official_mentions:
            if mention.handle.casefold() not in content:
                raise ValueError(f"Official handle {mention.handle} must appear in the X copy")
        return self


class XiaohongshuDraft(StrictModel):
    title: str = Field(min_length=6, max_length=40)
    body: str = Field(min_length=80, max_length=2200)
    hashtags: list[str] = Field(min_length=2, max_length=8)

    @field_validator("hashtags")
    @classmethod
    def normalize_hashtags(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for tag in value:
            tag = tag.strip().lstrip("#")[:24]
            if tag and tag not in cleaned:
                cleaned.append(tag)
        if len(cleaned) < 2:
            raise ValueError("At least two distinct hashtags are required")
        return cleaned


class ScreenshotRequirement(StrictModel):
    screenshot_id: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    filename: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]*\.(?:png|jpg|jpeg|webp)$")
    required: bool = True
    source_kind: Literal["personal", "product"]
    purpose: str = Field(min_length=10, max_length=240)
    capture: str = Field(min_length=10, max_length=400)
    annotation: str = Field(default="", max_length=120)
    used_for: list[Literal["x", "xiaohongshu"]] = Field(min_length=1, max_length=2)


class CarouselSlide(StrictModel):
    order: int = Field(ge=1, le=8)
    kind: Literal["cover", "screenshot", "insight", "comparison", "closing"]
    title: str = Field(min_length=2, max_length=60)
    body: str = Field(default="", max_length=240)
    comparison_rows: list[ComparisonRow] = Field(default_factory=list, max_length=4)
    screenshot_id: str | None = Field(
        default=None,
        pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$",
    )


class SocialBundle(StrictModel):
    social_standard: Literal["legacy", "v5"] = "legacy"
    content_track: Literal["deep_insight", "standalone_engagement"] = "deep_insight"
    article_slug: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    key_takeaway: str = Field(min_length=20, max_length=180)
    x_post: XPost
    xiaohongshu: XiaohongshuDraft
    carousel: list[CarouselSlide] = Field(min_length=4, max_length=8)
    screenshots: list[ScreenshotRequirement] = Field(min_length=1, max_length=6)

    @model_validator(mode="after")
    def references_are_consistent(self) -> "SocialBundle":
        if self.social_standard == "v5":
            if self.x_post.format == "thread" and not self.x_post.thread:
                raise ValueError("The v5 thread format requires 3-8 posts")
            if len(self.xiaohongshu.title) > 20:
                raise ValueError("The v5 Xiaohongshu title must be at most 20 characters")
            if not self.xiaohongshu.body.rstrip().endswith(("?", "？")):
                raise ValueError("The v5 Xiaohongshu body must end with a discussion question")
        screenshot_ids = [item.screenshot_id for item in self.screenshots]
        for post in self.x_post.thread:
            if post.screenshot_id is not None and post.screenshot_id not in screenshot_ids:
                raise ValueError(f"Unknown X thread screenshot: {post.screenshot_id}")
        filenames = [item.filename for item in self.screenshots]
        if len(screenshot_ids) != len(set(screenshot_ids)):
            raise ValueError("Screenshot IDs must be unique")
        if len(filenames) != len(set(filenames)):
            raise ValueError("Screenshot filenames must be unique")
        slide_orders = [item.order for item in self.carousel]
        if len(slide_orders) != len(set(slide_orders)):
            raise ValueError("Carousel slide orders must be unique")
        unknown = {
            item.screenshot_id
            for item in self.carousel
            if item.screenshot_id is not None and item.screenshot_id not in screenshot_ids
        }
        if unknown:
            raise ValueError(f"Unknown screenshot references: {sorted(unknown)}")
        return self


class ClarificationPlan(StrictModel):
    questions: list[str] = Field(min_length=1, max_length=3)

    @field_validator("questions")
    @classmethod
    def clean_questions(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for question in value:
            question = question.strip()[:300]
            if question and question not in cleaned:
                cleaned.append(question)
        if not cleaned:
            raise ValueError("At least one clarification question is required")
        return cleaned[:3]


class ClarificationItem(StrictModel):
    question: str = Field(min_length=5, max_length=300)
    answer: str = Field(min_length=1, max_length=2000)


class ClarificationRound(StrictModel):
    items: list[ClarificationItem] = Field(default_factory=list, max_length=3)


class ComparisonBrief(StrictModel):
    title: str = Field(min_length=8, max_length=160)
    products: list[ProductCandidate] = Field(min_length=2, max_length=6)
    notes: str = Field(min_length=80, max_length=8000)

    @model_validator(mode="after")
    def product_names_are_unique(self) -> "ComparisonBrief":
        names = [item.name.casefold().strip() for item in self.products]
        if len(names) != len(set(names)):
            raise ValueError("Comparison product names must be unique")
        return self


class RunReport(StrictModel):
    run_id: str
    mode: Literal["scheduled", "manual", "compare", "offline-demo"]
    status: Literal["completed", "partial", "failed"]
    candidate_count: int = 0
    selected_count: int = 0
    outputs: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    started_at: datetime = Field(default_factory=utc_now)
    finished_at: datetime | None = None
