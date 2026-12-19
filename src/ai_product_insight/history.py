"""Editorial history survives unmerged draft branches as well as local reruns."""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .models import ProductCandidate, canonicalize_url


def product_key(candidate: ProductCandidate) -> str:
    parts = urlsplit(str(candidate.url))
    host = (parts.hostname or "").lower().removeprefix("www.")
    # Shared providers must not turn independent applications into one product.
    if host in {"github.com", "huggingface.co", "notion.site"} or host.endswith(".github.io"):
        return host + "/" + parts.path.strip("/").casefold()
    return host


def topic_key(candidate: ProductCandidate) -> str:
    return canonicalize_url(str(candidate.announcement_url or candidate.url))


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True)
    return result.stdout


def _records(read, paths: list[str]) -> list[dict]:
    records = []
    for path in paths:
        if path.startswith("data/topic-history/") and path.endswith(".json"):
            records.append(json.loads(read(path)))
    # Bootstrap drafts created by older versions, which had no explicit ledger.
    for path in paths:
        if not path.endswith("/run-report.json"):
            continue
        report = json.loads(read(path))
        if not report.get("outputs") or report.get("status") not in {"completed", "partial"}:
            continue
        prefix = path.rsplit("/", 1)[0] + "/03-research-"
        for research_path in sorted(p for p in paths if p.startswith(prefix) and p.endswith(".json")):
            research = json.loads(read(research_path))
            candidate = ProductCandidate.model_validate(research["candidate"])
            if (research.get("quality") == "insufficient"
                    or any(e.startswith(f"Insufficient evidence for {candidate.name}") for e in report.get("errors", []))):
                continue
            records.append({"run_id": report["run_id"], "product_key": product_key(candidate),
                            "topic_key": topic_key(candidate), "segment": candidate.market_segment,
                            "generated_at": report["finished_at"]})
            # Scheduled mode has always emitted one article, the first usable research.
            if report.get("mode") == "scheduled":
                break
    return records


def load_history(project_root: Path, runs_dir: Path) -> list[dict]:
    """Read only; git errors fail closed so a broken history cannot publish duplicates."""
    paths = [str(p.relative_to(project_root)) for directory in (project_root / "data/topic-history", runs_dir)
             if directory.is_dir() for p in directory.rglob("*.json") if p.is_relative_to(project_root)]
    records = _records(lambda path: (project_root / path).read_text(encoding="utf-8"), paths)
    if (project_root / ".git").exists():
        refs = _git(project_root, "for-each-ref", "--format=%(refname)",
                    "refs/remotes/origin/insight-draft/", "refs/remotes/origin/main").splitlines()
        for ref in refs:
            paths = _git(project_root, "ls-tree", "-r", "--name-only", ref,
                         "data/topic-history", "data/runs").splitlines()
            records.extend(_records(lambda path: _git(project_root, "show", f"{ref}:{path}"), paths))
    unique = {(r["run_id"], r["product_key"]): r for r in records}
    return sorted(unique.values(), key=lambda r: r["generated_at"])


def filter_history(candidates: list[ProductCandidate], records: list[dict], *, cooldown_days: int,
                   emerging_window: int, now: datetime | None = None) -> tuple[list[ProductCandidate], list[dict]]:
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=cooldown_days)
    recent = [r for r in records if datetime.fromisoformat(r["generated_at"].replace("Z", "+00:00")) >= cutoff]
    covered_products = {r["product_key"] for r in recent}
    covered_topics = {r["topic_key"] for r in records}
    # At least three established articles before the first emerging one, and a
    # rolling maximum of one emerging article in four. Never fill an empty week
    # by relaxing this gate.
    last = records[-(emerging_window - 1):]
    emerging_allowed = len(last) == emerging_window - 1 and all(r["segment"] == "established" for r in last)
    accepted, excluded = [], []
    for candidate in candidates:
        reason = None
        if topic_key(candidate) in covered_topics:
            reason = "topic_already_covered"
        elif product_key(candidate) in covered_products:
            reason = "product_cooldown"
        elif candidate.market_segment == "emerging" and not emerging_allowed:
            reason = "emerging_quota"
        if reason:
            excluded.append({"candidate_id": candidate.candidate_id, "product": candidate.name, "reason": reason})
        else:
            accepted.append(candidate)
    accepted.sort(key=lambda c: c.market_segment != "established")
    return accepted, excluded


def record_coverage(project_root: Path, candidate: ProductCandidate, run_id: str, *, generated_at: str) -> Path:
    path = project_root / "data/topic-history" / f"{run_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"run_id": run_id, "product_key": product_key(candidate),
                               "topic_key": topic_key(candidate), "segment": candidate.market_segment,
                               "generated_at": generated_at}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path
