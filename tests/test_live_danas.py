"""При повторном чтении статьи проверяем всё, кроме трёх копий счётчика комментариев."""

from datetime import UTC, datetime, timedelta

import pytest
from test_editorial_package import parse
from test_independent_reviews import media_package
from test_selection_quality import brief

from relocant_media.ai.diagnostics import ReviewEvidenceChanged
from relocant_media.ai.independent_reviews import require_unchanged_review_sources
from relocant_media.ai.models import EvidenceDocument
from relocant_media.collectors.base import RawItem
from relocant_media.domain.city_profile import load_city_profile
from relocant_media.ops import server_cycle
from relocant_media.services.owner_review import _assert_live_documents

ARTICLE = "Bez vode će biti deo Zvezdare od 08 do 18 časova."
LINK = {"source_id": "media_danas", "url": "https://www.danas.rs/vesti/primer/"}
WHEN = datetime(2026, 12, 18, 10, tzinfo=UTC)


def body(n):
    return (f"Foto: Primer {n} komentara {ARTICLE} Danas . {n} komentara "
            f"Komentari Odustani od odgovora Ostali komentari ({n})")


def package_data():
    value = media_package().model_dump(mode="json")
    value["source_id"] = LINK["source_id"]
    for doc in (value["evidence"], value["event"]["documents"][0]):
        doc.update(**LINK, body=body(0), published_at=WHEN.isoformat(),
                   published_at_precision="instant")
    proof = EvidenceDocument(**LINK, title=value["evidence"]["title"], body=ARTICLE)
    selection = brief(load_city_profile("belgrade"), proof)
    value["outcome"]["ranking"]["selection"] = selection.model_dump(mode="json")
    value["outcome"]["claims"]["claims"][0]["citations"][0].update(LINK)
    for review in value["reviews"]:
        review["source_id"] = LINK["source_id"]
        for segment in (review.get("facts_check") or {}).get("segments", []):
            for citation in segment["citations"]:
                citation.update(LINK)
    return value


def fetch(monkeypatch, package, **changes):
    live = dict(package.evidence.model_dump(), external_id="example", body=body(12))
    live.update(changes)

    async def article(source, url, client):
        return RawItem(**live)

    monkeypatch.setattr(server_cycle, "fetch_public_article", article)
    return server_cycle.fetch_documents(package)


def test_live_check_accepts_only_matching_danas_counters(monkeypatch):
    package = parse(package_data())
    original = package.model_dump_json()
    documents = fetch(monkeypatch, package)
    require_unchanged_review_sources(package.event.documents, documents)
    _assert_live_documents(package, documents)
    assert documents[0].body == body(0)
    assert package.model_dump_json() == original


@pytest.mark.parametrize("changes", [
    {"body": body(12).replace("18 časova", "19 časova")},
    {"body": body(12).replace("Primer", "Novo")},
    {"body": body(12).replace("(12)", "(14)")},
    {"body": body(12).replace("12 komentara", "11 komentara", 1)},
    {"body": body(12) + " Dopuna."},
    {"title": "Nova vest"}, {"url": LINK["url"] + "drugo/"},
    {"source_id": "media_nova"}, {"published_at": WHEN + timedelta(minutes=1)},
    {"published_at_precision": "day"},
])
def test_live_check_still_blocks_changes(monkeypatch, changes):
    package = parse(package_data())
    actual = fetch(monkeypatch, package, **changes)
    with pytest.raises(ReviewEvidenceChanged):
        require_unchanged_review_sources(package.event.documents, actual)


@pytest.mark.parametrize("case", ["selection", "claim", "review", "other_source", "owner", "host"])
def test_no_exception_for_unverified_citations_or_sources(monkeypatch, case):
    data = package_data()
    if case == "selection":
        data["outcome"]["ranking"]["selection"]["evidence_refs"][0]["quote"] = "0 komentara"
    if case == "claim":
        data["outcome"]["claims"]["claims"][0]["citations"][0]["quote"] = "Foto: Primer"
    if case == "review":
        data["reviews"][0]["facts_check"]["segments"][0]["citations"][0]["quote"] = "0 komentara"
    if case == "other_source":
        data["outcome"]["claims"]["claims"][0]["citations"][0]["source_id"] = "media_nova"
    if case == "owner":
        data["event"]["documents"][0]["ownership"] = "official"
    if case == "host":
        for doc in (data["evidence"], data["event"]["documents"][0]):
            doc["url"] = "https://www.danas.rs.example/primer/"
    package = parse(data)
    assert fetch(monkeypatch, package)[0].body == body(12)
