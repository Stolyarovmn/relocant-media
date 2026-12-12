"""Explicitly enabled, at-most-once delivery of reviewed channel packages."""

import hashlib
import json
from datetime import UTC, datetime
from typing import cast

import httpx
from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from relocant_media.ai.package import EditorialPackage, canonical_json
from relocant_media.ai.pipeline import EditorialPipeline
from relocant_media.bot.media_publisher import MediaBot, publish_media
from relocant_media.bot.publisher import Publisher
from relocant_media.bot.transport import TelegramAPIError
from relocant_media.domain.channel_targets import APPROVED_CHANNEL_ID as APPROVED_CHANNEL_ID
from relocant_media.domain.channel_targets import (
    APPROVED_CHANNELS_BY_CITY as APPROVED_CHANNELS_BY_CITY,
)
from relocant_media.domain.event_map_policy import event_map_review_reason
from relocant_media.domain.pacing import MIN_GAP
from relocant_media.domain.presentation import valid_title_presentation
from relocant_media.services.editorial import (
    DeliveryBlockedError,
    DeliveryResult,
    EditorialService,
    PublishedTransportDuplicate,
)
from relocant_media.services.flight_review import guard_flight_delivery
from relocant_media.services.followup import revision_reply_target
from relocant_media.services.production_media import (
    PreparedProductionMedia,
    prepare_production_media,
)
from relocant_media.services.reader_publication import public_reader_material
from relocant_media.services.reader_reports import (
    is_reader_report_source,
    reader_report_delivery_reason,
)
from relocant_media.services.rich_delivery import (
    PreparedNativeMessage,
    RichMessageBot,
    prepare_native_transport,
    rich_receipt,
    send_native_message,
)
from relocant_media.storage.locks import lock_editorial_city
from relocant_media.storage.models import EditorialRun, Post, RawItem, Source, Submission

CHANNEL_RESERVATION = "_channel_delivery_started_at"


def _failure_kind(error: BaseException) -> str:
    # Сообщение исключения и адрес Bot API могут содержать секреты.
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    if isinstance(error, (httpx.HTTPStatusError, TelegramAPIError)):
        return "telegram_response"
    if isinstance(error, httpx.RequestError):
        return "transport"
    if isinstance(error, DeliveryBlockedError):
        return "invalid_receipt"
    return "other" if isinstance(error, Exception) else "interrupted"


def recent_channel_reservation(session: Session, city: str, now: datetime) -> bool:
    cutoff = (now - MIN_GAP).astimezone(UTC).isoformat()
    return session.scalar(select(EditorialRun.raw_item_id).join(
        RawItem, RawItem.id == EditorialRun.raw_item_id,
    ).join(Source, Source.id == RawItem.source_id).where(
        Source.city == city, EditorialRun.delivery_status.in_(("sending", "uncertain")),
        EditorialRun.outcome[CHANNEL_RESERVATION].as_string() > cutoff,
    ).limit(1)) is not None


def _media_receipt(
    prepared: PreparedProductionMedia,
    *,
    state: str,
    message_ids: list[int] | None = None,
) -> dict[str, object]:
    return {
        "state": state,
        "release_id": prepared.release.release_id,
        "release_sha256": prepared.release_sha256,
        "asset_sha256": [asset.sha256 for asset in prepared.release.assets],
        "planned_message_count": len(prepared.uploads),
        "message_ids": message_ids or [],
    }


async def preview_reviewed_package(
    session: Session, run: EditorialRun, post: Post, city: str,
) -> tuple[EditorialPackage, str, DeliveryResult]:
    """Check the exact reviewed package and current evidence before any send claim."""
    if "_package" not in run.outcome:
        raise DeliveryBlockedError("reviewed event package is required")
    package = EditorialPackage.model_validate_json(json.dumps(run.outcome["_package"]))
    if package.raw_item_id != run.raw_item_id or package.city != city:
        raise DeliveryBlockedError("reviewed package identity does not match")
    if package.version != 2 or any(review.verdict != "approve" for review in package.reviews):
        raise DeliveryBlockedError("two event bundle approvals are required")
    if not valid_title_presentation(post.title):
        raise DeliveryBlockedError("title presentation does not match channel mode")
    if reason := event_map_review_reason(
        package.presentation, package.outcome.ranking.category, post.title, post.body,
        current_delivery=True, city=city,
    ):
        raise DeliveryBlockedError(reason)
    package_sha256 = hashlib.sha256(
        canonical_json(package.model_dump(mode="json")).encode()
    ).hexdigest()
    if run.outcome.get("_package_sha256") != package_sha256:
        raise DeliveryBlockedError("reviewed package fingerprint does not match")
    service = EditorialService(session, cast(EditorialPipeline, None))
    return package, package_sha256, await service.deliver(run.raw_item_id, dry_run=True)


async def deliver_reviewed(
    session: Session, raw_item_id: int, publisher: Publisher, *,
    target_channel_id: int, enabled: bool = False,
) -> DeliveryResult:
    """Dedicated session and caller-injected target adapter; no staging bypass."""
    if enabled is not True:
        raise DeliveryBlockedError("channel delivery is disabled")
    if type(target_channel_id) is not int:
        raise DeliveryBlockedError("channel target is not approved")
    prepared_media: PreparedProductionMedia | None = None
    media_bot: MediaBot | None = None
    rich_bot: RichMessageBot | None = None
    rich_message: PreparedNativeMessage | None = None
    try:
        city = session.scalar(select(Source.city).join(
            RawItem, RawItem.source_id == Source.id,
        ).where(RawItem.id == raw_item_id))
        if city is None:
            raise DeliveryBlockedError("raw item/source does not exist")
        if APPROVED_CHANNELS_BY_CITY.get(city) != target_channel_id:
            raise DeliveryBlockedError("channel target is not approved for source city")
        lock_editorial_city(session, city)
        run = session.get(EditorialRun, raw_item_id, populate_existing=True)
        post = (session.get(Post, run.post_id, populate_existing=True)
                if run and run.post_id else None)
        if run is None or post is None:
            raise DeliveryBlockedError("reviewed post is missing")
        if run.delivery_status == "sent":
            if (type(post.telegram_message_id) is not int or post.telegram_message_id <= 0
                    or run.staging_message_id is not None):
                raise DeliveryBlockedError("channel receipt requires manual reconciliation")
            result = DeliveryResult("sent", "", post.telegram_message_id)
            session.commit()
            return result
        from relocant_media.services.material_lifecycle import (
            LifecycleBlockedError,
            confirm_transport_duplicate,
            ensure_not_terminal,
        )

        try:
            ensure_not_terminal(session, raw_item_id, now=datetime.now(UTC))
        except LifecycleBlockedError as error:
            raise DeliveryBlockedError(str(error)) from error
        if (run.delivery_status != "pending" or post.telegram_message_id is not None
                or run.staging_message_id is not None):
            raise DeliveryBlockedError("delivery outcome requires manual reconciliation")
        if "_reader_submission_id" in run.outcome:
            sid = run.outcome["_reader_submission_id"]
            submission = session.get(Submission, sid) if type(sid) is int and sid > 0 else None
            if (submission is None or submission.payload.get("reader_intake") is not True
                    or raw_item_id not in submission.payload.get("raw_item_ids", [])):
                raise DeliveryBlockedError("reader material provenance is missing")
            owner = submission.payload.get("reader_resolution", {}).get("owner_notice", {})
            try:
                material = public_reader_material(
                    submission.payload, target_channel_id=target_channel_id,
                    owner_user_id=owner.get("chat_id"),
                )
            except ValueError as error:
                raise DeliveryBlockedError(str(error)) from error
            raw = session.get(RawItem, raw_item_id)
            raw_source = session.get(Source, raw.source_id) if raw is not None else None
            if raw is not None and raw_source is not None and is_reader_report_source(raw_source):
                if reason := reader_report_delivery_reason(
                        submission, raw, title=post.title, body=post.body):
                    raise DeliveryBlockedError(reason)
            if material["credit"] and material["credit"] not in post.body:
                raise DeliveryBlockedError("reader-selected credit is missing from reviewed text")
            r = submission.payload["reader_publication"]
            if r["signature"]["mode"] == "anonymous" and (
                r.get("available_username") and r["available_username"] in post.body
            ):
                raise DeliveryBlockedError("anonymous reader profile must not appear in the post")
        try:
            package, package_sha256, preview = await preview_reviewed_package(
                session, run, post, city,
            )
        except PublishedTransportDuplicate as error:
            if not confirm_transport_duplicate(
                session, raw_item_id, error.post_id, now=datetime.now(UTC),
            ):
                raise DeliveryBlockedError(str(error)) from error
            session.commit()
            raise
        try:
            prepared_media = prepare_production_media(
                raw_item_id=raw_item_id,
                post_id=post.id,
                editorial_package_sha256=package_sha256,
                target_channel_id=target_channel_id,
                editorial_text=preview.text,
                now=datetime.now(UTC),
            )
        except ValueError as error:
            raise DeliveryBlockedError("reviewed production media bundle is invalid") from error
        try:
            native = prepare_native_transport(
                package, publisher, prepared_media, editorial_text=preview.text)
        except ValueError as error:
            raise DeliveryBlockedError(str(error)) from error
        try:
            reply_to = revision_reply_target(session, raw_item_id, city)
        except ValueError as error:
            raise DeliveryBlockedError("linked publication requires reconciliation") from error
        guard_flight_delivery(session, post, reply_to=reply_to, now=datetime.now(UTC))
        reply_publisher = getattr(publisher, "publish_followup", None)
        if reply_to is not None and native is None and (
            prepared_media is not None or not callable(reply_publisher)
        ):
            raise DeliveryBlockedError("follow-up requires a reply-capable publisher")
        if native is not None:
            rich_bot, rich_message = native
            run.outcome = {**run.outcome,
                           "_rich_delivery": rich_receipt(rich_message, state="sending")}
        if prepared_media is not None:
            if rich_message is None:
                candidate_bot = getattr(publisher, "bot", None)
                if (
                    candidate_bot is None
                    or not callable(getattr(candidate_bot, "send_photo", None))
                    or not callable(getattr(candidate_bot, "send_media_group", None))
                ):
                    raise DeliveryBlockedError(
                        "production publisher does not support reviewed media",
                    )
                media_bot = cast(MediaBot, candidate_bot)
            run.outcome = {
                **run.outcome,
                "_media_delivery": _media_receipt(prepared_media, state="sending"),
            }
        run.outcome = {**run.outcome, CHANNEL_RESERVATION: datetime.now(UTC).isoformat()}
        claimed = cast(CursorResult[object], session.execute(update(EditorialRun).where(
            EditorialRun.raw_item_id == raw_item_id,
            EditorialRun.delivery_status == "pending",
        ).values(delivery_status="sending")))
        if claimed.rowcount != 1:
            raise DeliveryBlockedError("delivery claim failed")
        session.commit()
    except BaseException:
        session.rollback()
        raise
    message_ids: list[int] | None = None
    try:
        if rich_message is not None:
            assert rich_bot is not None
            message_id = await send_native_message(rich_bot, target_channel_id, rich_message,
                                                   reply_to=reply_to)
            if prepared_media is not None:
                message_ids = [message_id]
        elif prepared_media is None:
            if reply_to is not None and callable(reply_publisher):
                message_id = await reply_publisher(preview.text, reply_to)
            else:
                message_id = await publisher.publish(preview.text)
            if type(message_id) is not int or message_id <= 0:
                raise DeliveryBlockedError("publisher returned an invalid receipt")
        else:
            assert media_bot is not None
            message_ids = await publish_media(
                media_bot,
                target_channel_id,
                prepared_media.caption,
                prepared_media.uploads,
                formatted=True,
            )
            if (
                len(message_ids) != len(prepared_media.uploads)
                or len(set(message_ids)) != len(message_ids)
                or any(type(value) is not int or value <= 0 for value in message_ids)
            ):
                raise DeliveryBlockedError("media publisher returned an invalid receipt")
            message_id = message_ids[0]
    except BaseException as error:
        current = session.get(EditorialRun, raw_item_id, populate_existing=True)
        if current is not None:
            current.delivery_status = "uncertain"
            current.outcome = {**current.outcome, "_delivery_failure": _failure_kind(error)}
            if rich_message is not None:
                current.outcome = {**current.outcome,
                                   "_rich_delivery": rich_receipt(rich_message, state="uncertain")}
            if prepared_media is not None:
                current.outcome = {
                    **current.outcome,
                    "_media_delivery": _media_receipt(prepared_media, state="uncertain"),
                }
        session.commit()
        raise
    post.telegram_message_id = message_id
    post.published_at = datetime.now(UTC)
    run.delivery_status = "sent"
    run.staging_message_id = None
    if rich_message is not None:
        run.outcome = {**run.outcome, "_rich_delivery": rich_receipt(
            rich_message, state="sent", message_id=message_id)}
    if prepared_media is not None:
        assert message_ids is not None
        run.outcome = {
            **run.outcome,
            "_media_delivery": _media_receipt(
                prepared_media,
                state="sent",
                message_ids=message_ids,
            ),
        }
    session.commit()
    delivered_text = prepared_media.caption if prepared_media is not None else preview.text
    return DeliveryResult("sent", delivered_text, message_id)
