"""Judging a page against the one its site shows for a made-up user."""

import copy
import json
from importlib import resources

import pytest
from test_control import scan, sites  # noqa: F401 - the fixture is used by name
from test_scanner import make_scanner
from test_site_rules import RICH_PROFILE, STALE_RULE, definition, fetched, html, landed, scanner_for

from aliens_eye.core.analyzer import FeatureExtractor
from aliens_eye.core.compare import (
    COMPARE_SCHEMA,
    CompareModel,
    CompareModelError,
    Comparison,
    ControlPage,
    PageView,
    compare_pages,
    judge,
    read_control,
    shows_a_page,
    usable_control,
)
from aliens_eye.core.control import page_shape
from aliens_eye.core.detector import Detector
from aliens_eye.core.rate_limit import DomainRateLimiter


def view(text, username="alice", **features):
    return PageView(features, page_shape(f"<html><body>{text}</body></html>", f"https://x.example/{username}", username))


def constant_model(probability_above_half):
    """A model of one leaf, which gives every pair the same answer."""
    leaf = {"feature": [-1], "value": [2.0 if probability_above_half else -2.0], "left": [0], "right": [0]}
    return CompareModel([leaf], base=0.0, found_threshold=0.5)


@pytest.fixture
def shipped():
    return json.loads((resources.files("aliens_eye.data") / "compare_model.json").read_text("utf-8"))


# --- the numbers ------------------------------------------------------------------


def test_a_pair_is_described_by_the_page_the_change_and_the_text():
    row = dict(zip(COMPARE_SCHEMA, compare_pages(
        view("alice paints boats", img_count=5.0), view("nobody here", "zq12", img_count=2.0),
    ), strict=True))
    assert row["img_count"] == 5.0 and row["img_count_change"] == 3.0
    assert row["words_gained"] == 3 and row["words_lost"] == 2 and row["text_similarity"] == 0
    assert row["same_address"] == 1.0       # both addresses, with the username masked


def test_a_tree_sends_a_value_equal_to_its_split_left():
    tree = {"feature": [0, -1, -1], "value": [1.0, -3.0, 3.0], "left": [1, 0, 0], "right": [2, 0, 0]}
    model = CompareModel([tree], base=0.0, found_threshold=0.5)
    assert model.predict_proba([1.0]) < 0.5 < model.predict_proba([1.1])


def test_only_a_page_of_the_sites_own_is_compared():
    assert shows_a_page(200, False) and not shows_a_page(200, True)
    assert not shows_a_page(404, False)
    assert usable_control(404, False) and usable_control(200, False)
    assert not usable_control(403, False) and not usable_control(503, False) and not usable_control(200, True)


def test_judge_scores_only_a_fair_comparison():
    page, other = view("alice paints boats"), view("nobody here", "zq12")
    model = constant_model(True)
    assert judge(model, page, ControlPage(other, True)).confirms
    assert judge(model, page, ControlPage(view("alice paints boats"), True)) == Comparison(same=True)
    for unscored in (
        judge(None, page, ControlPage(other, True)), judge(model, page, ControlPage(other, False)),
        judge(model, view(""), ControlPage(other, True)),
    ):
        assert not unscored.same and not unscored.confirms and not unscored.doubts


# --- the model file ---------------------------------------------------------------


def test_the_shipped_model_tells_a_profile_from_a_made_up_users_page(logger, found_html, not_found_html):
    detector = Detector()
    detector.load_model(logger)

    def answer(username, body, status):
        url = f"https://site.example/{username}"
        return read_control(FeatureExtractor(), detector, fetched(url, body, status, content_type="text/html"), username, "x")

    control = answer("zq12ab34", not_found_html, 404)
    assert judge(detector.compare_model, answer("torvalds", found_html, 200).view, control).confirms
    assert judge(detector.compare_model, answer("nobodyhere", not_found_html, 200).view, control).same


@pytest.mark.parametrize("damage", [
    lambda d: d.pop("trees"),
    lambda d: d.update(feature_schema=["other"]),
    lambda d: d["thresholds"].update(found=1.5),
    lambda d: d["trees"][0]["left"].__setitem__(0, 0),              # a loop
    lambda d: d["trees"][0]["feature"].__setitem__(0, 10_000),
    lambda d: d["trees"][0]["value"].append(1.0),
    lambda d: d["trees"][0]["value"].__setitem__(0, float("nan")),
])
def test_a_damaged_model_is_refused(shipped, damage):
    data = copy.deepcopy(shipped)
    damage(data)
    with pytest.raises(CompareModelError):
        CompareModel.from_dict(data)


def test_without_the_model_file_the_detector_still_loads(logger, monkeypatch):
    def missing(path=None):
        raise FileNotFoundError("compare_model.json")

    monkeypatch.setattr(CompareModel, "load", missing)
    detector = Detector()
    detector.load_model(logger)
    assert detector.model is not None and detector.compare_model is None


# --- in a scan of plain URL templates ---------------------------------------------


async def scan_with(server, tmp_path, logger, model, status, **config):
    """Scan the honest site with the detector's own verdict fixed to ``status``."""
    scanner = make_scanner({"honest": f"{server.base}/honest/{{}}"}, tmp_path, logger)
    for key, value in config.items():
        setattr(scanner.config, key, value)
    scanner.detector.compare_model = model
    real = scanner.detector.predict

    def predict(features):
        result = real(features)
        result.status, result.confidence = status, 50 if status == "Maybe" else 90
        return result

    scanner.detector.predict = predict
    return (await scanner.scan_all_sites("torvalds"))[0]


async def test_a_maybe_that_differs_like_an_account_is_found(sites, tmp_path, logger):  # noqa: F811
    result = await scan_with(sites, tmp_path, logger, constant_model(True), "Maybe")
    evidence = result["ai_analysis"]["explanation"]
    assert result["status"] == "Found" and result["confidence"] == 65
    assert evidence["reason_codes"] == ["account_by_comparison"]
    assert evidence["checks"]["control"]["probability"] > 0.5
    assert len(sites.hits) == 2


async def test_a_found_that_differs_unlike_an_account_is_a_maybe(sites, tmp_path, logger):  # noqa: F811
    result = await scan_with(sites, tmp_path, logger, constant_model(False), "Found")
    assert result["status"] == "Maybe" and result["confidence"] <= 55
    assert result["ai_analysis"]["explanation"]["reason_codes"] == ["unlike_an_account"]


async def test_a_maybe_costs_no_request_when_the_model_or_the_check_is_off(sites, tmp_path, logger):  # noqa: F811
    assert (await scan_with(sites, tmp_path / "a", logger, None, "Maybe"))["status"] == "Maybe"
    off = await scan_with(sites, tmp_path / "b", logger, constant_model(True), "Maybe", control_check=False)
    assert off["status"] == "Maybe"
    assert len(sites.hits) == 2                       # one per scan


# --- in a scan of catalog sites ---------------------------------------------------


NO_RULE = {**STALE_RULE, "check_type": None, "presence": [], "absence": []}


async def catalog_verdict(site, tmp_path, logger, pages, model, detector_status):
    scanner = scanner_for(site, tmp_path, logger, pages)
    scanner.detector.compare_model = model
    real = scanner.detector.predict

    def predict(features):
        result = real(features)
        result.status, result.confidence = detector_status, 50 if detector_status == "Maybe" else 90
        return result

    scanner.detector.predict = predict
    result = await scanner._scan_site("example", scanner.sites_data["example"], "alice", None, DomainRateLimiter())
    return result["status"], result["ai_analysis"]["explanation"]["reason_codes"]


def answers(control_status):
    def pages(url):
        if url.rsplit("/", 1)[-1] == "alice":
            return landed(url, url, RICH_PROFILE)
        return landed(url, url, html("<p>There is nobody by that name</p>", "Oops"), control_status)
    return pages


@pytest.mark.parametrize("rule, control_status, model, detector, expected", [
    # No rule of its own: the model decides, whatever status the made-up name got.
    (NO_RULE, 200, True, "Maybe", ("Found", ["account_by_comparison"])),
    (NO_RULE, 404, True, "Maybe", ("Found", ["account_by_comparison"])),
    (NO_RULE, 200, False, "Maybe", ("Maybe", [])),
    (NO_RULE, 200, False, "Found", ("Maybe", ["unlike_an_account"])),
    (NO_RULE, 200, None, "Maybe", ("Maybe", [])),
    # An outdated rule: only when the site also refuses the made-up name.
    (STALE_RULE, 404, True, "Maybe", ("Found", ["account_by_comparison"])),
    (STALE_RULE, 200, True, "Maybe", ("Maybe", ["no_rule_evidence", "control_unavailable"])),
    (STALE_RULE, 404, False, "Maybe", ("Maybe", ["no_rule_evidence"])),
    (STALE_RULE, 404, None, "Maybe", ("Maybe", ["no_rule_evidence"])),
])
async def test_catalog_sites(rule, control_status, model, detector, expected, tmp_path, logger):
    chosen = None if model is None else constant_model(model)
    got = await catalog_verdict(definition(**rule), tmp_path, logger, answers(control_status), chosen, detector)
    assert got == expected


async def test_a_blocked_made_up_name_confirms_nobody(tmp_path, logger):
    got = await catalog_verdict(definition(**NO_RULE), tmp_path, logger, answers(403), constant_model(True), "Maybe")
    assert got == ("Maybe", ["control_unavailable"])
