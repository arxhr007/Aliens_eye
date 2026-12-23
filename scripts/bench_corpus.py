"""Judge a frozen response corpus with the current code and compare two runs.

Offline and repeatable: the pages never change, so a different number means the
code changed. Every site has up to two recorded pages, one for an account said
to exist and one for a generated username that should not.

  python scripts/bench_corpus.py --corpus runs/verify --out before.json
  ... change something ...
  python scripts/bench_corpus.py --corpus runs/verify --out after.json --against before.json

The generated username is judged without the control check, because its control
page would be the page itself. A live scan does run that check, so live results
have at most as many false hits as this reports.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from pathlib import Path

# The code beside this script, not whichever copy happens to be installed.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

LABELS = {1: "known", 0: "made_up"}


async def _judge(corpus: str, catalog_name: str, shard: int, shards: int) -> tuple[dict, float]:
    from aliens_eye.core.analyzer import FeatureExtractor
    from aliens_eye.core.config import ScannerConfig
    from aliens_eye.core.detector import Detector
    from aliens_eye.core.fingerprints import FingerprintStore
    from aliens_eye.core.rate_limit import DomainRateLimiter
    from aliens_eye.core.scanner import UsernameScanner, build_session, load_sites_data
    from aliens_eye.corpus.replay import ReplayFetcher
    from aliens_eye.corpus.store import CorpusError

    log = logging.getLogger("bench")
    log.setLevel(logging.ERROR)
    catalog = load_sites_data(catalog=catalog_name)
    replay = ReplayFetcher(Path(corpus), strict=False, cache_bodies=False)
    detector = Detector()
    detector.load_model(log)
    names = set(sorted(catalog)[shard::shards])
    # A renamed site keeps its old name as an alias; the corpus knows the old one.
    current = {alias: name for name in names for alias in catalog.definitions[name].aliases if alias not in catalog}
    results: dict[str, dict] = {}
    with tempfile.TemporaryDirectory() as scratch:
        config = ScannerConfig(output_dir=Path(scratch))
        scanners = {
            label: UsernameScanner(
                catalog, replace(config, control_check=bool(label)), FeatureExtractor(), detector,
                FingerprintStore(config.fingerprints_path, read_only=True), log, fetch=replay,
            )
            for label in LABELS
        }
        limiter = DomainRateLimiter()
        started = time.process_time()
        async with build_session(config, 1) as session:
            for record in replay.records.values():
                site = current.get(record.site, record.site)
                if record.label is None or site not in names:
                    continue
                if catalog.definitions[site].request(record.username).url != record.url:
                    continue        # recorded at an address since merged into another or changed
                label = int(record.label)
                try:
                    result = await scanners[label]._scan_site(site, catalog[site], record.username, session, limiter)
                except CorpusError:
                    continue        # the site's request changed since the recording
                reasons = (result["ai_analysis"].get("explanation") or {}).get("reason_codes") or []
                results.setdefault(site, {})[LABELS[label]] = {
                    "status": result["status"], "confidence": result["confidence"],
                    "code": result["code"], "reasons": reasons,
                }
    return results, time.process_time() - started


def _run(job: tuple[str, str, int, int]) -> tuple[dict, float]:
    return asyncio.run(_judge(*job))


def summarise(sites: dict[str, dict]) -> dict[str, dict[str, int]]:
    return {
        label: dict(Counter(row[label]["status"] for row in sites.values() if label in row).most_common())
        for label in LABELS.values()
    }


def compare(before: dict[str, dict], after: dict[str, dict]) -> dict[str, dict[str, list[str]]]:
    """Every site whose verdict changed, grouped as ``{label: {"Maybe -> Found": [sites]}}``."""
    moves: dict[str, dict[str, list[str]]] = {label: {} for label in LABELS.values()}
    for site in sorted(before.keys() & after.keys()):
        for label in LABELS.values():
            old, new = before[site].get(label), after[site].get(label)
            if old and new and old["status"] != new["status"]:
                moves[label].setdefault(f"{old['status']} -> {new['status']}", []).append(site)
    return moves


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--corpus", required=True)
    parser.add_argument("--catalog", choices=["standard", "extended"], default="extended")
    parser.add_argument("--out", required=True, help="Where to write the verdicts (JSON)")
    parser.add_argument("--against", help="An earlier --out file to compare with")
    parser.add_argument("--jobs", type=int, default=max(1, min(8, (os.cpu_count() or 2) // 2)))
    args = parser.parse_args(argv)

    jobs = [(args.corpus, args.catalog, shard, args.jobs) for shard in range(args.jobs)]
    sites, cpu = {}, 0.0
    with ProcessPoolExecutor(max_workers=args.jobs) as pool:
        for part, seconds in pool.map(_run, jobs):
            sites.update(part)
            cpu += seconds
    summary = summarise(sites)
    Path(args.out).write_text(
        json.dumps({"summary": summary, "cpu_seconds": round(cpu, 1), "sites": sites}, indent=1), encoding="utf-8"
    )
    print(json.dumps({**summary, "cpu_seconds": round(cpu, 1)}, indent=2))
    if args.against:
        before = json.loads(Path(args.against).read_text(encoding="utf-8"))["sites"]
        for label, groups in compare(before, sites).items():
            for move, names in sorted(groups.items()):
                print(f"{label}: {move}: {len(names)}  {', '.join(names[:8])}")


if __name__ == "__main__":
    sys.exit(main())
