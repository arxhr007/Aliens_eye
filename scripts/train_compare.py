"""Train and score the page-comparison model (``core.compare``) from recorded corpora.

Every row pairs the page of one username with the page the same site showed for
a different, made-up username. Offline: it reads recordings and never fetches.

  fit    Train on every site that is not in the holdout and write the model.
  score  Judge the holdout's sites with a model and compare with the scanner
         without it.

A holdout site is excluded from training by name and by domain, so an alias of
one cannot slip in. Replace the shipped model only on the ``score`` result; the
cross-validated numbers printed by ``fit`` are from the sites it trains on.

Example:

  python scripts/train_compare.py fit --corpus runs/v3 --out model.json
  python scripts/train_compare.py score --corpus runs/v3 --model model.json
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from aliens_eye.core.compare import (  # noqa: E402
    COMPARE_SCHEMA,
    CompareModel,
    PageView,
    compare_pages,
    shows_a_page,
    usable_control,
)
from aliens_eye.core.control import page_shape, same_page  # noqa: E402

MAX_CONTROLS = 4        # made-up pages one page is compared with
PARAMS = {
    "max_iter": 40, "max_leaf_nodes": 6, "learning_rate": 0.1, "min_samples_leaf": 30,
    "l2_regularization": 5.0, "max_features": 0.4, "random_state": 0,
}


def domain(url: str) -> str:
    """The registrable part of a host, near enough to group a site with its aliases."""
    parts = (urlsplit(url).hostname or "").lower().split(".")
    return ".".join(parts[-3:] if len(parts) > 2 and len(parts[-2]) <= 3 else parts[-2:])


@dataclass
class Page:
    site: str
    group: str
    username: str
    label: int
    view: PageView
    verdict: str        # the detector's own
    readable: bool      # could be a profile
    control: bool       # can stand for "no such user"
    corpus: str


@dataclass
class Pair:
    row: list[float]
    label: int
    group: str
    site: str
    weight: float
    today: bool         # Found by the detector and the plain control check
    judged: bool        # the scanner would ask the comparison model


def _pages(job: tuple[str, list[dict]]) -> list[Page]:
    from aliens_eye.core.analyzer import FeatureExtractor
    from aliens_eye.core.detector import Detector
    from aliens_eye.core.scanner import _looks_like_bot_wall
    from aliens_eye.corpus.store import CorpusStore

    corpus, records = job
    store, extractor, detector = CorpusStore(Path(corpus)), FeatureExtractor(), Detector()
    detector.load_model(logging.getLogger("train_compare"))
    pages = []
    for record in records:
        body = store.read_body(record["body_sha256"]) if record["body_sha256"] else ""
        if body.lstrip().startswith(("{", "[")):
            continue        # an API answer, which the scanner judges by its fields
        bundle = extractor.extract(
            body, record["final_url"], record["username"], record["site"], record["status"],
            record["response_time"], record["headers"], record["redirect_count"],
        )
        verdict = detector.predict(bundle.features).status
        wall = _looks_like_bot_wall(bundle.signals)
        pages.append(Page(
            record["site"], domain(record["url"]), record["username"], int(record["label"]),
            PageView(bundle.features, page_shape(body, record["final_url"], record["username"])),
            verdict, shows_a_page(record["status"], wall), usable_control(record["status"], wall), corpus,
        ))
    return pages


def load_pages(corpora: list[str], jobs: int) -> list[Page]:
    """Pages of every labelled record that the site answered."""
    work = []
    for corpus in corpora:
        with (Path(corpus) / "records.jsonl").open(encoding="utf-8") as handle:
            records = [json.loads(line) for line in handle]
        records = [
            r for r in records if r["label"] is not None and not r["error"]
            and (r.get("notes") or {}).get("request_role", "profile") == "profile"
        ]
        work += [(corpus, records[i::jobs * 4]) for i in range(jobs * 4)]
    with ProcessPoolExecutor(jobs) as pool:
        return [page for part in pool.map(_pages, work) for page in part]


def make_pairs(pages: list[Page]) -> list[Pair]:
    """Each page against up to MAX_CONTROLS made-up pages of its site.

    A site counts only when it offers both kinds of row: one with a single
    made-up page would add accounts that exist and nothing to tell them from.
    """
    by_site: dict[tuple[str, str], dict[str, Page]] = defaultdict(dict)
    for page in pages:
        by_site[page.corpus, page.site].setdefault(page.username, page)
    pairs = []
    for _, users in sorted(by_site.items()):
        made_up = [p for p in users.values() if p.label == 0]
        if len(made_up) < 2 or len(made_up) == len(users):
            continue
        for page in users.values():
            controls = [c for c in made_up if c is not page][:MAX_CONTROLS]
            for control in controls:
                same = same_page(page.view.shape, control.view.shape)
                pairs.append(Pair(
                    compare_pages(page.view, control.view), page.label, page.group, page.site,
                    1 / len(controls), page.verdict == "Found" and page.readable and not same,
                    page.verdict != "Not Found" and page.readable and control.control and not same,
                ))
    return pairs


def rates(pairs: list[Pair], found: list[bool]) -> dict[str, float]:
    tp = sum(p.weight for p, f in zip(pairs, found, strict=True) if f and p.label)
    fp = sum(p.weight for p, f in zip(pairs, found, strict=True) if f and not p.label)
    known = sum(p.weight for p in pairs if p.label)
    made_up = sum(p.weight for p in pairs if not p.label)
    return {
        "precision": round(tp / (tp + fp), 3) if tp + fp else 0.0, "recall": round(tp / known, 3),
        "false_positive_rate": round(fp / made_up, 3), "f1": round(2 * tp / (tp + fp + known), 3),
    }


def decide(pair: Pair, probability: float, threshold: float) -> bool:
    """Found, as the scanner decides it with the comparison model."""
    return probability > threshold if pair.judged else pair.today


def holdout_filter():
    from aliens_eye.core.scanner import load_sites_data
    from aliens_eye.ml.collect import load_selfcheck_data

    names = set(load_selfcheck_data("holdout", None))
    templates = load_sites_data()
    groups = {domain(templates[name].replace("{}", "x")) for name in names if name in templates}
    return names, groups


def _fit(rows, labels, weights):
    import numpy as np
    from sklearn.ensemble import HistGradientBoostingClassifier

    balance = np.where(labels == 1, 1 / weights[labels == 1].sum(), 1 / weights[labels == 0].sum())
    return HistGradientBoostingClassifier(**PARAMS).fit(
        rows, labels, sample_weight=weights * balance * len(labels) / 2
    )


def export(model, threshold: float, training: dict) -> dict:
    from aliens_eye import __version__

    trees = []
    for (tree,) in model._predictors:
        nodes = tree.nodes
        leaf = nodes["is_leaf"].astype(bool)
        trees.append({
            "feature": [-1 if end else int(i) for end, i in zip(leaf, nodes["feature_idx"], strict=True)],
            "value": [float(v if end else t) for end, v, t in zip(leaf, nodes["value"], nodes["num_threshold"], strict=True)],
            "left": [int(i) for i in nodes["left"]],
            "right": [int(i) for i in nodes["right"]],
        })
    return {
        "version": __version__, "feature_schema": COMPARE_SCHEMA, "base": float(model._baseline_prediction[0, 0]),
        "thresholds": {"found": threshold}, "training": training, "trees": trees,
    }


def fit(args) -> None:
    import numpy as np
    import sklearn
    from sklearn.model_selection import GroupKFold

    names, groups = holdout_filter()
    pages = load_pages(args.corpus, args.jobs)
    groups |= {p.group for p in pages if p.site in names}
    pairs = make_pairs([p for p in pages if p.site not in names and p.group not in groups])
    rows = np.array([p.row for p in pairs])
    labels = np.array([p.label for p in pairs])
    weights = np.array([p.weight for p in pairs])
    held_out = np.zeros(len(pairs))
    folds = GroupKFold(5, shuffle=True, random_state=0).split(rows, labels, [p.group for p in pairs])
    for train, test in folds:
        held_out[test] = _fit(rows[train], labels[train], weights[train]).predict_proba(rows[test])[:, 1]
    summary = {
        "without_model": rates(pairs, [p.today for p in pairs]),
        "with_model": rates(pairs, [decide(p, q, args.threshold) for p, q in zip(pairs, held_out, strict=True)]),
    }
    model = _fit(rows, labels, weights)
    data = export(model, args.threshold, {
        "pairs": len(pairs), "sites": len({p.site for p in pairs}), "site_groups": len({p.group for p in pairs}),
        "cross_validation": summary, "cross_validation_scope": "training sites, not an independent test score",
        "params": PARAMS, "sklearn_version": sklearn.__version__,
    })
    exported = CompareModel.from_dict(data)
    gap = max(abs(exported.predict_proba(p.row) - q) for p, q in zip(pairs, model.predict_proba(rows)[:, 1], strict=True))
    if gap > 1e-9:
        raise SystemExit(f"The exported model disagrees with scikit-learn by {gap}")
    Path(args.out).write_text(json.dumps(data, separators=(",", ":")) + "\n", encoding="utf-8")
    print(json.dumps(data["training"], indent=2))


def score(args) -> None:
    import random

    names, _ = holdout_filter()
    model = CompareModel.load(Path(args.model) if args.model else None)
    pairs = make_pairs([p for p in load_pages(args.corpus, args.jobs) if p.site in names])
    after = [decide(p, model.predict_proba(p.row), model.found_threshold) for p in pairs]
    before = [p.today for p in pairs]
    by_site: dict[str, list[int]] = defaultdict(list)
    for index, pair in enumerate(pairs):
        by_site[pair.site].append(index)
    sites, rng, gains = sorted(by_site), random.Random(0), []
    for _ in range(1000):
        pick = [i for site in rng.choices(sites, k=len(sites)) for i in by_site[site]]
        sample = [pairs[i] for i in pick]
        gains.append(rates(sample, [after[i] for i in pick])["f1"] - rates(sample, [before[i] for i in pick])["f1"])
    gains.sort()
    print(json.dumps({
        "sites": len(sites), "pairs": len(pairs), "without_model": rates(pairs, before),
        "with_model": rates(pairs, after), "f1_gain_95": [round(gains[25], 3), round(gains[974], 3)],
    }, indent=2))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("fit", "score"):
        command = commands.add_parser(name)
        command.add_argument("--corpus", action="append", required=True, help="Recorded corpus; repeatable")
        command.add_argument("--jobs", type=int, default=max(1, min(8, (os.cpu_count() or 2) // 2)))
    commands.choices["fit"].add_argument("--out", required=True)
    commands.choices["fit"].add_argument("--threshold", type=float, default=0.5, help="Probability above which a page is Found")
    commands.choices["score"].add_argument("--model", help="Model to score (default: the shipped one)")
    args = parser.parse_args(argv)
    {"fit": fit, "score": score}[args.command](args)


if __name__ == "__main__":
    main()
