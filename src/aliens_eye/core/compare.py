"""A learned answer to "does this page differ from a missing user's page in the right way?"

``core.control`` asks whether two pages are the same. That settles sites which
answer every address alike, but most sites are not that simple: a "no such user"
page and a profile share a layout, and a profile differs from it by *gaining*
some things (the username in the metadata, more text, images) and *losing*
others (error wording). This module describes that difference as numbers and
scores it with a small tree ensemble trained by ``scripts/train_compare.py``.

The model is a JSON file read by plain Python, so scoring needs no ML package.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

from .control import PageShape, http_unavailable, length_ratio, page_shape, same_page, text_similarity
from .features import FEATURE_SCHEMA

MODEL_RESOURCE = "compare_model.json"

# Left out: how long the site took says nothing about the account, and the
# fingerprint features depend on which sites were scanned before this one.
_IGNORED = {"response_time", "fingerprint_match_found", "fingerprint_match_not_found"}
PAGE_FEATURES = [name for name in FEATURE_SCHEMA if name not in _IGNORED]
PAIR_FEATURES = ["text_similarity", "length_ratio", "same_address", "words_gained", "words_lost"]
COMPARE_SCHEMA = [*PAGE_FEATURES, *(f"{name}_change" for name in PAGE_FEATURES), *PAIR_FEATURES]


@dataclass(frozen=True)
class PageView:
    """One page as the comparison sees it: the detector's features and its text."""

    features: dict[str, float]
    shape: PageShape


def compare_pages(page: PageView, control: PageView) -> list[float]:
    """The searched user's page against a missing user's, as numbers in COMPARE_SCHEMA order."""
    own = [float(page.features.get(name, 0.0)) for name in PAGE_FEATURES]
    other = [float(control.features.get(name, 0.0)) for name in PAGE_FEATURES]
    a, b = page.shape, control.shape
    return [
        *own,
        *(x - y for x, y in zip(own, other, strict=True)),
        text_similarity(a, b),
        length_ratio(a, b),
        float(a.final_path == b.final_path),
        float(sum((a.tokens - b.tokens).values())),
        float(sum((b.tokens - a.tokens).values())),
    ]


def shows_a_page(status_code: int, bot_wall: bool) -> bool:
    """Whether the searched user's response is a page that could be a profile."""
    return 200 <= status_code < 400 and not bot_wall


def usable_control(status_code: int, bot_wall: bool) -> bool:
    """Whether a made-up user's response is the site's own answer.

    A 404 is the clearest answer there is. A challenge, a block or a server
    error would differ from every page, and so say nothing about this one.
    """
    return not bot_wall and not http_unavailable(status_code)


@dataclass(frozen=True)
class ControlPage:
    """A site's answer to a made-up username."""

    view: PageView
    usable: bool
    profile: dict = field(default_factory=dict)     # what it says about its "owner"


@dataclass(frozen=True)
class Comparison:
    """What the site's page for a made-up user makes of the searched user's page."""

    same: bool                          # in effect the same page
    probability: float | None = None    # that the account exists; None when not scored
    threshold: float = 1.0

    @property
    def confirms(self) -> bool:
        return self.probability is not None and self.probability > self.threshold

    @property
    def doubts(self) -> bool:
        return self.probability is not None and self.probability <= self.threshold


def read_control(extractor, detector, response, username: str, site: str) -> ControlPage:
    """Reduce the answer to a made-up username to what a comparison needs."""
    from .scanner import _looks_like_bot_wall

    bundle = extractor.extract(
        response.content, response.final_url, username, site, response.status,
        response.response_time, response.headers, response.redirect_count,
    )
    detector.judges(bundle.features)        # fills in heuristic_score
    return ControlPage(
        PageView(bundle.features, page_shape(response.content, response.final_url, username)),
        usable_control(response.status, _looks_like_bot_wall(bundle.signals)),
        bundle.signals["profile"],
    )


def judge(model: CompareModel | None, page: PageView, control: ControlPage) -> Comparison:
    """Compare two pages, scoring the difference when there is a model and a fair control."""
    if same_page(page.shape, control.view.shape):
        return Comparison(same=True)
    if model is None or not control.usable or not page.shape.tokens:
        return Comparison(same=False)
    return Comparison(False, model.predict_proba(compare_pages(page, control.view)), model.found_threshold)


class CompareModelError(ValueError):
    """Raised when a comparison model file is missing fields or malformed."""


@dataclass(frozen=True)
class CompareModel:
    """A boosted tree ensemble. Each tree is parallel lists indexed by node.

    ``feature[i] < 0`` marks a leaf whose output is ``value[i]``; otherwise the
    row goes to ``left[i]`` when its feature is at most ``value[i]``, and to
    ``right[i]`` when it is larger.
    """

    trees: list[dict[str, list]]
    base: float
    found_threshold: float
    version: str = "unknown"

    @classmethod
    def from_dict(cls, data: dict) -> CompareModel:
        try:
            if list(data["feature_schema"]) != COMPARE_SCHEMA:
                raise CompareModelError("Comparison model does not match COMPARE_SCHEMA; retrain it.")
            model = cls(
                trees=[{key: list(tree[key]) for key in ("feature", "value", "left", "right")} for tree in data["trees"]],
                base=float(data["base"]),
                found_threshold=float(data["thresholds"]["found"]),
                version=str(data.get("version", "unknown")),
            )
        except (KeyError, TypeError, ValueError) as exc:
            if isinstance(exc, CompareModelError):
                raise
            raise CompareModelError(f"Malformed comparison model: {exc}") from exc
        if not math.isfinite(model.base) or not 0 < model.found_threshold < 1:
            raise CompareModelError("Invalid comparison model base or threshold.")
        for tree in model.trees:
            _check_tree(tree)
        return model

    @classmethod
    def load(cls, path: Path | None = None) -> CompareModel:
        source = Path(path) if path is not None else resources.files("aliens_eye.data") / MODEL_RESOURCE
        try:
            return cls.from_dict(json.loads(source.read_text(encoding="utf-8")))
        except json.JSONDecodeError as exc:
            raise CompareModelError(f"Comparison model is not valid JSON: {exc}") from exc

    def predict_proba(self, row: list[float]) -> float:
        """Probability, in [0, 1], that the page is an existing user's."""
        total = self.base
        for tree in self.trees:
            feature, value, left, right = tree["feature"], tree["value"], tree["left"], tree["right"]
            node = 0
            while feature[node] >= 0:
                node = left[node] if row[feature[node]] <= value[node] else right[node]
            total += value[node]
        return 1.0 / (1.0 + math.exp(-max(-50.0, min(50.0, total))))


def _check_tree(tree: dict[str, list]) -> None:
    size = len(tree["feature"])
    if size == 0 or any(len(column) != size for column in tree.values()):
        raise CompareModelError("Comparison model tree has uneven columns.")
    for node in range(size):
        if not math.isfinite(tree["value"][node]) or tree["feature"][node] >= len(COMPARE_SCHEMA):
            raise CompareModelError("Comparison model tree has an invalid node.")
        # Children always come later, so scoring cannot loop.
        if tree["feature"][node] >= 0 and not all(node < tree[side][node] < size for side in ("left", "right")):
            raise CompareModelError("Comparison model tree has an invalid branch.")
