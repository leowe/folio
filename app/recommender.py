"""Article recommendation engine tailored to available reading time."""

from __future__ import annotations

import random
import time
from typing import Any

from .db import Database


def _human_age(saved_at: int, now: int) -> str:
    days = max(0, (now - saved_at) // 86400)
    if days == 0:
        return "Saved today"
    if days == 1:
        return "Saved yesterday"
    if days < 14:
        return f"Saved {days} days ago"
    weeks = days // 7
    if weeks < 8:
        return f"Saved {weeks} weeks ago"
    months = days // 30
    if months < 18:
        return f"Saved {months} month{'s' if months != 1 else ''} ago"
    years = days // 365
    return f"Saved {years} year{'s' if years != 1 else ''} ago"


def _score_candidate(
    article: dict[str, Any],
    target_minutes: float | None,
    now: int,
    rng: random.Random,
) -> tuple[float, bool]:
    """Score an unread article; returns (score, exact_time_fit)."""
    minutes = article.get("reading_minutes")
    saved_at = int(article.get("saved_at") or now)
    progress = float(article.get("progress") or 0.0)
    last_rec = int(article.get("last_recommended_at") or 0)

    age_days = max(0.0, (now - saved_at) / 86400.0)
    # Mildly reward older backlog items so forgotten saves surface, capped at +18
    age_bonus = min(18.0, (age_days ** 0.5) * 1.4)
    # Reward articles you already started
    progress_bonus = 14.0 if 0.05 <= progress < 0.95 else 0.0
    # Penalize items recommended very recently
    recency_penalty = 25.0 if (now - last_rec) < 3600 * 6 else 0.0
    jitter = rng.uniform(0.0, 8.0)

    if target_minutes is None:
        # "Just pick one": slightly prefer approachable reads (4-18 min) while keeping variety
        if minutes is None:
            length_score = 4.0
        elif 4 <= minutes <= 18:
            length_score = 12.0
        else:
            length_score = 7.0
        return length_score + age_bonus + progress_bonus + jitter - recency_penalty, True

    # Time-constrained selection
    if minutes is None:
        # Unknown length is a fallback candidate
        return 2.0 + age_bonus * 0.5 + jitter - recency_penalty, False

    if minutes <= target_minutes + 1.0:
        # Ideal fit: utilizes a good portion of the user's window without going over
        utilization = minutes / max(target_minutes, 1.0)
        fit_score = 35.0 + utilization * 20.0
        return fit_score + age_bonus + progress_bonus + jitter - recency_penalty, True

    # Over budget: penalize smoothly by how much it exceeds target_minutes
    over_by = minutes - target_minutes
    penalty = over_by * 2.5
    return max(-50.0, 15.0 - penalty) + age_bonus * 0.3 + jitter - recency_penalty, False


def pick_recommendation(
    db: Database,
    target_minutes: float | None = None,
    exclude_ids: set[int] | None = None,
    seed: int | None = None,
) -> dict[str, Any] | None:
    """Pick the single best unread article for the user's time budget."""
    candidates = db.list_articles(status="unread", limit=500)
    if not candidates:
        return None

    excluded = exclude_ids or set()
    pool = [a for a in candidates if a["id"] not in excluded]
    if not pool:
        # If user skipped through everything, allow recycling except the single most recent
        pool = candidates

    now = int(time.time())
    rng = random.Random(seed)

    scored: list[tuple[float, bool, dict[str, Any]]] = []
    for article in pool:
        score, exact_fit = _score_candidate(article, target_minutes, now, rng)
        scored.append((score, exact_fit, article))

    scored.sort(key=lambda item: item[0], reverse=True)
    _, exact_fit, chosen = scored[0]

    reason_parts: list[str] = []
    est = chosen.get("reading_minutes")
    if target_minutes is not None:
        if exact_fit and est is not None:
            reason_parts.append(f"Fits your {int(target_minutes)} min window")
        elif est is not None:
            reason_parts.append(f"Closest fit (~{int(round(est))} min)")
        else:
            reason_parts.append("Length not yet estimated")
    else:
        if est is not None:
            reason_parts.append(f"~{max(1, int(round(est)))} min read")
        else:
            reason_parts.append("Picked from your backlog")

    if float(chosen.get("progress") or 0.0) >= 0.05:
        pct = int(round(float(chosen["progress"]) * 100))
        reason_parts.append(f"{pct}% read")
    else:
        reason_parts.append(_human_age(int(chosen.get("saved_at") or now), now))

    db.mark_recommended(chosen["id"])
    result = dict(chosen)
    result["recommendation_reason"] = " · ".join(reason_parts)
    result["exact_time_fit"] = exact_fit
    result["alternatives_count"] = max(0, len(candidates) - 1)
    return result
