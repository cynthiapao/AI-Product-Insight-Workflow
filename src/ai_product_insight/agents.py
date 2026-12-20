from __future__ import annotations

import json
import re
from dataclasses import dataclass

from pydantic import ValidationError

from .application_scope import is_clear_non_application
from .config import WorkflowConfig
from .editorial import EditorialContext
from .llm import JsonLLM, LLMError
from .models import (
    ArticleContent,
    EditorialAngle,
    ArticleDraft,
    CandidateSelection,
    ClarificationPlan,
    ClarificationRound,
    ComparisonBrief,
    EvidenceItem,
    EvidenceQuality,
    ProductCandidate,
    ProductInsight,
    ResearchAnalysis,
    ResearchPack,
    SocialBundle,
    x_preflight_length,
    canonicalize_url,
)
from .prompts import (
    ANALYST_SYSTEM,
    ANGLE_SYSTEM,
    CLARIFIER_SYSTEM,
    COMPARE_ANALYST_SYSTEM,
    COMPARE_EDITOR_SYSTEM,
    EDITOR_SYSTEM,
    RESEARCH_SYSTEM,
    USAGE_RECHECK_SYSTEM,
    SCOUT_SYSTEM,
    SOCIAL_SYSTEM,
)
from .research import collect_research_evidence, has_required_evidence_mix, missing_evidence_requirements
from .sources import HttpFetcher
from .quality_review import QualityReviewer


SCORE_FIELDS = ("relevance", "novelty", "product_depth", "evidence", "total", "reason")
ARTICLE_TEXT_LIMITS = {
    "title": 80,
    "summary": 90,
    "opening": 500,
    "core_experience": 1000,
    "why_it_works": 1000,
    "boundaries": 800,
    "personal_judgment": 900,
    "product_takeaway": 300,
}


def _json(value: object) -> str:
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    return json.dumps(value, ensure_ascii=False)


def _truncate_text(value: str, max_length: int) -> str:
    value = value.strip()
    if len(value) <= max_length:
        return value
    clipped = value[:max_length].rstrip()
    sentence_end = max(clipped.rfind(mark) for mark in ("。", "！", "？", ".", "!", "?")) + 1
    if sentence_end >= int(max_length * 0.6):
        return clipped[:sentence_end].rstrip()
    return clipped


def _fit_x_text(value: str, prefix: str = "") -> str:
    """Shorten generated X copy without cutting through a word when possible."""

    value = value.strip()
    if x_preflight_length(f"{prefix}{value}") <= 280:
        return value

    suffix = "…"
    low, high = 20, len(value)
    while low < high:
        middle = (low + high + 1) // 2
        if x_preflight_length(f"{prefix}{value[:middle].rstrip()}{suffix}") <= 280:
            low = middle
        else:
            high = middle - 1
    clipped = value[:low].rstrip()

    sentence_end = max(clipped.rfind(mark) for mark in (".", "!", "?")) + 1
    if sentence_end >= max(20, int(len(clipped) * 0.58)):
        return clipped[:sentence_end].rstrip()

    word_end = max(clipped.rfind(" "), clipped.rfind("\n"))
    if word_end >= 20:
        clipped = clipped[:word_end].rstrip(" ,;:-")
    return f"{clipped}{suffix}"


def normalize_scout_response(raw: dict[str, object]) -> dict[str, object]:
    """Accept the two common score layouts while keeping strict downstream models.

    DeepSeek JSON mode guarantees valid JSON, but it does not guarantee that the
    generated object follows our nested Pydantic schema. In live runs it may put
    score fields beside ``candidate_id`` instead of inside ``score``.
    """
    normalized = dict(raw)
    normalized_assessments: list[dict[str, object]] = []
    assessments = raw.get("assessments", [])
    if not isinstance(assessments, list):
        return normalized

    for assessment in assessments:
        if not isinstance(assessment, dict):
            normalized_assessments.append(assessment)
            continue
        item = dict(assessment)
        score = item.get("score")
        if not isinstance(score, dict):
            score = {field: item.pop(field) for field in SCORE_FIELDS if field in item}
        else:
            score = dict(score)
        score.setdefault("reason", "模型未返回评分说明，已按各维度分数完成结构兼容。")
        item.setdefault("application_fit", False)
        item.setdefault("application_category", "non_application")
        item["score"] = score
        normalized_assessments.append(item)

    normalized["assessments"] = normalized_assessments
    return normalized


def normalize_research_response(raw: dict[str, object]) -> dict[str, object]:
    """Accept DeepSeek's observed alias for the evidence-quality field.

    The strict model intentionally keeps ``quality`` as the single downstream
    field name. Live model output has also used ``evidence_quality``; normalize
    that boundary variation before Pydantic validation.
    """
    normalized = dict(raw)
    evidence_quality = normalized.pop("evidence_quality", None)
    if "quality" not in normalized and evidence_quality is not None:
        normalized["quality"] = evidence_quality

    for field, max_items in (("verified_facts", 12), ("open_questions", 8), ("adoption_evidence_urls", 5), ("update_evidence_urls", 5)):
        items = normalized.get(field)
        if isinstance(items, list):
            normalized[field] = items[:max_items]
    return normalized


def normalize_insight_response(raw: dict[str, object], max_patterns: int = 2) -> dict[str, object]:
    """Normalize the alternate insight layout observed in live DeepSeek output."""
    normalized = dict(raw)

    explanation = normalized.pop("explanation", None)
    judgment = normalized.pop("judgment", None)
    takeaways = normalized.pop("actionable_takeaways", None)

    if "one_line" not in normalized:
        summary_source = normalized.get("core_mechanism") or explanation
        if isinstance(summary_source, str):
            normalized["one_line"] = summary_source.strip()[:180].rstrip()
    if "why_it_works" not in normalized and isinstance(explanation, str):
        normalized["why_it_works"] = explanation
    if "personal_judgment" not in normalized and isinstance(judgment, str):
        normalized["personal_judgment"] = judgment

    limitations = normalized.get("limitations")
    if isinstance(limitations, str):
        normalized["limitations"] = [limitations]
    elif isinstance(limitations, list) and len(limitations) > 4 and all(isinstance(item, str) for item in limitations):
        # Preserve every caveat rather than deleting evidence to satisfy a count limit.
        normalized["limitations"] = limitations[:3] + ["；".join(limitations[3:])]

    if "patterns" not in normalized and isinstance(takeaways, list):
        patterns: list[dict[str, str]] = []
        for index, takeaway in enumerate(takeaways[:max_patterns], start=1):
            if isinstance(takeaway, str):
                patterns.append(
                    {
                        "name": f"方法 {index}",
                        "principle": takeaway,
                        "applies_when": "适用于需要将这条方法迁移到相似产品设计中的场景。",
                    }
                )
            elif isinstance(takeaway, dict):
                patterns.append(dict(takeaway))
        normalized["patterns"] = patterns

    patterns = normalized.get("patterns")
    if isinstance(patterns, list):
        normalized["patterns"] = patterns[:max_patterns]

    return normalized


def normalize_editor_response(raw: dict[str, object]) -> dict[str, object]:
    """Keep variable-length editor lists within the published article schema."""
    normalized = dict(raw)

    for field, max_length in ARTICLE_TEXT_LIMITS.items():
        value = normalized.get(field)
        if isinstance(value, str):
            if field == "summary":
                value = " ".join(value.split())
            normalized[field] = _truncate_text(value, max_length)

    tags = normalized.get("tags")
    if isinstance(tags, str):
        normalized["tags"] = [tags]
    elif isinstance(tags, list):
        unique_tags: list[object] = []
        for tag in tags:
            if tag not in unique_tags:
                unique_tags.append(tag)
        normalized["tags"] = unique_tags[:4]

    methods = normalized.get("transferable_methods")
    if isinstance(methods, list):
        normalized_methods: list[object] = []
        for method in methods[:4]:
            if not isinstance(method, dict):
                normalized_methods.append(method)
                continue
            item = dict(method)
            for field, max_length in (("name", 80), ("principle", 500), ("applies_when", 300)):
                value = item.get(field)
                if isinstance(value, str):
                    item[field] = _truncate_text(value, max_length)
            normalized_methods.append(item)
        normalized["transferable_methods"] = normalized_methods

    return normalized


def normalize_clarification_response(raw: dict[str, object]) -> dict[str, object]:
    normalized = dict(raw)
    questions = normalized.get("questions")
    if isinstance(questions, str):
        normalized["questions"] = [questions]
    elif isinstance(questions, list):
        cleaned: list[str] = []
        for item in questions:
            if isinstance(item, str):
                question = item
            elif isinstance(item, dict):
                question = str(item.get("question", ""))
            else:
                continue
            question = question.strip()
            if question and question not in cleaned:
                cleaned.append(question)
        normalized["questions"] = cleaned[:3]
    return normalized


def _fit_xiaohongshu_title(value: str, max_length: int = 20) -> str:
    """Shorten at a complete clause before falling back to hard clipping."""
    title = " ".join(value.split()).strip()
    if len(title) <= max_length:
        return title
    for separator in ("，", "：", "；", "—", "。", ":", " - "):
        clause = title.split(separator, 1)[0].strip()
        if 6 <= len(clause) <= max_length:
            return clause
    return title[:max_length].rstrip("，：；—。,.!?！？ ")


def _expand_carousel(slides: list[object], normalized: dict[str, object]) -> list[object]:
    """Keep v5 deep-insight carousels at the default six-page minimum."""
    if len(slides) >= 6:
        return slides[:8]

    closing: object | None = None
    body_slides = list(slides)
    if body_slides and isinstance(body_slides[-1], dict) and body_slides[-1].get("kind") == "closing":
        closing = body_slides.pop()

    xhs = normalized.get("xiaohongshu")
    paragraphs: list[str] = []
    if isinstance(xhs, dict) and isinstance(xhs.get("body"), str):
        paragraphs = [
            " ".join(part.split())[:240]
            for part in re.split(r"\n\s*\n", str(xhs["body"]))
            if 40 <= len(" ".join(part.split())) <= 300 and not part.rstrip().endswith(("?", "？"))
        ]
    takeaway = str(normalized.get("key_takeaway", "")).strip()[:240]
    candidates = paragraphs[1:] + paragraphs[:1] + ([takeaway] if takeaway else [])
    titles = ("体验发生了什么", "真正的摩擦在哪里", "为什么值得关注", "产品启示")
    used_bodies = {
        str(item.get("body", "")).strip() for item in body_slides if isinstance(item, dict)
    }
    candidate_index = 0
    while len(body_slides) + (1 if closing is not None else 0) < 6:
        body = ""
        while candidate_index < len(candidates):
            proposed = candidates[candidate_index]
            candidate_index += 1
            if proposed and proposed not in used_bodies:
                body = proposed
                break
        if not body:
            body = takeaway or "这一页用于补充说明体验变化、实际摩擦与最终产品判断之间的关系。"
        used_bodies.add(body)
        body_slides.append({
            "order": 0,
            "kind": "insight",
            "title": titles[min(len(body_slides), len(titles) - 1)],
            "body": body,
            "comparison_rows": [],
            "screenshot_id": None,
        })
    if closing is not None:
        body_slides.append(closing)
    for index, slide in enumerate(body_slides, 1):
        if isinstance(slide, dict):
            slide["order"] = index
    return body_slides[:8]


def normalize_social_response(raw: dict[str, object], article_slug: str) -> dict[str, object]:
    """Keep common model variation inside the strict social publishing contract."""
    normalized = dict(raw)
    normalized["social_standard"] = "v5"
    normalized.setdefault("content_track", "deep_insight")
    normalized["article_slug"] = article_slug

    x_post = normalized.get("x_post")
    if isinstance(x_post, str):
        x_post = {
            "text": x_post,
            "headline": "One product insight",
            "image_recommended": True,
            "image_brief": "Use the primary real screenshot as evidence for the post.",
            "alt_text": "A real product screenshot related to the product insight.",
        }
    if isinstance(x_post, dict):
        x_item = dict(x_post)
        thread = x_item.get("thread")
        if isinstance(thread, list):
            total = len(thread)
            normalized_thread: list[object] = []
            for index, post in enumerate(thread, 1):
                if not isinstance(post, dict):
                    normalized_thread.append(post)
                    continue
                post_item = dict(post)
                post_text = post_item.get("text")
                if isinstance(post_text, str):
                    post_item["text"] = _fit_x_text(post_text, prefix=f"{index}/{total}\n")
                normalized_thread.append(post_item)
            x_item["thread"] = normalized_thread
            if normalized_thread and isinstance(normalized_thread[0], dict):
                lead_text = normalized_thread[0].get("text")
                if isinstance(lead_text, str):
                    x_item["text"] = lead_text

        # DeepSeek can correctly identify an official account while forgetting
        # to place its handle in the copy. Keep the relationship-chain rule
        # reliable by adding any missing handles to the lead post before final
        # length fitting. Prefixing preserves the handle even when long copy is
        # shortened to X's conservative 280-character budget.
        official_mentions = x_item.get("official_mentions")
        if isinstance(official_mentions, list):
            handles = [
                str(item.get("handle", "")).strip()
                for item in official_mentions
                if isinstance(item, dict) and str(item.get("handle", "")).strip()
            ]
            thread = x_item.get("thread")
            content_parts = [str(x_item.get("text", ""))]
            if isinstance(thread, list):
                content_parts.extend(
                    str(item.get("text", "")) for item in thread if isinstance(item, dict)
                )
            content = "\n".join(content_parts).casefold()
            missing_handles = [handle for handle in handles if handle.casefold() not in content]
            if missing_handles:
                mention_line = f"With {', '.join(missing_handles)}:"
                if isinstance(thread, list) and thread and isinstance(thread[0], dict):
                    lead = dict(thread[0])
                    lead["text"] = _fit_x_text(
                        f"{mention_line}\n\n{str(lead.get('text', '')).strip()}",
                        prefix=f"1/{len(thread)}\n",
                    )
                    thread[0] = lead
                    x_item["thread"] = thread
                    x_item["text"] = lead["text"]
                else:
                    x_item["text"] = _fit_x_text(
                        f"{mention_line}\n\n{str(x_item.get('text', '')).strip()}"
                    )
        text = x_item.get("text")
        if isinstance(text, str):
            x_item["text"] = _fit_x_text(text)
        normalized["x_post"] = x_item

    xiaohongshu = normalized.get("xiaohongshu")
    if isinstance(xiaohongshu, dict):
        xhs_item = dict(xiaohongshu)
        title = xhs_item.get("title")
        if isinstance(title, str):
            xhs_item["title"] = _fit_xiaohongshu_title(title)
        body = xhs_item.get("body")
        if isinstance(body, str):
            body = body.strip()
            if not body.endswith(("?", "？")):
                question = "\n\n你更认同哪一种判断？"
                body = f"{body[:2200-len(question)].rstrip()}{question}"
            xhs_item["body"] = body[:2200]
        hashtags = xhs_item.get("hashtags")
        if isinstance(hashtags, str):
            xhs_item["hashtags"] = [item for item in hashtags.replace("#", " ").split() if item][:8]
        elif isinstance(hashtags, list):
            xhs_item["hashtags"] = hashtags[:8]
        normalized["xiaohongshu"] = xhs_item

    carousel = normalized.get("carousel")
    if isinstance(carousel, list):
        normalized_carousel: list[object] = []
        for slide in carousel[:8]:
            if not isinstance(slide, dict):
                normalized_carousel.append(slide)
                continue
            item = dict(slide)
            if isinstance(item.get("title"), str):
                item["title"] = item["title"].strip()[:60]
            if isinstance(item.get("body"), str):
                item["body"] = item["body"].strip()[:240]
            normalized_carousel.append(item)
        normalized["carousel"] = _expand_carousel(normalized_carousel, normalized)
    screenshots = normalized.get("screenshots")
    if isinstance(screenshots, list):
        normalized_screenshots: list[object] = []
        for screenshot in screenshots[:6]:
            if not isinstance(screenshot, dict):
                normalized_screenshots.append(screenshot)
                continue
            item = dict(screenshot)
            used_for = item.get("used_for")
            if isinstance(used_for, str):
                used_for = [used_for]
            if isinstance(used_for, list):
                platforms: list[str] = []
                for platform in used_for:
                    # DeepSeek sometimes describes a Xiaohongshu carousel by
                    # its format rather than by the strict platform name.
                    normalized_platform = "xiaohongshu" if platform == "carousel" else platform
                    if normalized_platform in {"x", "xiaohongshu"} and normalized_platform not in platforms:
                        platforms.append(normalized_platform)
                item["used_for"] = platforms
            normalized_screenshots.append(item)
        normalized["screenshots"] = normalized_screenshots
    return normalized


class ScoutAgent:
    def __init__(self, llm: JsonLLM, config: WorkflowConfig) -> None:
        self.llm = llm
        self.config = config

    def select(self, candidates: list[ProductCandidate]) -> list[ProductCandidate]:
        if not candidates:
            return []
        scoped_candidates = candidates
        if self.config.application_product_only:
            scoped_candidates = [item for item in candidates if not is_clear_non_application(item)]
        if not scoped_candidates:
            return []
        candidate_window = self.config.max_candidates
        payload = {
            "candidates": [item.model_dump(mode="json") for item in scoped_candidates[:candidate_window]],
            "max_selected": self.config.select_count,
            "selection_policy": {
                "application_product_only": self.config.application_product_only,
                "allowed_categories": self.config.application_categories,
                "prefer_adopted_apps": self.config.prefer_adopted_apps,
            },
        }
        raw_selection = self.llm.generate_json(SCOUT_SYSTEM, _json(payload))
        selection = CandidateSelection.model_validate(normalize_scout_response(raw_selection))
        if not selection.selected_ids:
            return []
        scores = {item.candidate_id: item.score for item in selection.assessments}
        application_fit = {item.candidate_id: item.application_fit for item in selection.assessments}
        for candidate in candidates:
            if candidate.candidate_id in scores:
                candidate.score = scores[candidate.candidate_id]
        eligible = [
            item
            for item in scoped_candidates
            if item.score
            and item.score.total >= self.config.min_score
            and (not self.config.application_product_only or application_fit.get(item.candidate_id, False))
        ]
        eligible.sort(key=lambda item: item.score.total if item.score else 0, reverse=True)

        selected_order = {candidate_id: index for index, candidate_id in enumerate(selection.selected_ids)}
        primary = [item for item in eligible if item.candidate_id in selected_order]
        primary.sort(key=lambda item: selected_order[item.candidate_id])
        fallbacks = [item for item in eligible if item.candidate_id not in selected_order]
        research_limit = max(self.config.select_count, self.config.research_candidate_limit)
        ordered = primary + fallbacks
        if self.config.prefer_adopted_apps:
            ordered.sort(key=lambda c: c.market_segment != "established")
            emerging = [c for c in ordered if c.market_segment == "emerging"]
            if emerging and len(ordered) > research_limit:
                return ordered[:research_limit - 1] + emerging[:1]
        return ordered[:research_limit]


class ResearchAgent:
    def __init__(self, llm: JsonLLM, fetcher: HttpFetcher, config: WorkflowConfig) -> None:
        self.llm = llm
        self.fetcher = fetcher
        self.config = config

    def research(
        self,
        candidate: ProductCandidate,
        seed_evidence: list[EvidenceItem] | None = None,
        min_evidence_items: int | None = None,
        require_evidence_mix: bool = False,
    ) -> ResearchPack:
        evidence = list(seed_evidence or [])
        collection_errors: list[str] = []
        if not evidence:
            collection = collect_research_evidence(candidate, self.fetcher)
            evidence.extend(collection.items)
            collection_errors.extend(collection.errors)
        required_evidence = self.config.min_evidence_items if min_evidence_items is None else min_evidence_items
        if len(evidence) < required_evidence:
            questions = [f"requires at least {required_evidence} evidence items; collected {len(evidence)}"]
            questions.extend(collection_errors[:3])
            return ResearchPack(
                candidate=candidate,
                evidence=evidence,
                open_questions=questions,
                collection_diagnostics=collection_errors[:20],
                quality=EvidenceQuality.insufficient,
            )
        if require_evidence_mix and not has_required_evidence_mix(evidence):
            questions = missing_evidence_requirements(evidence)
            questions.extend(collection_errors[:3])
            return ResearchPack(
                candidate=candidate,
                evidence=evidence,
                open_questions=questions,
                collection_diagnostics=collection_errors[:20],
                quality=EvidenceQuality.insufficient,
            )
        payload = {
            "candidate": candidate.model_dump(mode="json"),
            "evidence": [item.model_dump(mode="json") for item in evidence],
        }
        raw_analysis = self.llm.generate_json(RESEARCH_SYSTEM, _json(payload))
        analysis = ResearchAnalysis.model_validate(normalize_research_response(raw_analysis))
        if require_evidence_mix and self.config.prefer_adopted_apps:
            official = {str(item.url) for item in evidence if item.source_type in {"official", "release"}}
            independent = {str(item.url) for item in evidence if item.source_type in {"community", "report"}}
            adoption = {str(url) for url in analysis.adoption_evidence_urls}
            updates = {str(url) for url in analysis.update_evidence_urls}
            cites_current_announcement = not candidate.announcement_url or any(
                canonicalize_url(url) == canonicalize_url(str(candidate.announcement_url)) for url in updates
            )
            valid_update = bool(updates) and updates <= official and cites_current_announcement
            if candidate.market_segment == "established" and valid_update and not adoption and analysis.verified_facts:
                # Recheck omitted firsthand evidence once, requiring a verbatim source quote.
                try:
                    retry = self.llm.generate_json(USAGE_RECHECK_SYSTEM, _json({**payload,
                        "initial_analysis": analysis.model_dump(mode="json")}))
                    quote = retry.pop("adoption_quote", "")
                    revised = ResearchAnalysis.model_validate(normalize_research_response(retry))
                    revised_urls = {str(url) for url in revised.adoption_evidence_urls}
                    if (len(revised_urls) == 1 and revised_urls <= independent
                            and isinstance(quote, str) and len(quote.strip()) >= 20
                            and any(str(item.url) in revised_urls and quote in item.excerpt for item in evidence)
                            and revised.verified_facts and revised.quality != EvidenceQuality.insufficient
                            and {str(url) for url in revised.update_evidence_urls} == updates):
                        analysis = revised
                        adoption = revised_urls
                        collection_errors.append(f"independent usage evidence confirmed on recheck: {next(iter(revised_urls))}")
                except (LLMError, ValidationError) as exc:
                    collection_errors.append(f"independent usage evidence recheck failed: {exc}")
            if not adoption or not adoption <= independent:
                analysis.quality = EvidenceQuality.insufficient
                analysis.open_questions = ["missing cited independent evidence of real product usage"] + analysis.open_questions[:7]
            if candidate.market_segment == "established" and not valid_update:
                analysis.quality = EvidenceQuality.insufficient
                analysis.open_questions = ["missing cited official evidence of a material application update"] + analysis.open_questions[:7]
        return ResearchPack(candidate=candidate, evidence=evidence,
                            collection_diagnostics=collection_errors[:20], **analysis.model_dump())


class InsightAgent:
    def __init__(self, llm: JsonLLM, editorial_context: EditorialContext | None = None) -> None:
        self.llm = llm
        self.editorial_context = editorial_context

    def analyze(self, research: ResearchPack) -> ProductInsight:
        system_prompt = ANALYST_SYSTEM
        if self.editorial_context:
            system_prompt += self.editorial_context.analyst_prompt_suffix()
        payload = research.model_dump(mode="json")
        payload["author_notes"] = research.candidate.author_notes or (
            research.candidate.summary if research.candidate.manual else ""
        )
        angle = EditorialAngle.model_validate(self.llm.generate_json(ANGLE_SYSTEM, _json(payload)))
        sources = {canonicalize_url(str(e.url)): e.source_type for e in research.evidence}
        cited = {canonicalize_url(str(url)) for url in angle.evidence_urls}
        if not cited <= sources.keys() or not any(sources[url] not in {"feed", "manual"} for url in cited):
            raise ValueError("选题主线必须引用已抓取的实质证据")
        payload["editorial_angle"] = angle.model_dump(mode="json")
        raw_insight = self.llm.generate_json(system_prompt, _json(payload))
        insight = ProductInsight.model_validate(normalize_insight_response(raw_insight, max_patterns=2))
        insight.editorial_angle = angle
        return insight

    def clarifying_questions(self, brief: ComparisonBrief, research: list[ResearchPack]) -> ClarificationPlan:
        payload = {
            "topic": brief.title,
            "personal_notes": brief.notes,
            "products": [item.model_dump(mode="json") for item in research],
        }
        raw_plan = self.llm.generate_json(CLARIFIER_SYSTEM, _json(payload))
        return ClarificationPlan.model_validate(normalize_clarification_response(raw_plan))

    def compare(
        self,
        brief: ComparisonBrief,
        research: list[ResearchPack],
        clarification: ClarificationRound | None = None,
    ) -> ProductInsight:
        payload = {
            "topic": brief.title,
            "personal_notes": brief.notes,
            "comparison_subjects": [item.model_dump(mode="json") for item in brief.products],
            "products": [item.model_dump(mode="json") for item in research],
            "clarification": (clarification or ClarificationRound()).model_dump(mode="json"),
        }
        system_prompt = COMPARE_ANALYST_SYSTEM
        if self.editorial_context:
            system_prompt += self.editorial_context.analyst_prompt_suffix()
        raw_insight = self.llm.generate_json(system_prompt, _json(payload))
        return ProductInsight.model_validate(normalize_insight_response(raw_insight, max_patterns=4))


class EditorAgent:
    def __init__(self, llm: JsonLLM, editorial_context: EditorialContext | None = None) -> None:
        self.llm = llm
        self.editorial_context = editorial_context

    def draft(self, research: ResearchPack, insight: ProductInsight) -> ArticleDraft:
        payload = {
            "candidate": research.candidate.model_dump(mode="json"),
            "verified_facts": research.verified_facts,
            "open_questions": research.open_questions,
            "insight": insight.model_dump(mode="json"),
            "author_notes": research.candidate.author_notes or (research.candidate.summary if research.candidate.manual else ""),
            "evidence": [e.model_dump(mode="json") for e in research.evidence],
        }
        system_prompt = EDITOR_SYSTEM
        if self.editorial_context:
            system_prompt += self.editorial_context.editor_prompt_suffix()
        raw_content = self.llm.generate_json(system_prompt, _json(payload))
        content = ArticleContent.model_validate(normalize_editor_response(raw_content))
        return ArticleDraft(**content.model_dump(), sources=research.evidence, author_notes=payload["author_notes"], review_status="draft")

    def draft_comparison(
        self,
        brief: ComparisonBrief,
        research: list[ResearchPack],
        insight: ProductInsight,
        clarification: ClarificationRound | None = None,
    ) -> ArticleDraft:
        payload = {
            "topic": brief.title,
            "personal_notes": brief.notes,
            "comparison_subjects": [item.model_dump(mode="json") for item in brief.products],
            "products": [item.model_dump(mode="json") for item in research],
            "insight": insight.model_dump(mode="json"),
            "clarification": (clarification or ClarificationRound()).model_dump(mode="json"),
        }
        system_prompt = COMPARE_EDITOR_SYSTEM
        if self.editorial_context:
            system_prompt += self.editorial_context.editor_prompt_suffix()
        raw_content = self.llm.generate_json(system_prompt, _json(payload))
        content = ArticleContent.model_validate(normalize_editor_response(raw_content))
        sources: list[EvidenceItem] = []
        seen_urls: set[str] = set()
        for item in research:
            for source in item.evidence:
                url = str(source.url)
                if url not in seen_urls:
                    seen_urls.add(url)
                    sources.append(source)
        return ArticleDraft(**content.model_dump(), sources=sources, review_status="draft")


class SocialRepurposeAgent:
    def __init__(
        self,
        llm: JsonLLM,
        editorial_context: EditorialContext | None = None,
        *,
        x_format: str = "thread",
        content_track: str = "deep_insight",
    ) -> None:
        if x_format not in {"thread", "single"}:
            raise ValueError("x_format must be thread or single")
        if content_track not in {"deep_insight", "standalone_engagement"}:
            raise ValueError("content_track must be deep_insight or standalone_engagement")
        self.llm = llm
        self.editorial_context = editorial_context
        self.x_format = x_format
        self.content_track = content_track

    def draft(self, article: ArticleDraft) -> SocialBundle:
        payload = {
            "article": article.model_dump(mode="json"),
            "platform_requirements": {
                "x_language": "English",
                "x_format": self.x_format,
                "x_posts": "3-8",
                "x_max_characters": 280,
                "xiaohongshu_language": "Chinese",
                "xiaohongshu_characters": "300-500",
                "carousel_pages": "6-8",
                "content_track": self.content_track,
                "visual_source": "real screenshots supplied by the author",
            },
        }
        system_prompt = SOCIAL_SYSTEM
        if self.editorial_context:
            system_prompt += self.editorial_context.social_prompt_suffix()
        raw_social = self.llm.generate_json(system_prompt, _json(payload))
        bundle = SocialBundle.model_validate(normalize_social_response(raw_social, article.slug))
        if bundle.x_post.format != self.x_format:
            raise ValueError(f"X draft format must be {self.x_format}")
        if self.x_format == "thread" and not bundle.x_post.thread:
            raise ValueError("New X drafts must contain a 3-8 post thread")
        if bundle.content_track != self.content_track:
            raise ValueError(f"Social content track must be {self.content_track}")
        return bundle


@dataclass
class AgentCrew:
    scout: ScoutAgent
    researcher: ResearchAgent
    analyst: InsightAgent
    editor: EditorAgent
    social: SocialRepurposeAgent | None = None
    reviewer: QualityReviewer | None = None
