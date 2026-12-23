"""Profile details, the owner's own links, and following them."""

import csv
import json
import os

import pytest
from test_control import sites  # noqa: F401 - the fixture is used by name
from test_new_features import _profile_result, _report
from test_scanner import make_scanner
from test_site_rules import definition, html, landed, verdict

from aliens_eye.core.analyzer import FeatureExtractor
from aliens_eye.core.correlate import Profile, cluster_profiles, profiles_from_report
from aliens_eye.core.expand import describe_lead, find_leads, follow_links
from aliens_eye.core.exporter import ResultsExporter
from aliens_eye.core.profile import (
    confirm_links,
    details_brief,
    details_line,
    iso_date,
    web_address,
    written_count,
)
from aliens_eye.core.report import ReportError, summarize_report, validate_report
from aliens_eye.core.site_rules import json_profile


def read(body, username="alice", head="", url="https://site.example/alice"):
    page = f"<html><head>{head}</head><body>{body}</body></html>"
    return FeatureExtractor().extract(page, url, username, "site", 200, 0.1, {}, 0).signals["profile"]


# --- values ---------------------------------------------------------------


@pytest.mark.parametrize("value, expected", [
    ("2019-03-12T08:00:00.123Z", "2019-03-12"), (1552377600, "2019-03-12"), ("1552377600000", "2019-03-12"),
    ("0001-01-01T00:00:00Z", ""), ("2999-01-01", ""), ("2019-13-45", ""), ("soon", ""), (True, ""), (0, ""), (None, ""),
])
def test_iso_date(value, expected):
    assert iso_date(value) == expected


@pytest.mark.parametrize("text, expected", [
    ("48", 48), ("1,234", 1234), ("1.234", 1234), ("12.5K", 12500), ("3M", 3_000_000), ("1.5", None), ("x", None), ("0", 0),
])
def test_written_count(text, expected):
    assert written_count(text) == expected


@pytest.mark.parametrize("value, expected", [
    ("example.org", "https://example.org"), ("http://a.example/x", "http://a.example/x"),
    ("javascript:alert(1)", ""), ("https://user:pw@a.example", ""), ("my site", ""), ("localhost", ""), (None, ""),
])
def test_web_address(value, expected):
    assert web_address(value) == expected


# --- a site's JSON answer -------------------------------------------------


def test_the_fullest_record_of_the_user_supplies_the_details():
    answer = {
        "users": [{"username": "alice", "name": "A"}, {"username": "moderator", "location": "Elsewhere"}],
        "user": {
            "username": "Alice", "name": "Alice A", "bio_raw": "I <b>paint</b> &amp; row", "location": "Oslo",
            "website": "https://alice.example", "created_at": "2015-02-03T00:00:00Z", "last_seen_at": "2026-01-02T00:00:00Z",
            "avatar_template": "/user_avatar/x/alice/{size}/1.png",
        },
    }
    profile = json_profile(json.dumps(answer), "alice", "https://forum.example/u/alice")
    assert profile["name"] == "Alice A" and profile["bio"] == "I paint & row"
    assert profile["avatar"] == "https://forum.example/user_avatar/x/alice/240/1.png"
    assert profile["details"] == {
        "joined": "2015-02-03", "last_seen": "2026-01-02", "location": "Oslo", "website": "https://alice.example",
    }
    assert profile["links"] == [{"url": "https://alice.example", "source": "website", "own": True}]


def test_a_generated_letter_picture_is_nobodys():
    answer = {"username": "alice", "avatar_template": "/letter_avatar_proxy/v4/letter/a/8c91f0/{size}.png"}
    profile = json_profile(json.dumps(answer), "alice", "https://forum.example/u/alice")
    assert profile["avatar"] == "" and profile["field_sources"]["avatar"] == "missing"


def test_verified_links_and_counts_of_a_fediverse_account():
    answer = {
        "username": "alice", "followers_count": 0, "following_count": 12, "statuses_count": 3400,
        "note": '<p>Hi, see <a href="https://news.example/post">this</a></p>',
        "fields": [{"name": "Code", "value": '<a href="https://github.com/alice-dev" rel="me nofollow">x</a>'}],
    }
    profile = json_profile(json.dumps(answer), "alice", "https://social.example/@alice")
    assert profile["details"] == {"followers": 0, "following": 12, "posts": 3400}
    assert [link["url"] for link in profile["links"]] == ["https://github.com/alice-dev"]


def test_an_answer_about_nobody_so_called_is_still_no_profile():
    assert json_profile('{"user": {"username": "bob", "location": "Oslo"}}', "alice", "https://x.example") is None


# --- an HTML page ---------------------------------------------------------


@pytest.mark.parametrize("text, expected", [
    ("<p>Joined <b>March 2019</b></p>", "2019-03"), ("Member since: 2012", "2012"), ("Joined Dec 25, 2011", "2011-12-25"),
    ("Registered 3 May 2020", "2020-05-03"), ("Joined on 2023-06-14", "2023-06-14"),
    ("Joined 2011. Posts", "2011"), ("Joined 01/02/2020", None), ("Joined 2019 bob Joined 2020", None), ("Joined the club", None),
    ("<script>var x = 'Joined 2019'</script>", None),
])
def test_the_join_date_as_the_page_writes_it(text, expected):
    assert read(text)["details"].get("joined") == expected


@pytest.mark.parametrize("text, expected", [
    ("1,234 Followers, 56 Following", {"followers": 1234, "following": 56}),
    ("<dl><dt>Followers</dt><dd>12.5K</dd></dl>", {"followers": 12500}),
    ("1 follower", {"followers": 1}),
    ("Posts 48 Followers 120", {}),                                   # either number could be meant
    ("9 followers and bob has 12 followers", {}),
    ("Joined September 27, 2017 Following", {"joined": "2017-09-27"}),
])
def test_counts_only_when_they_can_be_read_one_way(text, expected):
    assert read(text)["details"] == expected


def test_structured_data_counts_only_for_the_page_owner():
    person = {
        "@type": "Person", "name": "Alice A", "alternateName": "@alice", "sameAs": ["https://github.com/alice-dev"],
        "homeLocation": {"@type": "Place", "address": {"addressLocality": "Oslo", "addressCountry": "NO"}},
        "interactionStatistic": {"interactionType": "https://schema.org/FollowAction", "userInteractionCount": 7},
    }

    def with_data(data):
        return read("", head=f'<script type="application/ld+json">{json.dumps(data)}</script>')

    profile = with_data({"@type": "ProfilePage", "dateCreated": "2020-01-02", "mainEntity": person})
    assert profile["details"] == {"joined": "2020-01-02", "location": "Oslo, NO", "followers": 7}
    assert profile["links"] == [{"url": "https://github.com/alice-dev", "source": "json_ld", "own": False}]
    assert with_data(person)["details"]["location"] == "Oslo, NO"
    assert with_data({"@type": "Article", "author": {**person, "name": "Bob", "alternateName": "bob"}})["links"] == []


def test_links_the_site_puts_on_every_page_are_not_the_owners():
    footer = '<a rel="me" href="https://mastodon.social/@thesite">us</a><p>Member since 2001</p>'
    profile = read(f'<a rel="me" href="https://github.com/alice-dev">code</a>{footer}')
    assert {link["own"] for link in profile["links"]} == {False}
    confirm_links(profile, read(f"No such user{footer}", "zq12"))
    assert profile["links"] == [{"url": "https://github.com/alice-dev", "source": "rel_me", "own": True}]
    assert profile["details"] == {}


async def test_a_catalog_scan_confirms_links_against_the_made_up_user(tmp_path, logger):
    footer = '<a rel="me" href="https://mastodon.social/@thesite">us</a>'
    site = definition(probe_url=None, presence=["profile-card"], absence=["no-such-member"])

    def pages(url):
        if url.endswith("/alice"):
            return landed(url, url, html(
                f'<div class="profile-card">alice, 9 followers <a rel="me" href="https://github.com/alice-dev">x</a></div>{footer}'))
        return landed(url, url, html(f"<p>no-such-member</p>{footer}"), 404)

    result, _ = await verdict(site, tmp_path, logger, pages)
    profile = result["ai_analysis"]["signals"]["profile"]
    assert result["status"] == "Found" and profile["details"] == {"followers": 9}
    assert [(link["url"], link["own"]) for link in profile["links"]] == [("https://github.com/alice-dev", True)]


# --- where a profile leads ------------------------------------------------


def hit(site="github", username="alice", status="Found", bio="", links=(), **details):
    result = _profile_result(site, username, status=status, bio=bio)
    result["ai_analysis"]["signals"]["profile"].update(
        links=[{"url": url, "source": "rel_me", "own": own} for url, own in links], details=details,
    )
    return result


def test_own_links_and_mentions_are_told_apart():
    results = {"alice": [
        hit(bio="photo by @bob, mail me at alice@corp.example", links=[("https://gitlab.com/alice-dev", True)]),
        hit("reddit", bio="@carol", status="Maybe"),
        hit("devto", links=[("https://gitlab.com/Alice-Dev", True), ("https://gitlab.com/ALICE", True)]),
    ]}
    own, mention = find_leads(results)
    assert (own["username"], own["kind"], len(own["via"])) == ("alice-dev", "own", 2)
    assert describe_lead(own) == "linked as their own account from github, devto"
    assert (mention["username"], mention["kind"]) == ("bob", "mention")


def test_an_unconfirmed_link_is_only_a_suggestion():
    (lead,) = find_leads({"alice": [hit(links=[("https://gitlab.com/someone", False)])]})
    assert lead["kind"] == "mention"


class FakeScanner:
    def __init__(self, links):
        self.links, self.searched = links, []

    async def scan_all_sites(self, username):
        self.searched.append(username)
        return [hit(username=username, links=[(url, True) for url in self.links.get(username, [])])]


async def test_following_stops_at_the_depth_and_the_limit():
    links = {"b1": ["https://gitlab.com/c1", "https://gitlab.com/alice"], "c1": ["https://gitlab.com/d1"]}

    def start():
        return {"alice": [hit(bio="@stranger", links=[("https://gitlab.com/b1", True), ("https://gitlab.com/b2", True)])]}

    scanner = FakeScanner(links)
    assert await follow_links(scanner, start(), depth=0) == [] and scanner.searched == []
    await follow_links(scanner, start(), depth=1)
    assert scanner.searched == ["b1", "b2"]
    scanner = FakeScanner(links)
    results = start()
    followed = await follow_links(scanner, results, depth=9)
    assert scanner.searched == ["b1", "b2", "c1", "d1"] and set(results) == {"alice", *scanner.searched}
    assert all(lead["searched"] for lead in followed)
    scanner = FakeScanner(links)
    await follow_links(scanner, start(), depth=9, limit=1)
    assert scanner.searched == ["b1"]


# --- in reports -----------------------------------------------------------


@pytest.fixture
def results():
    return {"alice": [hit(
        bio="@bob", links=[("https://gitlab.com/alice-dev", True)], joined="2019-03", location="=cmd()", followers=1234,
    )]}


def test_details_and_leads_reach_every_report(results, tmp_path):
    exporter = ResultsExporter(tmp_path)
    paths = {p.suffix: p for p in exporter.save_results("alice", "basic", results, ["all", "mermaid"])}
    saved = json.loads(paths[".json"].read_text(encoding="utf-8"))
    validate_report(saved)
    assert [(lead["username"], lead["searched"]) for lead in saved["leads"]] == [("alice-dev", False), ("bob", False)]
    for suffix in (".html", ".md"):
        text = paths[suffix].read_text(encoding="utf-8")
        assert "1,234 followers" in text and "linked as their own account from github" in text
    with paths[".csv"].open(encoding="utf-8", newline="") as handle:
        (row,) = csv.DictReader(handle)
    assert row["joined"] == "2019-03" and row["own_links"] == "https://gitlab.com/alice-dev"
    assert row["location"] == "'=cmd()"                 # not a formula when opened in a spreadsheet
    graph = paths[".mmd"].read_text(encoding="utf-8")
    assert "links-to" in graph and "alice-dev" in graph and "bob" not in graph
    summary = summarize_report(saved)
    assert summary["profiles"][0]["followers"] == 1234 and summary["leads"][0]["kind"] == "own"


def test_a_followed_username_says_where_it_came_from(results, tmp_path):
    (lead, _) = find_leads(results)
    results["alice-dev"] = [hit(username="alice-dev")]
    report = ResultsExporter(tmp_path).report_dict("alice", "basic", results, [{**lead, "searched": True}])
    assert report["variations"]["alice-dev"]["scan_info"]["linked_from"] == "linked as their own account from github"
    assert [lead["searched"] for lead in report["leads"]] == [True, False]


@pytest.mark.parametrize("profile", [{"details": []}, {"details": {"joined": []}}, {"links": ["x"]}, {"links": [{"url": 1}]}])
def test_malformed_details_are_refused(profile):
    info = {"status": "Found", "ai_analysis": {"signals": {"profile": profile}}}
    with pytest.raises(ReportError):
        validate_report({"variations": {"alice": {"sites": {"x": info}}}})


def test_details_line():
    details = {"followers": 1200, "joined": "2019", "location": "Oslo", "posts": 0}
    assert details_line({"details": details}) == "joined 2019 | Oslo | 1,200 followers | 0 posts"
    assert details_line({}) == ""
    assert details_brief({"details": {**details, "followers": 382_399}}) == "since 2019\nOslo\n382K followers"
    assert details_brief({"details": {"followers": 0}}) == ""


def test_the_terminal_table_shows_details_and_still_fits(results):
    from rich.console import Console

    from aliens_eye.utils.console import build_results_table, render_leads

    console = Console(width=80, record=True, file=open(os.devnull, "w", encoding="utf-8"))
    console.print(build_results_table(results["alice"]))
    render_leads(console, find_leads(results))
    text = console.export_text()
    assert "since 2019" in text and "0.10s" in text and max(map(len, text.splitlines())) <= 80
    assert "alice-dev  linked as their own account from github" in text and "maybe somebody else" in text


# --- the same person ------------------------------------------------------


def person(site, **fields):
    fields = {"name": "", "bio": "", "avatar": "", "url": f"https://{site}.example/alice", **fields}
    return Profile("alice", site, status="Found", **fields)


def reasons(*profiles):
    return [cluster["reasons"] for cluster in cluster_profiles(list(profiles))]


def test_a_link_to_the_other_profile_ties_them():
    assert reasons(person("a", own_links={"http://www.b.example/alice/"}), person("b")) == [["own-link"]]


def test_the_same_website_ties_two_profiles_but_a_front_page_does_not():
    assert reasons(person("a", own_links={"https://alice.page"}), person("b", own_links={"http://alice.page/"})) == [["shared-link"]]
    assert reasons(person("a", own_links={"https://github.com"}), person("b", own_links={"https://github.com/"})) == []


def test_a_common_name_needs_the_location_too():
    others = [person(f"s{i}", name="Alex Smith") for i in range(6)]
    assert reasons(*others) == []
    pair = [person("site1", name="Alex Smith", location="Oslo, Norway"), person("site2", name="Alex Smith", location="oslo norway")]
    assert reasons(*others, *pair) == [["name+location"]]


def test_the_report_supplies_links_and_location():
    (profile,) = profiles_from_report(_report({"alice": [hit(links=[("https://x.example/a", True), ("https://y.example/b", False)], location="Oslo")]}))
    assert profile.own_links == {"https://x.example/a"} and profile.location == "Oslo"


# --- end to end -----------------------------------------------------------


async def test_a_plain_scan_confirms_links_too(sites, tmp_path, logger, found_html):  # noqa: F811
    scanner = make_scanner({"honest": f"{sites.base}/honest/{{}}"}, tmp_path, logger)
    (result,) = await scanner.scan_all_sites("torvalds")
    assert result["ai_analysis"]["signals"]["profile"]["details"] == {"followers": 1000, "joined": "2011"}
