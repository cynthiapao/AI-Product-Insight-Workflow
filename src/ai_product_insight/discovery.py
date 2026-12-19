from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable

from .config import WorkflowConfig
from .models import ProductCandidate, canonicalize_url
from .sources import FetchError, HttpFetcher, fetch_source


AI_TERMS = {
    "ai", "agent", "copilot", "llm", "model", "assistant", "automation",
    "生成式", "人工智能", "智能体", "工作流", "product", "tool", "app",
}


def heuristic_value(candidate: ProductCandidate) -> float:
    text = f"{candidate.name} {candidate.summary}".casefold()
    keyword_hits = sum(1 for term in AI_TERMS if term in text)
    source_bonus = 0.6 if candidate.source in {"Product Hunt", "Hacker News Show"} else 0.25
    manual_bonus = 2.0 if candidate.manual else 0.0
    return min(5.0, 1.2 + keyword_hits * 0.45 + source_bonus + manual_bonus)


def deduplicate(candidates: Iterable[ProductCandidate]) -> list[ProductCandidate]:
    by_url: dict[str, ProductCandidate] = {}
    by_title: set[str] = set()
    for candidate in candidates:
        url = canonicalize_url(str(candidate.announcement_url or candidate.url))
        title = re.sub(r"\W+", "", candidate.name.casefold()) + (url if candidate.announcement_url else "")
        if url in by_url:
            previous = by_url[url]
            # An official RSS entry often arrives before the matching HN search
            # result; preserve its exact discussion identity for research.
            if previous.name.casefold() == candidate.name.casefold() and candidate.hn_story_id:
                previous.hn_story_id = previous.hn_story_id or candidate.hn_story_id
                previous.discussion_points = max(previous.discussion_points, candidate.discussion_points)
                previous.discussion_comments = max(previous.discussion_comments, candidate.discussion_comments)
            continue
        if title in by_title:
            continue
        by_url[url] = candidate
        by_title.add(title)
    return list(by_url.values())


class DiscoveryAgent:
    def __init__(self, config: WorkflowConfig, fetcher: HttpFetcher) -> None:
        self.config = config
        self.fetcher = fetcher

    def discover(self, manual: ProductCandidate | None = None) -> tuple[list[ProductCandidate], list[str]]:
        # A manual run is an explicit editorial choice. Do not silently append
        # unrelated feed candidates, otherwise one requested article can turn
        # into several drafts and make the review PR ambiguous.
        if manual is not None:
            return [manual], []

        candidates: list[ProductCandidate] = []
        errors: list[str] = []
        for source in self.config.sources:
            if not source.enabled:
                continue
            try:
                candidates.extend(fetch_source(source, self.fetcher))
            except (FetchError, ValueError, OSError, ET.ParseError) as exc:
                errors.append(f"{source.name}: {exc}")
        unique = deduplicate(candidates)
        unique.sort(key=lambda c: (
            self.config.prefer_adopted_apps and c.market_segment == "established",
            heuristic_value(c), c.discussion_comments,
        ), reverse=True)
        return unique[: self.config.max_candidates], errors

