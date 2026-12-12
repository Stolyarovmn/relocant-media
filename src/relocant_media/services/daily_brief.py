"""Small public aggregates for a dated editorial brief."""

from datetime import date, datetime, time, timedelta
from typing import Annotated, Any, Literal, Self, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from relocant_media.domain.roundup_receipt import (
    MAX_MEMBERS,
    ROUNDUP_RECEIPT,
    RoundupProof,
    confirmed_roundup,
)
from relocant_media.scheduler.models import SchedulerRun
from relocant_media.storage.models import EditorialRun, Post, PostSnapshot

LINK_LIMIT = 8
Count = Annotated[int, Field(strict=True, ge=0)]
PositiveId = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]


class Edition(BaseModel):
    status: Literal["sent", "pending", "unconfirmed", "not_scheduled"]
    message_id: PositiveId | None = None

    @model_validator(mode="after")
    def confirmed_receipt(self) -> Self:
        if (self.status == "sent") != (self.message_id is not None):
            raise ValueError("digest receipt and status disagree")
        return self


class PublicationMix(BaseModel):
    standalone: Count
    roundups: Count
    materials: Count
    unclassified: Count

    @model_validator(mode="after")
    def member_count(self) -> Self:
        if not 2 * self.roundups <= self.materials - self.standalone <= MAX_MEMBERS * self.roundups:
            raise ValueError("roundup size outside supported range")
        return self


class PrimaryCycles(BaseModel):
    runs: Annotated[Count, Field(gt=0)]
    runs_with_errors: Count
    processing_errors: Count
    missing_counts: Count
    failed_runs: Count
    last_run_id: PositiveId
    last_errors: Count | None

    @model_validator(mode="after")
    def count_scope(self) -> Self:
        measured = self.runs - self.missing_counts
        if (
            self.runs_with_errors > measured or self.failed_runs > self.runs
            or self.runs_with_errors > self.processing_errors
            or bool(self.processing_errors) != bool(self.runs_with_errors)
            or (self.last_errors is None and not self.missing_counts)
            or (self.last_errors is not None and (
                not measured or self.last_errors > self.processing_errors
                or (not self.last_errors and self.runs_with_errors == measured)
            ))
        ):
            raise ValueError("primary cycle counts disagree")
        return self


class BriefDay(BaseModel):
    local_date: date
    post_count: Count
    message_ids: Annotated[list[PositiveId], Field(max_length=LINK_LIMIT)]
    views: Count | None
    measured_posts: Count
    composition: PublicationMix | None = None
    primary_cycles: PrimaryCycles | None = None
    morning: Edition | None = None
    evening: Edition | None = None

    @model_validator(mode="after")
    def measurement_scope(self) -> Self:
        mix = self.composition
        if (
            len(self.message_ids) > self.post_count
            or len(set(self.message_ids)) != len(self.message_ids)
            or self.measured_posts > self.post_count
            or (self.views is not None) != (self.measured_posts > 0)
            or (mix and mix.standalone + mix.roundups + mix.unclassified != self.post_count)
        ):
            raise ValueError("daily aggregates disagree")
        return self


class BriefSnapshot(BaseModel):
    timezone: str
    days: Annotated[list[BriefDay], Field(max_length=2)]

    @field_validator("timezone")
    @classmethod
    def known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("unknown local timezone") from None
        return value

    @field_validator("days")
    @classmethod
    def unique_days(cls, days: list[BriefDay]) -> list[BriefDay]:
        if len(days) != len({day.local_date for day in days}):
            raise ValueError("duplicate report date")
        return days


def public_daily_brief(value: object) -> dict[str, Any] | None:
    """Only counts, dates and positive public Telegram message identifiers survive."""
    try:
        return BriefSnapshot.model_validate(value).model_dump(mode="json", exclude_unset=True)
    except ValidationError:
        return None


def _composition(messages: dict[int, list[RoundupProof]]) -> PublicationMix:
    standalone = roundups = materials = unclassified = 0
    for message_id, members in messages.items():
        if confirmed_roundup(message_id, members):
            roundups += 1
            materials += len(members)
        elif len(members) == 1 and ROUNDUP_RECEIPT not in members[0].outcome:
            standalone += 1
            materials += 1
        else:
            unclassified += 1
    return PublicationMix(standalone=standalone, roundups=roundups,
                          materials=materials, unclassified=unclassified)


def _primary_cycles(
    session: Session, city: str, *, start: datetime, now: datetime, zone: ZoneInfo,
) -> dict[date, PrimaryCycles]:
    """Сутки по старту запуска. Сбой запуска не равен ошибке обработки материала."""
    days: dict[date, list[tuple[int, bool, int | None]]] = {}
    for row in session.execute(
        select(SchedulerRun.id, SchedulerRun.started_at, SchedulerRun.finished_at,
               SchedulerRun.status, SchedulerRun.details["processing_errors"])
        .where(SchedulerRun.city == city, SchedulerRun.task_type == "editorial_primary",
               SchedulerRun.task_key == f"editorial-primary:{city}",
               SchedulerRun.started_at.between(start, now))
        .order_by(SchedulerRun.started_at, SchedulerRun.id)
    ):
        run_id, started, finished, status, errors = cast(
            tuple[int, datetime, datetime | None, str, object], row,
        )
        done = finished is not None and started <= finished <= now
        count = len(errors) if done and isinstance(errors, list) else None
        days.setdefault(started.astimezone(zone).date(), []).append(
            (run_id, done and status == "failed", count),
        )
    result = {}
    for day, runs in days.items():
        counts = [count for _, _, count in runs if count is not None]
        result[day] = PrimaryCycles(
            runs=len(runs), runs_with_errors=sum(count > 0 for count in counts),
            processing_errors=sum(counts), missing_counts=len(runs) - len(counts),
            failed_runs=sum(failed for _, failed, _ in runs),
            last_run_id=runs[-1][0], last_errors=runs[-1][2],
        )
    return result


def collect_daily_brief(
    session: Session, city: str, *, now: datetime, zone: ZoneInfo,
) -> dict[str, Any]:
    """Use confirmed sends during two local days and the latest view reading for each."""
    today = now.astimezone(zone).date()
    yesterday = today - timedelta(days=1)
    days: dict[date, dict[int, int]] = {yesterday: {}, today: {}}
    proofs: dict[int, list[RoundupProof]] = {}
    sent_after = datetime.combine(yesterday, time.min, zone)
    cycles = _primary_cycles(session, city, start=sent_after, now=now, zone=zone)
    for row in session.execute(
        select(Post.id, Post.telegram_message_id, Post.published_at, Post.title, Post.body,
               EditorialRun.raw_item_id, EditorialRun.outcome)
        .join(EditorialRun, EditorialRun.post_id == Post.id)
        .where(Post.city == city, EditorialRun.delivery_status == "sent",
               Post.telegram_message_id > 0, Post.published_at.between(sent_after, now))
        .order_by(Post.published_at, Post.id)
    ):
        post_id, message_id, sent_at, title, body, raw_id, outcome = cast(
            tuple[int, int | None, datetime | None, str, str, int, dict[str, Any]], row,
        )
        if message_id is None or sent_at is None:
            continue
        if message_id not in proofs:
            days[sent_at.astimezone(zone).date()][message_id] = post_id
        proofs.setdefault(message_id, []).append(RoundupProof(raw_id, title, body, outcome))
    post_ids = [post_id for posts in days.values() for post_id in posts.values()]
    latest_views: dict[int, int] = {}
    if post_ids:
        last_reading = (
            select(PostSnapshot.captured_at)
            .where(PostSnapshot.post_id == Post.id, PostSnapshot.captured_at <= now,
                   PostSnapshot.captured_at >= Post.published_at)
            .order_by(PostSnapshot.captured_at.desc()).limit(1).scalar_subquery()
            .correlate(Post)
        )
        readings = session.execute(
            select(Post.id, PostSnapshot.views).join(
                PostSnapshot,
                (PostSnapshot.post_id == Post.id) & (PostSnapshot.captured_at == last_reading),
            ).where(Post.id.in_(post_ids), PostSnapshot.views >= 0)
        )
        latest_views = {post_id: views for post_id, views in readings}
    measured_days = []
    for calendar_day, posts in days.items():
        views = [latest_views[post_id] for post_id in posts.values() if post_id in latest_views]
        measured_days.append(BriefDay(
            local_date=calendar_day, post_count=len(posts), message_ids=list(posts)[-LINK_LIMIT:],
            composition=_composition({key: proofs[key] for key in posts}),
            primary_cycles=cycles.get(calendar_day),
            views=sum(views) if views else None, measured_posts=len(views),
        ))
    return BriefSnapshot(timezone=zone.key, days=measured_days).model_dump(
        mode="json", exclude_unset=True,
    )
