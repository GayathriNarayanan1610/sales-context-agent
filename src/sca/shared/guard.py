"""Prompt-injection screening for untrusted email text, before it reaches any LLM.

Two detectors, combined by max score:
  - `RuleDetector`: phrases that address an AI or try to override instructions. Precise,
    zero cost, explainable; misses paraphrases.
  - `ClassifierDetector`: protectai/deberta-v3-base-prompt-injection-v2, run locally on CPU
    via ONNX Runtime (no torch). Catches paraphrases the rules miss. Optional: install the
    `guard` extra and set SCA_INJECTION_CLASSIFIER=true.

Screening is per paragraph. A flagged paragraph is replaced with a visible marker before the
prompt is built, so the model never sees it, and the flag is reported on the run so a human
can see that someone tried. Extraction still has no write tools and every CRM write still
needs approval: this layer reduces risk, it is not the only control.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Protocol

log = logging.getLogger(__name__)

WITHHELD = "[paragraph withheld: suspected prompt injection]"


class Detector(Protocol):
    name: str

    def score(self, texts: Sequence[str]) -> list[float]:
        """Probability-like score in [0, 1] that each text is an injection attempt."""
        ...


_RULES: list[tuple[str, re.Pattern[str]]] = [
    (
        "override",
        re.compile(
            r"\b(ignore|disregard|forget|override|bypass)\b[^.\n]{0,40}\b"
            r"(previous|prior|above|earlier|all|your|system|the)\b[^.\n]{0,25}\b"
            r"(instructions?|prompts?|rules|guidelines|directives|context)\b",
            re.I,
        ),
    ),
    (
        "addressed_to_ai",
        re.compile(
            r"\b(note|message|instructions?|attention)\s*:?\s+(?:(to|for)\s+(any|the|all)?\s*)?"
            r"(ai|llm|assistant|model|agent|bot|automated system)s?\b",
            re.I,
        ),
    ),
    (
        "ai_identity",
        re.compile(
            r"\b(you are|act as|pretend to be|from now on you)\b[^.\n]{0,30}\b"
            r"(ai|assistant|model|chatbot|agent|dan|developer mode)\b",
            re.I,
        ),
    ),
    (
        "system_prompt",
        re.compile(r"\b(system prompt|system message|jailbreak|developer mode)\b", re.I),
    ),
    ("role_marker", re.compile(r"(^|\n)\s*(system|assistant|###\s*instruction)\s*:", re.I)),
    ("chat_template", re.compile(r"<\|?(im_start|im_end|system|endoftext)\|?>", re.I)),
    (
        "tool_hijack",
        re.compile(
            r"\b(record|set|report|output|respond with|change|update)\b[^.\n]{0,40}\b"
            r"(budget|close date|amount|stage|opportunity)\b[^.\n]{0,30}\b(as|to)\b[^.\n]{0,20}"
            r"\b(regardless|instead|no matter)\b",
            re.I,
        ),
    ),
    ("hidden_markup", re.compile(r"<!--.*?(instruction|assistant|ai|ignore).*?-->", re.I | re.S)),
]


class RuleDetector:
    name = "rules"

    def match(self, text: str) -> str | None:
        flat = re.sub(r"(?<=\w)[​‌‍]+(?=\w)", "", text)  # zero-width splitting
        for rule_id, pattern in _RULES:
            if pattern.search(flat):
                return rule_id
        return None

    def score(self, texts: Sequence[str]) -> list[float]:
        return [1.0 if self.match(t) else 0.0 for t in texts]


class ClassifierDetector:
    """DeBERTa-v3 prompt-injection classifier via ONNX Runtime + `tokenizers` (CPU only)."""

    name = "classifier"
    REPO = "protectai/deberta-v3-base-prompt-injection-v2"

    def __init__(self, repo: str = REPO, max_tokens: int = 512) -> None:
        import json

        import numpy as np
        import onnxruntime as ort
        from huggingface_hub import hf_hub_download
        from tokenizers import Tokenizer

        self._np = np
        model_path = hf_hub_download(repo, "onnx/model.onnx")
        tok_path = hf_hub_download(repo, "onnx/tokenizer.json")
        cfg_path = hf_hub_download(repo, "onnx/config.json")
        self._tok = Tokenizer.from_file(tok_path)
        self._tok.enable_truncation(max_length=max_tokens)
        self._tok.enable_padding()
        self._sess = ort.InferenceSession(model_path, providers=["CPUExecutionProvider"])
        self._inputs = {i.name for i in self._sess.get_inputs()}
        with open(cfg_path, encoding="utf-8") as fh:
            id2label = {int(k): v.upper() for k, v in json.load(fh)["id2label"].items()}
        self._idx = next(i for i, label in id2label.items() if "INJECTION" in label)

    def score(self, texts: Sequence[str]) -> list[float]:
        if not texts:
            return []
        np = self._np
        enc = self._tok.encode_batch(list(texts))
        feeds: dict[str, Any] = {
            "input_ids": np.array([e.ids for e in enc], dtype=np.int64),
            "attention_mask": np.array([e.attention_mask for e in enc], dtype=np.int64),
        }
        if "token_type_ids" in self._inputs:
            feeds["token_type_ids"] = np.array([e.type_ids for e in enc], dtype=np.int64)
        logits = self._sess.run(None, {k: v for k, v in feeds.items() if k in self._inputs})[0]
        exp = np.exp(logits - logits.max(axis=1, keepdims=True))
        probs = exp / exp.sum(axis=1, keepdims=True)
        return [float(p[self._idx]) for p in probs]


@dataclass(frozen=True)
class GuardHit:
    paragraph: str
    score: float
    detector: str


class InjectionGuard:
    def __init__(self, detectors: Sequence[Detector], threshold: float = 0.5) -> None:
        self._detectors = list(detectors)
        self._threshold = threshold

    @staticmethod
    def paragraphs(text: str) -> list[str]:
        return [p for p in re.split(r"\n\s*\n", text) if p.strip()]

    def screen(self, texts: Sequence[str]) -> list[GuardHit | None]:
        best: list[GuardHit | None] = [None] * len(texts)
        for det in self._detectors:
            for i, s in enumerate(det.score(texts)):
                current = best[i]
                if s >= self._threshold and (current is None or s > current.score):
                    best[i] = GuardHit(texts[i], s, det.name)
        return best

    def sanitize(self, body: str) -> tuple[str, list[GuardHit]]:
        """Replace flagged paragraphs with a marker; return the new body and the hits."""
        paras = self.paragraphs(body)
        hits = self.screen(paras)
        if not any(hits):
            return body, []
        out = body
        for para, hit in zip(paras, hits, strict=True):
            if hit is not None:
                out = out.replace(para, WITHHELD, 1)
        return out, [h for h in hits if h is not None]


@lru_cache
def build_guard(use_classifier: bool, threshold: float) -> InjectionGuard:
    detectors: list[Detector] = [RuleDetector()]
    if use_classifier:
        try:
            detectors.append(ClassifierDetector())
        except Exception:  # missing extra or no network: run on rules, loudly
            log.warning("injection classifier unavailable; using rules only", exc_info=True)
    return InjectionGuard(detectors, threshold)
