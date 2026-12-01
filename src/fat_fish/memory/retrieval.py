"""Bounded recall with separately diagnosable lexical and semantic channels."""

import asyncio
from dataclasses import dataclass
import math
import sqlite3

from fat_fish.memory.erasure import LedgerError
from fat_fish.memory.experience import sensitive_information
from fat_fish.memory.search_text import tokens
from fat_fish.memory.semantic import unit_vector


@dataclass(frozen=True)
class EvidenceHit:
    item_id: int
    revision: int
    digest: str
    body: str
    keyword_score: float
    semantic_score: float | None
    rrf_score: float


@dataclass(frozen=True)
class RecallResult:
    hits: tuple[EvidenceHit, ...]
    keyword_candidates: int
    semantic_candidates: int
    reasons: tuple[str, ...]


def _revision_key(document):
    return document["id"], document["rev"]


def _lexical_score(query, documents):
    """BM25 on the approved candidate set, using the same tokenization as the index."""
    rows = [tokens(doc["body"]) for doc in documents]
    if not rows:
        return {}
    avg = sum(sum(row.values()) for row in rows) / len(rows) or 1
    idf = {term: math.log1p((len(rows) - n + .5) / (n + .5))
           for term in query for n in (sum(term in row for row in rows),)}
    result = {}
    for doc, row in zip(documents, rows):
        if len(query) > 1 and not any(len(term) > 1 and row[term] for term in query):
            result[_revision_key(doc)] = 0.0
            continue
        length = sum(row.values())
        norm = 1.2 * (.25 + .75 * length / avg)
        result[_revision_key(doc)] = sum(idf[term] * row[term] * 2.2 / (row[term] + norm)
                                for term in query if row[term])
    return result


class CognitiveRetrieval:
    def __init__(self, repository, provider=None, *, space=None, semantic_min=0.60):
        self.repository = repository
        self.provider = provider
        self.space = space
        self.semantic_min = semantic_min

    async def recall(self, audience, query: str, now: int, *, deep=False,
                     valid_at=None, known_at=None, valid_window=None, assistant_quotes=False) -> RecallResult:
        sensitive = sensitive_information(query)
        permitted = deep
        historical = valid_at is not None or known_at is not None or valid_window is not None
        temporal = dict(valid_at=valid_at, known_at=known_at, valid_window=valid_window) if historical else {}
        if assistant_quotes:
            temporal["assistant_quotes"] = True
        word_counts = tokens(query[:300]) if not sensitive else {}
        words = tuple(sorted(word_counts, key=lambda term: (-len(term), -word_counts[term], term))[:12])
        if not words:
            return RecallResult((), 0, 0, ("no_query_terms",))
        loop = asyncio.get_running_loop()
        reasons = []
        lexical = ()
        semantic = []
        try:
            async with asyncio.timeout(.22):
                lexical = await asyncio.to_thread(self.repository.lexical_candidates,
                                                  audience, now, words, 48 if permitted else 12,
                                                  **temporal)
        except (TimeoutError, sqlite3.Error, LedgerError):
            reasons.append("lexical_unavailable")
        if assistant_quotes:
            lexical = tuple(row for row in lexical if row["kind"] == "assistant_utterance")
        lexical_scores = _lexical_score(words, lexical)
        if permitted and not (historical or assistant_quotes) and self.provider is not None and self.space:
            deadline = loop.time() + .33
            try:
                async with asyncio.timeout_at(deadline):
                    async with asyncio.timeout(.25):
                        vector = unit_vector(await self.provider.get_embedding(query))
                    semantic = await asyncio.to_thread(
                        self.repository.semantic_candidates, audience, now, self.space, vector
                    )
            except (TimeoutError, OSError, ValueError, sqlite3.Error, LedgerError):
                reasons.append("semantic_unavailable")
        elif permitted and not (historical or assistant_quotes):
            reasons.append("missing_model_space")

        docs = {_revision_key(doc): doc for doc in lexical}
        scores = {_revision_key(doc): similarity for doc, similarity in semantic}
        ranks = {}
        for rank, doc in enumerate(sorted(lexical, key=lambda row: (-lexical_scores[_revision_key(row)],
                                                                    _revision_key(row))), 1):
            identity = _revision_key(doc)
            if lexical_scores[identity] > 0:
                ranks[identity] = 1 / (60 + rank)
        for rank, (doc, similarity) in enumerate(semantic, 1):
            identity = _revision_key(doc)
            if similarity >= self.semantic_min or identity in ranks:
                docs[identity] = doc
                ranks[identity] = ranks.get(identity, 0) + 1 / (60 + rank)
        if not ranks:
            reasons.append("insufficient_evidence")
        count = 6 if permitted else 3
        ordered = sorted(ranks, key=lambda item: (-ranks[item], item))[:count]
        hits = tuple(EvidenceHit(item[0], item[1], docs[item]["content_hash"], docs[item]["body"],
                                 lexical_scores.get(item, 0), scores.get(item), ranks[item])
                     for item in ordered)
        return RecallResult(hits, len(lexical), len(semantic), tuple(reasons))


async def index_pending(repository, provider, clock, *, limit=4, query_budget=.08):
    space = provider.space("cognitive")
    done = 0
    documents = await asyncio.to_thread(repository.pending_embeddings, space, clock(), limit,
                                        query_budget=query_budget)
    for document in documents:
        snapshot = repository.provider_snapshot()
        identity = (document["id"], document["rev"], document["content_hash"])
        current = await asyncio.to_thread(repository.pending_embeddings, space, clock(), 1,
                                          item_ref=identity[:2], query_budget=query_budget)
        if not current or current[0]["content_hash"] != identity[2]:
            continue
        try:
            repository.require_provider_snapshot(snapshot)
        except PermissionError:
            continue
        vector = await provider.get_embedding(document["body"])
        if await asyncio.to_thread(repository.store_embedding, *identity, space, vector, clock()):
            done += 1
    return done
