"""MIS-based content preservation filter.

Uses the `Mutual Implication Score <https://huggingface.co/s-nlp/Mutual_Implication_Score>`_
to score paraphrases against their originals and regenerate those that fall
below a content-preservation threshold.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

logger = logging.getLogger(__name__)

_DEFAULT_MIN_SCORE = 0.70
_DEFAULT_MAX_ATTEMPTS = 3


class MISFilter:
    """Score paraphrases against originals using Mutual Implication Score.

    The model is loaded lazily on first use.

    Parameters
    ----------
    device : str, optional
        Torch device for the MIS model (e.g. ``"cpu"``, ``"cuda"``).
    min_score : float
        Minimum acceptable MIS score.  Paraphrases scoring below this
        are generated again.
    max_attempts : int
        How many times a paraphrase is generated at most, counting the
        first time.  A paraphrase is only generated again while it
        scores below *min_score*.
    """

    def __init__(
        self,
        device: str | None = None,
        *,
        min_score: float = _DEFAULT_MIN_SCORE,
        max_attempts: int = _DEFAULT_MAX_ATTEMPTS,
    ) -> None:
        from diversify_text._metrics import Mis
        from diversify_text._utils import default_device

        self.device = device or default_device()
        self.min_score = min_score  # validated by setter
        self.max_attempts = max_attempts  # validated by setter
        self._metric = Mis(device=self.device)

    @property
    def min_score(self) -> float:
        return self._min_score

    @min_score.setter
    def min_score(self, value: float) -> None:
        if not (0 <= value <= 1):
            raise ValueError("min_score must be in [0, 1]")
        self._min_score = value

    @property
    def max_attempts(self) -> int:
        return self._max_attempts

    @max_attempts.setter
    def max_attempts(self, value: int) -> None:
        if value < 1:
            raise ValueError("max_attempts must be at least 1")
        self._max_attempts = value

    def prepare(self) -> None:
        """Pre-load the MIS model."""
        self._metric.prepare()

    def score(
        self,
        originals: list[str],
        paraphrases: list[str],
    ) -> list[float]:
        """Compute MIS scores for aligned (original, paraphrase) pairs.

        Parameters
        ----------
        originals : list[str]
            Source texts, one per pair.
        paraphrases : list[str]
            Generated paraphrases, aligned 1:1 with *originals*.

        Returns
        -------
        list[float]
            MIS scores in [0, 1], one per pair.
        """
        if len(originals) != len(paraphrases):
            raise ValueError("originals and paraphrases must have the same length")
        self._metric.prepare()
        return self._metric.compute(originals, paraphrases)[self._metric.name]

    def replace_low_scoring(
        self,
        originals: list[str],
        paraphrases_by_text: list[list[str]],
        regenerate: Callable[[list[tuple[int, int]]], list[str]],
    ) -> list[list[str]]:
        """Regenerate the paraphrases that score below *min_score*.

        Every paraphrase is scored once.  Those below *min_score* are
        generated again and scored again, until they reach *min_score*
        or have been generated *max_attempts* times.  A paraphrase that
        never reaches *min_score* is replaced by its best-scoring
        attempt.

        Parameters
        ----------
        originals : list[str]
            Original input texts.
        paraphrases_by_text : list[list[str]]
            The first paraphrases, shape ``[n_texts][n]``.
        regenerate : callable
            Takes a list of ``(text index, paraphrase index)`` pairs and
            returns one new paraphrase for each pair, in the same order.

        Returns
        -------
        list[list[str]]
            Shape ``[n_texts][n]``, with the same styles in the same
            places as *paraphrases_by_text*.
        """
        best = [list(row) for row in paraphrases_by_text]
        positions = [
            (text_idx, paraphrase_idx)
            for text_idx, row in enumerate(best)
            for paraphrase_idx in range(len(row))
        ]
        scores = self.score(
            [originals[text_idx] for text_idx, _ in positions],
            [best[text_idx][paraphrase_idx] for text_idx, paraphrase_idx in positions],
        )
        best_score = dict(zip(positions, scores))

        for _ in range(self.max_attempts - 1):
            below = [p for p in positions if best_score[p] < self.min_score]
            if not below:
                break
            logger.info(
                "MIS filter: regenerating %d/%d paraphrase(s) below %.2f.",
                len(below), len(positions), self.min_score,
            )
            new_paraphrases = regenerate(below)
            new_scores = self.score(
                [originals[text_idx] for text_idx, _ in below], new_paraphrases
            )
            for position, paraphrase, score in zip(below, new_paraphrases, new_scores):
                if score > best_score[position]:
                    text_idx, paraphrase_idx = position
                    best[text_idx][paraphrase_idx] = paraphrase
                    best_score[position] = score

        still_below = sum(score < self.min_score for score in best_score.values())
        if still_below:
            logger.warning(
                "MIS filter: %d/%d paraphrases remain below %.2f. "
                "Keeping best-scoring attempts.",
                still_below, len(positions), self.min_score,
            )
        return best
