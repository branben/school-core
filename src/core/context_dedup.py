#!/usr/bin/env python3
"""context_dedup.py — Deduplicate and rank context snippets.

Removes duplicate content across context sources and ranks remaining
snippets by relevance (length-normalized keyword overlap).
"""

from __future__ import annotations

import re
from typing import Optional


def _normalize(text: str) -> str:
    """Normalize text for dedup comparison."""
    return " ".join(text.lower().split())


def dedup_context_parts(parts: list[str]) -> list[str]:
    """Remove near-duplicate parts from a list of context strings.

    Two parts are considered duplicates if their normalized forms share
    >80% of their words (Jaccard similarity on word sets).
    """
    if not parts:
        return []

    result = []
    seen_word_sets: list[set[str]] = []

    for part in parts:
        words = set(_normalize(part).split())
        if not words:
            continue
        is_dup = False
        for seen in seen_word_sets:
            if not seen:
                continue
            intersection = len(words & seen)
            union = len(words | seen)
            if union > 0 and (intersection / union) > 0.8:
                is_dup = True
                break
        if not is_dup:
            result.append(part)
            seen_word_sets.append(words)

    return result


def rank_by_relevance(parts: list[str], query: str) -> list[str]:
    """Rank context parts by keyword overlap with the query.

    Returns parts sorted by relevance (highest first).
    """
    if not parts or not query:
        return parts

    query_words = set(_normalize(query).split())

    scored = []
    for part in parts:
        part_words = set(_normalize(part).split())
        if not part_words:
            scored.append((0.0, part))
            continue
        overlap = len(query_words & part_words)
        # Normalize by part length to avoid favoring long parts
        score = overlap / (len(part_words) ** 0.5)
        scored.append((score, part))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [part for _, part in scored]


def dedup_and_rank(parts: list[str], query: str = "") -> list[str]:
    """Deduplicate and rank context parts in one pass."""
    deduped = dedup_context_parts(parts)
    if query:
        return rank_by_relevance(deduped, query)
    return deduped