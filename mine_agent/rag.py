"""Retrieval-Augmented Generation over the emergency-procedure knowledge base.

Markdown procedures in `knowledge/` are chunked by `##` section. Each section
may declare `Applies-to: YELLOW, ORANGE` metadata used as a filter. Retrieval
is TF-IDF + cosine similarity (pure numpy, no external service, works offline in
a mine control room). Every retrieved chunk carries a citation so alert actions
are traceable to an approved procedure rather than invented.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

_STOP = set("""a an the and or of to in on for with by at from is are be as it this that these those
must shall should will can may not no if then than into within per all any each other such only
when where which who whom whose was were has have had do does done its their there""".split())

# Domain synonyms mapped to the vocabulary used in the procedures.
_SYNONYMS = {"sensor": "instrument", "sensors": "instrument", "device": "instrument", "devices": "instrument",
             "gauge": "instrument", "faulty": "fault", "malfunction": "fault", "broken": "fault",
             "offline": "reporting", "silent": "reporting", "alarm": "alert", "evacuating": "evacuate"}

_LEVEL_RE = re.compile(r"^applies-to:\s*(.+)$", re.IGNORECASE | re.MULTILINE)


def _stem(w: str) -> str:
    for suf in ("ations", "ation", "ings", "ing", "ies", "ied", "ed", "es", "s"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[: -len(suf)] + ("y" if suf in ("ies", "ied") else "")
    return w


def tokenize(text: str) -> list[str]:
    words = (_SYNONYMS.get(w, w) for w in re.findall(r"[a-z0-9]+", text.lower()))
    return [_stem(w) for w in words if w not in _STOP and len(w) > 1]


@dataclass
class Chunk:
    chunk_id: str
    doc_id: str
    title: str
    section: str
    text: str
    levels: set[str] = field(default_factory=set)

    @property
    def citation(self) -> str:
        return f"{self.doc_id} §{self.section}"

    def actions(self) -> list[str]:
        """Bulleted / numbered lines are treated as actionable steps."""
        out = []
        for line in self.text.splitlines():
            m = re.match(r"^\s*(?:[-*]|\d+\.)\s+(.*\S)", line)
            if m:
                out.append(m.group(1))
        return out


class ProcedureRetriever:
    def __init__(self, knowledge_dir: str) -> None:
        self.chunks: list[Chunk] = []
        for path in sorted(Path(knowledge_dir).glob("*.md")):
            self._load(path)
        if not self.chunks:
            raise RuntimeError(f"no procedures found in {knowledge_dir}")
        self._build_index()

    def _load(self, path: Path) -> None:
        text = path.read_text(encoding="utf-8")
        title_m = re.search(r"^#\s+(.+)$", text, re.MULTILINE)
        title = title_m.group(1).strip() if title_m else path.stem
        doc_id = path.stem.upper()
        parts = re.split(r"^##\s+", text, flags=re.MULTILINE)
        for i, part in enumerate(parts[1:], start=1):
            section, _, body = part.partition("\n")
            levels = set()
            lm = _LEVEL_RE.search(body)
            if lm:
                levels = {x.strip().upper() for x in lm.group(1).split(",") if x.strip()}
                body = _LEVEL_RE.sub("", body)
            self.chunks.append(Chunk(f"{doc_id}-{i}", doc_id, title, section.strip(), body.strip(), levels))

    def _build_index(self) -> None:
        docs = [tokenize(f"{c.title} {c.section} {c.section} {c.text}") for c in self.chunks]
        vocab = sorted({w for d in docs for w in d})
        self._vocab = {w: i for i, w in enumerate(vocab)}
        df = Counter(w for d in docs for w in set(d))
        n = len(docs)
        self._idf = np.array([math.log((1 + n) / (1 + df[w])) + 1 for w in vocab])
        self._matrix = np.vstack([self._vectorize(d) for d in docs])

    def _vectorize(self, tokens: list[str]) -> np.ndarray:
        v = np.zeros(len(self._vocab))
        for w, c in Counter(tokens).items():
            idx = self._vocab.get(w)
            if idx is not None:
                v[idx] = 1 + math.log(c)
        v *= self._idf
        norm = np.linalg.norm(v)
        return v / norm if norm else v

    def search(self, query: str, *, level: str | None = None, top_k: int = 4, min_score: float = 0.05) -> list[dict]:
        q = self._vectorize(tokenize(query))
        if not q.any():
            return []
        scores = self._matrix @ q
        ranked = []
        for i in np.argsort(-scores):
            c = self.chunks[i]
            s = float(scores[i])
            if level and c.levels and level.upper() not in c.levels:
                continue  # procedure explicitly scoped to other levels
            if level and level.upper() in c.levels:
                s += 0.1  # prefer level-specific procedures
            if s < min_score:
                continue
            ranked.append((s, c))
        ranked.sort(key=lambda x: -x[0])
        return [{"chunk_id": c.chunk_id, "citation": c.citation, "title": c.title, "section": c.section,
                 "score": round(s, 4), "levels": sorted(c.levels), "text": c.text, "actions": c.actions()}
                for s, c in ranked[:top_k]]
