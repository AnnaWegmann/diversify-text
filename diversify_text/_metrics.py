"""Evaluation metrics for diversify.

Every metric scores ``(original, paraphrase)`` pairs and returns
``dict[str, list[float]]`` — one list of per-pair scores per reported
sub-score.  Single-score metrics return one entry keyed by their name;
BERTScore and ROUGE return one entry per selected variant.

Heavy dependencies are imported inside :meth:`Metric.prepare` so that
``sentence_transformers``, ``evaluate``, ``sacrebleu`` and
``mutual_implication_score`` stay optional.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

_log = logging.getLogger(__name__)


# ------------------------------------------------------------------
# Model cache
# ------------------------------------------------------------------

_MODEL_CACHE: dict[tuple[str, str | None, str], Any] = {}


def _cached(key: tuple[str, str | None, str], loader: Callable[[], Any]) -> Any:
    """Return a cached model, loading it on first use.

    A model is kept on one device only: loading it on another device
    drops the copy on the previous one.
    """
    if key not in _MODEL_CACHE:
        name, model, _ = key
        for other in [k for k in _MODEL_CACHE if k[:2] == (name, model)]:
            del _MODEL_CACHE[other]
        _log.info("Loading model for metric %r (model=%r, device=%r)", *key)
        _MODEL_CACHE[key] = loader()
    return _MODEL_CACHE[key]


def clear_metric_cache() -> None:
    """Drop cached metric models so memory can be reclaimed."""
    _MODEL_CACHE.clear()


# ------------------------------------------------------------------
# Base class
# ------------------------------------------------------------------


class Metric:
    """Base class for evaluation metrics.

    Subclasses set the class attributes below and implement
    :meth:`prepare` and :meth:`compute`.

    Attributes
    ----------
    name : str
        Registry name, also the result key for single-score metrics.
    accepts_model : bool
        Whether the metric takes a ``model`` argument.  Passing one to a
        metric that does not raises ``ValueError``.
    default_model : str or None
        Model used when the caller does not pass one.
    variants : tuple[str, ...]
        Sub-scores the metric can report.  Empty means the metric
        reports a single score and rejects ``variants``.
    default_variants : tuple[str, ...]
        Sub-scores reported when the caller does not select any.
    uses_styles : bool
        Whether :meth:`compute` also takes ``styles``, the target style
        name of each pair (``None`` when unknown).
    """

    name: str = ""
    accepts_model: bool = False
    default_model: str | None = None
    variants: tuple[str, ...] = ()
    default_variants: tuple[str, ...] = ()
    uses_styles: bool = False

    def __init__(
        self,
        *,
        device: str = "cpu",
        model: str | None = None,
        variants: list[str] | None = None,
    ) -> None:
        self.device = device

        if model is not None and not self.accepts_model:
            raise ValueError(
                f"Metric {self.name!r} has a fixed model and does not "
                f"accept a 'model' argument."
            )
        if model is not None and not isinstance(model, str):
            raise ValueError(
                f"Metric {self.name!r} expects 'model' as a string "
                f"identifier, got {type(model).__name__}."
            )
        self.model = model if model is not None else self.default_model

        if variants is not None and not self.variants:
            raise ValueError(
                f"Metric {self.name!r} reports a single score and does "
                f"not accept a 'variants' argument."
            )
        selected = tuple(variants) if variants is not None else self.default_variants
        unknown = [v for v in selected if v not in self.variants]
        if unknown:
            raise ValueError(
                f"Unknown variants for metric {self.name!r}: {unknown}. "
                f"Available: {list(self.variants)}."
            )
        if self.variants and not selected:
            raise ValueError(f"Metric {self.name!r} needs at least one variant.")
        self.selected = selected

    # --- lifecycle ---

    def prepare(self) -> None:
        """Import dependencies and load models.  Called once before use."""

    def compute(
        self,
        originals: list[str],
        paraphrases: list[str],
    ) -> dict[str, list[float | None]]:
        """Score each ``(original, paraphrase)`` pair.

        Returns one list of per-pair scores per reported sub-score;
        every list has the same length as the inputs.  ``None`` marks a
        pair the metric cannot score; averages skip it.
        """
        raise NotImplementedError

    def __repr__(self) -> str:
        return f"{type(self).__name__}(model={self.model!r}, device={self.device!r})"


# ------------------------------------------------------------------
# Metrics
# ------------------------------------------------------------------


class StyleSimilarity(Metric):
    """How well a paraphrase matches its target style.

    All example texts of the target style in ``stylebank.json`` are
    embedded and pooled into one reference vector; the score is the
    cosine similarity between that vector and the paraphrase.  With the
    default model this measures *style*, not meaning.

    Paraphrases whose style is not in ``stylebank.json`` (e.g. custom
    styles or method-specific banks) score ``None``.
    """

    name = "style_similarity"
    accepts_model = True
    default_model = "AnnaWegmann/Style-Embedding"
    uses_styles = True
    poolings = ("mean", "max", "min")

    def __init__(self, *, pooling: str = "mean", **kwargs: Any) -> None:
        super().__init__(**kwargs)
        if pooling not in self.poolings:
            raise ValueError(
                f"Unknown pooling {pooling!r} for metric {self.name!r}. "
                f"Available: {list(self.poolings)}."
            )
        self.pooling = pooling

    def prepare(self) -> None:
        from sentence_transformers import SentenceTransformer

        from diversify_text.styles._load import load_style_bank

        self._encoder = _cached(
            (self.name, self.model, self.device),
            lambda: SentenceTransformer(self.model, device=self.device),
        )
        self._bank = load_style_bank()

    def compute(self, originals, paraphrases, styles):
        scored = [i for i, s in enumerate(styles) if s in self._bank]
        missing = sorted({str(s) for s in styles if s not in self._bank})
        if missing:
            _log.warning(
                "style_similarity: no examples in stylebank.json for styles "
                "%s; their pairs score None.", missing,
            )

        scores: list[float | None] = [None] * len(paraphrases)
        if not scored:
            return {self.name: scores}

        references = {
            s: self._pool(self._embed(self._bank[s]))
            for s in {styles[i] for i in scored}
        }
        embedded = self._embed([paraphrases[i] for i in scored])
        for i, vector in zip(scored, embedded):
            scores[i] = float(vector @ references[styles[i]])
        return {self.name: scores}

    def _embed(self, texts):
        import numpy as np

        vectors = self._encoder.encode(texts, convert_to_numpy=True)
        return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)

    def _pool(self, vectors):
        import numpy as np

        pool = {"mean": np.mean, "max": np.max, "min": np.min}[self.pooling]
        pooled = pool(vectors, axis=0)
        return pooled / np.linalg.norm(pooled)


class BertScore(Metric):
    """BERTScore precision, recall and F1.

    All three come from the same forward pass; ``variants`` only
    controls what is reported.
    """

    name = "bertscore"
    accepts_model = True
    default_model = None  # None → the default model for `lang`
    variants = ("precision", "recall", "f1")
    default_variants = ("f1",)

    def __init__(self, *, lang: str = "en", **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.lang = lang

    def prepare(self) -> None:
        import evaluate as hf_evaluate

        self._metric = _cached(
            (self.name, None, "-"),
            lambda: hf_evaluate.load("bertscore"),
        )

    def compute(self, originals, paraphrases):
        kwargs: dict[str, Any] = {
            "predictions": paraphrases,
            "references": originals,
            "lang": self.lang,
            "device": self.device,
        }
        if self.model is not None:
            kwargs["model_type"] = self.model
        result = self._metric.compute(**kwargs)
        return {
            f"bertscore_{v}": [float(x) for x in result[v]] for v in self.selected
        }


class Rouge(Metric):
    """ROUGE n-gram and longest-common-subsequence overlap."""

    name = "rouge"
    variants = ("rouge1", "rouge2", "rougeL", "rougeLsum")
    default_variants = ("rouge1", "rouge2", "rougeL")

    def prepare(self) -> None:
        import evaluate as hf_evaluate

        self._metric = _cached(
            (self.name, None, "-"),
            lambda: hf_evaluate.load("rouge"),
        )

    def compute(self, originals, paraphrases):
        result = self._metric.compute(
            predictions=paraphrases,
            references=originals,
            rouge_types=list(self.selected),
            use_aggregator=False,
        )
        return {v: [float(x) for x in result[v]] for v in self.selected}


class ChrF(Metric):
    """chrF — character n-gram F-score; chrF++ also counts word bigrams."""

    name = "chrf"
    variants = ("chrf", "chrf++")
    default_variants = ("chrf++",)
    _word_order = {"chrf": 0, "chrf++": 2}

    def prepare(self) -> None:
        from sacrebleu.metrics import CHRF

        self._scorers = {
            v: _cached(
                (self.name, v, "-"),
                lambda v=v: CHRF(word_order=self._word_order[v]),
            )
            for v in self.selected
        }

    def compute(self, originals, paraphrases):
        return {
            v: [
                float(scorer.sentence_score(para, [orig]).score)
                for orig, para in zip(originals, paraphrases)
            ]
            for v, scorer in self._scorers.items()
        }


class Bleu(Metric):
    """Sentence-level sacreBLEU — word n-gram precision.

    Uses ``effective_order`` so short sentences without matching
    higher-order n-grams do not automatically score 0.
    """

    name = "bleu"

    def prepare(self) -> None:
        from sacrebleu.metrics import BLEU

        self._scorer = _cached(
            (self.name, None, "-"),
            lambda: BLEU(effective_order=True),
        )

    def compute(self, originals, paraphrases):
        scores = [
            float(self._scorer.sentence_score(para, [orig]).score)
            for orig, para in zip(originals, paraphrases)
        ]
        return {self.name: scores}


class Mis(Metric):
    """Mutual Implication Score — symmetric semantic similarity.

    Uses the fixed model shipped with ``mutual_implication_score``.
    """

    name = "mis"

    def prepare(self) -> None:
        from mutual_implication_score import MIS

        from diversify_text._utils import suppress_hf_load_noise

        def load():
            with suppress_hf_load_noise():
                return MIS(device=self.device)

        self._scorer = _cached((self.name, None, self.device), load)

    def compute(self, originals, paraphrases):
        """Compute MIS scores for aligned (original, paraphrase) pairs.

        Re-implementation of ``MIS.compute()`` from
        `mutual_implication_score <https://github.com/s-nlp/mutual_implication_score/blob/b47c88e978f510b3dee1d4bde1f22b054c67ad62/mutual_implication_score/mis_wrapper.py#L38>`_.
        The upstream version crashes on NumPy ≥ 2.0 because
        ``model()`` returns shape ``(batch, 1)`` tensors, and after
        ``.cpu().numpy()`` + ``list.extend()`` each element is a 1-D
        array of shape ``(1,)`` on which ``float()`` raises
        ``TypeError: only 0-dimensional arrays can be converted to
        Python scalars``.

        Fix: added ``.flatten()`` before ``.tolist()`` so the tensor is
        squeezed to 1-D before conversion.
        """
        import torch
        from torch.utils.data import DataLoader

        mis = self._scorer

        # Follows the structure of MIS.compute():
        # https://github.com/s-nlp/mutual_implication_score/blob/b47c88e978f510b3dee1d4bde1f22b054c67ad62/mutual_implication_score/mis_wrapper.py#L38
        #
        # Changes from upstream:
        # - PairsDatasetInference replaced with list(zip(...)) (equivalent)
        # - merged_prob uses .flatten().tolist() instead of .cpu().numpy()
        #   followed by float(e), which crashes on NumPy ≥ 2.0.
        dataset_direct = list(zip(originals, paraphrases))
        dataloader_direct = DataLoader(dataset_direct, batch_size=16)
        dataset_reverse = list(zip(paraphrases, originals))
        dataloader_reverse = DataLoader(dataset_reverse, batch_size=16)

        preds = []
        for b1, b2 in zip(dataloader_direct, dataloader_reverse):
            with torch.no_grad():
                tokenized1 = mis.tokenizer(
                    *b1, padding=True, truncation="longest_first",
                    return_tensors="pt",
                ).to(mis.device)
                tokenized2 = mis.tokenizer(
                    *b2, padding=True, truncation="longest_first",
                    return_tensors="pt",
                ).to(mis.device)
                merged_prob = mis.model(tokenized1, tokenized2)
                merged_prob = torch.sigmoid(merged_prob)
            # upstream: merged_prob.cpu().numpy() then float(e) — crashes on
            # NumPy ≥ 2.0 because elements are shape-(1,) arrays.
            preds.extend(merged_prob.cpu().flatten().tolist())
        return {self.name: preds}


# ------------------------------------------------------------------
# Registry
# ------------------------------------------------------------------

METRIC_REGISTRY: dict[str, type[Metric]] = {
    cls.name: cls for cls in (StyleSimilarity, BertScore, Rouge, Bleu, ChrF, Mis)
}


def resolve_metrics(
    metrics: list[str | Metric] | None = None,
    metric_kwargs: dict[str, dict[str, Any]] | None = None,
    device: str = "cpu",
) -> list[Metric]:
    """Turn metric names and keyword arguments into metric instances.

    Parameters
    ----------
    metrics : list of str or Metric, optional
        Names from :data:`METRIC_REGISTRY` and/or pre-built instances.
        ``None`` selects every registered metric.
    metric_kwargs : dict, optional
        Per-metric keyword arguments, keyed by metric name.  Entries
        that are not applied raise ``ValueError``.
    device : str
        Device passed to every metric built here.  Pre-built instances
        keep their own device.

    Returns
    -------
    list[Metric]
    """
    remaining = dict(metric_kwargs or {})
    names: list[str | Metric] = (
        list(METRIC_REGISTRY) if metrics is None else list(metrics)
    )

    resolved: list[Metric] = []
    for entry in names:
        if isinstance(entry, Metric):
            resolved.append(entry)
        elif isinstance(entry, str):
            if entry not in METRIC_REGISTRY:
                raise ValueError(
                    f"Unknown metric {entry!r}. "
                    f"Available: {sorted(METRIC_REGISTRY)}."
                )
            resolved.append(
                METRIC_REGISTRY[entry](device=device, **remaining.pop(entry, {}))
            )
        else:
            raise TypeError(
                f"metrics entries must be a name or a Metric, got "
                f"{type(entry).__name__}."
            )

    if remaining:
        raise ValueError(
            f"metric_kwargs entries were not applied: {sorted(remaining)}. "
            f"They name a metric that was not selected, is unknown, or was "
            f"passed as a pre-built instance."
        )
    return resolved