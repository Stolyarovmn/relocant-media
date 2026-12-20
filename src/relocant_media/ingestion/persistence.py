import hashlib
import json
import re
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from relocant_media.collectors.base import RawItem as CollectedRawItem
from relocant_media.domain.dedup import canonicalize_url, content_sha256
from relocant_media.domain.policy import SOURCE_REPLACED_REASON
from relocant_media.domain.publication_time import same_legacy_publication_time
from relocant_media.ingestion.media_provenance import build_media_provenance
from relocant_media.sources.registry import SourceConfig
from relocant_media.storage.locks import lock_editorial_city
from relocant_media.storage.media_models import RawItemMediaSnapshot
from relocant_media.storage.models import (
    CollectorFailure,
    EditorialRun,
    Post,
    RawItem,
    Source,
    SourceRevision,
)


class ReviewedEvidenceChangedError(ValueError):
    def __init__(self, raw_item_id: int) -> None:
        self.raw_item_id = raw_item_id
        super().__init__(f"reviewed raw item {raw_item_id} changed; new review required")


def source_is_enabled(source: SourceConfig) -> bool:
    return source.extraction.status in {None, "active"}


def sync_source(session: Session, city: str, source: SourceConfig) -> None:
    values = {
        "id": source.id,
        "city": city,
        "name": source.name,
        "url": str(source.url),
        "source_type": source.source_type,
        "trust": Decimal(str(source.trust)),
        "ownership": source.ownership,
        "high_risk": source.policy.high_risk,
        "auto_publish": source.policy.auto_publish,
        "enabled": source_is_enabled(source),
    }
    statement = (sqlite_insert(Source) if session.get_bind().dialect.name == "sqlite"
                 else insert(Source)).values(**values)
    statement = statement.on_conflict_do_update(
        index_elements=["id"],
        set_={key: value for key, value in values.items() if key != "id"},
    )
    session.execute(statement)


def _derived_metadata(item: CollectedRawItem) -> tuple[str, str]:
    canonical_url = item.canonical_url or canonicalize_url(item.url)
    return canonical_url, content_sha256(item.title, item.body)


_DANAS_HEAD = re.compile(
    r"\A(?:(?:(?:[Ff]oto|FOTO):? |Izvor: ).{1,160}? )?([0-9]{1,8}) komentara ")
_DANAS_FOOT = re.compile(
    r" ([0-9]{1,8}) komentara Komentari Odustani od odgovora Ostali komentari \(\1\)\Z")


def unchanged_danas_article(old: str, new: str) -> str | None:
    """Дословное тело между счётчиками, когда изменились только три копии одного числа."""
    a, b = _DANAS_HEAD.match(old), _DANAS_HEAD.match(new)
    if not a or not b or a[1] == b[1]:
        return None
    x, y = _DANAS_FOOT.search(old, a.end()), _DANAS_FOOT.search(new, b.end())
    if (x and y and a[1] == x[1] and b[1] == y[1]
            and old[:a.start(1)] == new[:b.start(1)]
            and old[a.end():x.start()] == new[b.end():y.start()]):
        return old[a.end():x.start()] or None
    return None


def evidence_changed(previous: RawItem, current: CollectedRawItem) -> bool:
    if any(getattr(previous, key) != getattr(current, key)
           for key in ("source_id", "url", "title", "published_at")):
        return True
    if previous.body != current.body and not (
        previous.source_id == "media_danas" and unchanged_danas_article(previous.body, current.body)
    ):
        return True
    return (previous.published_at_precision != current.published_at_precision
            and not same_legacy_publication_time(
                previous.published_at, previous.published_at_precision,
                current.published_at, current.published_at_precision,
            ))


def _referencing_runs(session: Session, raw_item_id: int) -> list[EditorialRun]:
    if session.get_bind().dialect.name == "sqlite":
        # JSONB contains is PostgreSQL-specific. Compare exact integer IDs,
        # preserving secondary-document holds for the bounded local newsroom.
        return [run for run in session.scalars(select(EditorialRun).execution_options(
            populate_existing=True,
        )) if run.raw_item_id == raw_item_id or any(
            isinstance(document, dict) and document.get("raw_item_id") == raw_item_id
            for document in run.evidence.get("documents", [])
        )]
    return list(session.scalars(select(EditorialRun).where(or_(
        EditorialRun.raw_item_id == raw_item_id,
        EditorialRun.evidence["documents"].contains([{"raw_item_id": raw_item_id}]),
    )).execution_options(populate_existing=True)))


def _sqlite_review_index(session: Session) -> dict[int, set[int]]:
    """Ссылки на первичные и дополнительные документы внутри одной заблокированной пачки."""
    index: dict[int, set[int]] = {}
    rows = session.execute(select(EditorialRun.raw_item_id, EditorialRun.evidence)
                           .execution_options(yield_per=256))
    for row in rows:
        primary, evidence = row[0], row[1]
        index.setdefault(primary, set()).add(primary)
        for doc in evidence.get("documents", []):
            related = doc.get("raw_item_id") if isinstance(doc, dict) else None
            if isinstance(related, int) or isinstance(related, float) and related.is_integer():
                index.setdefault(int(related), set()).add(primary)
    return index


def _block_changed_evidence(
    session: Session, raw_item_id: int, *, references: dict[int, set[int]] | None = None,
) -> None:
    # Читаем актуальное решение и квитанцию. В индексе только связи с документами.
    runs = (_referencing_runs(session, raw_item_id) if references is None else
            list(session.scalars(select(EditorialRun).where(
                EditorialRun.raw_item_id.in_(references[raw_item_id])
            ).execution_options(populate_existing=True))))
    for run in runs:
        if run.outcome.get("reason") == SOURCE_REPLACED_REASON:
            continue
        # The new evidence is queued separately. A closed run is not a new owner task.
        if (run.outcome.get("status") == "blocked"
                and isinstance(run.outcome.get("_lifecycle_block"), dict)
                and str(run.outcome.get("reason", "")).startswith("lifecycle_")):
            continue
        post = session.get(Post, run.post_id) if run.post_id else None
        if run.delivery_status == "cancelled" and post is not None and post.status == "rejected":
            continue
        already_sent = run.delivery_status == "sent" or bool(
            post is not None
            and (post.published_at is not None or post.telegram_message_id is not None)
        )
        if already_sent:
            # Source history may evolve after publication. Keep the immutable receipt/outcome
            # of what was actually sent; the new snapshot is handled as a separate revision.
            continue
        run.outcome = {**run.outcome, "status": "human_review",
                       "reason": "source_changed_requires_review"}
        if post is not None and post.published_at is None:
            post.status = "human_review"


def upsert_media_snapshot(
    session: Session,
    raw_item_id: int,
    item: CollectedRawItem,
) -> None:
    source_html, manifest = build_media_provenance(item)
    existing = session.get(RawItemMediaSnapshot, raw_item_id)
    if manifest is None:
        if existing is not None:
            session.delete(existing)
        return

    values = {
        "raw_item_id": raw_item_id,
        "source_page": item.url,
        "source_html": source_html,
        "source_html_sha256": manifest["source_html_sha256"],
        "source_html_bytes": manifest["source_html_bytes"],
        "manifest": manifest,
    }
    statement = (
        sqlite_insert(RawItemMediaSnapshot)
        if session.get_bind().dialect.name == "sqlite"
        else insert(RawItemMediaSnapshot)
    ).values(**values)
    statement = statement.on_conflict_do_update(
        index_elements=["raw_item_id"],
        set_={key: value for key, value in values.items() if key != "raw_item_id"},
    )
    session.execute(statement)


def upsert_raw_items(session: Session, items: list[CollectedRawItem]) -> int:
    cities = session.scalars(select(Source.city).where(
        Source.id.in_({item.source_id for item in items}),
    ).distinct())
    for city in sorted(cities):
        lock_editorial_city(session, city)
    return _upsert_locked(session, items)


def _upsert_locked(
    session: Session, items: list[CollectedRawItem], *,
    references: dict[int, set[int]] | None = None,
) -> int:
    for item in items:
        canonical_url, fingerprint = _derived_metadata(item)
        existing = session.scalar(select(RawItem).where(
            RawItem.source_id == item.source_id, RawItem.external_id == item.external_id,
        ).with_for_update().execution_options(populate_existing=True))
        if existing is not None and (
            existing.id in references if references is not None
            else _referencing_runs(session, existing.id)
        ):
            if evidence_changed(existing, item):
                raise ReviewedEvidenceChangedError(existing.id)
            # Derived metadata is safe to backfill: it is deterministic from the exact
            # evidence already reviewed and does not change the evidence snapshot itself.
            # Media provenance is intentionally frozen once any editorial run references
            # the raw item, so a later page fetch cannot rewrite reviewed visual context.
            existing.canonical_url = canonical_url
            existing.content_sha256 = (fingerprint if existing.body == item.body
                                       else content_sha256(existing.title, existing.body))
            continue
        # До записи запоминаем только хеш проверяемой версии той же статьи.
        # Для документов, упомянутых в редакционных решениях, выше действует заморозка.
        previous = None
        if (existing is not None and existing.url == item.url
                and existing.canonical_url == canonical_url
                and existing.published_at == item.published_at
                and existing.published_at_precision == item.published_at_precision
                and (existing.title, existing.body) != (item.title, item.body)
                and item.title.strip() and item.body.strip()):
            from relocant_media.services.material_lifecycle import _fingerprint

            previous = _fingerprint(existing)
        values = {
            "source_id": item.source_id,
            "external_id": item.external_id,
            "url": item.url,
            "canonical_url": canonical_url,
            "content_sha256": fingerprint,
            "title": item.title,
            "body": item.body,
            "published_at": item.published_at,
            "published_at_precision": item.published_at_precision,
        }
        statement = (sqlite_insert(RawItem) if session.get_bind().dialect.name == "sqlite"
                     else insert(RawItem)).values(**values)
        statement = statement.on_conflict_do_update(
            index_elements=["source_id", "external_id"],
            set_={
                "url": item.url,
                "canonical_url": canonical_url,
                "content_sha256": fingerprint,
                "title": item.title,
                "body": item.body,
                "published_at": item.published_at,
                "published_at_precision": item.published_at_precision,
            },
        )
        session.execute(statement)
        persisted = session.scalar(select(RawItem).where(
            RawItem.source_id == item.source_id,
            RawItem.external_id == item.external_id,
        ))
        if persisted is None:
            raise RuntimeError("raw item upsert did not materialize a row")
        upsert_media_snapshot(session, persisted.id, item)
        if previous is not None:
            from relocant_media.services.material_lifecycle import refresh_unstarted_media

            # Core upsert не обновляет уже прочитанный ORM-объект.
            session.refresh(persisted)
            refresh_unstarted_media(session, persisted, previous=previous, now=datetime.now(UTC))
    return len(items)


def capture_collected_batch(
    session: Session, items: list[CollectedRawItem],
) -> tuple[int, int]:
    """Caller commits the entire batch; changes are queued, never approved here."""
    # Acquire all city locks in a stable order before taking any raw-item locks.
    cities = session.scalars(select(Source.city).where(
        Source.id.in_({item.source_id for item in items}),
    ).distinct())
    for city in sorted(cities):
        lock_editorial_city(session, city)
    # В этой транзакции состав ссылок не меняется. Следующая пачка строит новый индекс.
    references = (_sqlite_review_index(session)
                  if items and session.get_bind().dialect.name == "sqlite" else None)
    written = review_required = 0
    for item in items:
        try:
            written += _upsert_locked(session, [item], references=references)
        except ReviewedEvidenceChangedError as error:
            evidence = {
                "source_id": item.source_id, "article_id": item.external_id,
                "url": item.url, "title": item.title, "body": item.body,
                "published_at_precision": item.published_at_precision,
                "published_at": (item.published_at.astimezone(UTC).isoformat()
                                 if item.published_at is not None else None),
            }
            encoded = json.dumps(evidence, ensure_ascii=False, sort_keys=True,
                                 separators=(",", ":"))
            statement = (sqlite_insert(SourceRevision)
                         if session.get_bind().dialect.name == "sqlite" else insert(SourceRevision))
            session.execute(statement.values(
                raw_item_id=error.raw_item_id,
                snapshot_sha256=hashlib.sha256(encoded.encode()).hexdigest(),
                evidence=evidence,
            ).on_conflict_do_nothing(index_elements=["raw_item_id", "snapshot_sha256"]))
            _block_changed_evidence(session, error.raw_item_id, references=references)
            review_required += 1
    return written, review_required


def record_collector_failure(
    session: Session,
    source: SourceConfig,
    error: Exception,
) -> None:
    if isinstance(error, ReviewedEvidenceChangedError):
        _block_changed_evidence(session, error.raw_item_id)
    session.add(
        CollectorFailure(
            source_id=source.id,
            strategy=source.extraction.strategy,
            error_type=type(error).__name__,
            message=str(error),
        )
    )
