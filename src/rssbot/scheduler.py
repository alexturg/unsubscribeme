from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from html import escape as html_escape
from typing import Optional
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from .db import Delivery, Feed, Item, User, session_scope, FeedBaseline
from .rules import Content, matches_rules
from .rss import compute_available_at, event_identity_hash, fetch_and_store_event_source, fetch_and_store_feed
from .config import Settings
from .myshows import FEED_TYPE as MYSHOWS_FEED_TYPE, MyShowsClient, delivery_candidates
from .cards import choice_keyboard, ensure_item_card, linked_title, register_card_message
from .youtube_context import video_duration_for_link

logger = logging.getLogger(__name__)
POLL_WORKERS = 4


@dataclass
class BotContext:
    bot: Bot


def _to_utc_aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_digest_source(feed: Feed) -> bool:
    return (feed.type or "").strip().lower() not in {
        "event_json", "event_ics", "event_manual", MYSHOWS_FEED_TYPE
    }


def _is_http_link(link: str) -> bool:
    try:
        parsed = urlparse((link or "").strip())
        return parsed.scheme.lower() in {"http", "https"} and bool(parsed.hostname)
    except ValueError:
        return False


MARK_SEEN_CALLBACK_DATA = "msg:viewed"


def _with_mark_seen_button(
    rows: list[list[InlineKeyboardButton]],
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            *rows,
            [InlineKeyboardButton(text="✓", callback_data=MARK_SEEN_CALLBACK_DATA)],
        ]
    )


class BotScheduler:
    def __init__(self, bot: Bot, settings: Settings | None = None) -> None:
        self.ctx = BotContext(bot=bot)
        self.myshows = MyShowsClient(settings) if settings is not None else None
        self.scheduler = AsyncIOScheduler(timezone="UTC")

    def start(self) -> None:
        self.scheduler.start()
        self._poll_queue: asyncio.Queue[int] = asyncio.Queue()
        self._pending_polls: set[int] = set()
        self._poll_workers = [
            asyncio.create_task(self._poll_worker()) for _ in range(POLL_WORKERS)
        ]
        # Digest scanner runs every minute
        self.scheduler.add_job(self._digest_scan_tick, "cron", second=0, id="digest-scan")

    async def shutdown(self) -> None:
        self.scheduler.shutdown(wait=False)
        for worker in self._poll_workers:
            worker.cancel()
        await asyncio.gather(*self._poll_workers, return_exceptions=True)

    async def _enqueue_feed_poll(self, feed_id: int) -> None:
        if feed_id not in self._pending_polls:
            self._pending_polls.add(feed_id)
            self._poll_queue.put_nowait(feed_id)

    async def _poll_worker(self) -> None:
        while True:
            feed_id = await self._poll_queue.get()
            try:
                await self._poll_feed_job(feed_id)
            except Exception as exc:
                # Exception details can contain credentials from a feed URL.
                logger.warning("Poll failed for feed %s (%s)", feed_id, type(exc).__name__)
            finally:
                self._pending_polls.discard(feed_id)
                self._poll_queue.task_done()

    def schedule_feed_poll(self, feed_id: int, interval_min: int) -> None:
        job_id = f"poll:{feed_id}"
        delivery_job_id = f"event-start:{feed_id}"
        with session_scope() as s:
            feed = s.get(Feed, feed_id)
            if not feed or not feed.enabled:
                return
            is_ics = (feed.type or "").strip().lower() == "event_ics"
            poll_interval = max(60, interval_min) if is_ics else max(1, interval_min)
            if is_ics and feed.poll_interval_min != poll_interval:
                feed.poll_interval_min = poll_interval
        # Replace existing job if present
        for old_job_id in (job_id, delivery_job_id):
            try:
                self.scheduler.remove_job(old_job_id)
            except Exception:
                pass
        self.scheduler.add_job(
            self._enqueue_feed_poll,
            trigger="interval",
            minutes=poll_interval,
            id=job_id,
            args=[feed_id],
            coalesce=True,
            max_instances=1,
        )
        if is_ics:
            self.scheduler.add_job(
                self._deliver_due_event_starts,
                trigger="interval",
                minutes=1,
                id=delivery_job_id,
                args=[feed_id],
                coalesce=True,
                max_instances=1,
            )

    def unschedule_feed_poll(self, feed_id: int) -> None:
        for job_id in (f"poll:{feed_id}", f"event-start:{feed_id}"):
            try:
                self.scheduler.remove_job(job_id)
            except Exception:
                pass

    async def _poll_feed_job(self, feed_id: int) -> None:
        with session_scope() as s:
            feed = s.get(Feed, feed_id)
            if not feed or not feed.enabled:
                return
            feed_type = (feed.type or "").strip().lower()

        if feed_type == MYSHOWS_FEED_TYPE:
            await self._poll_myshows(feed_id)
            return
        if feed_type in {"event_json", "event_ics", "event_manual"}:
            if feed_type in {"event_json", "event_ics"}:
                await fetch_and_store_event_source(feed_id)
            if feed_type != "event_ics":
                await self._deliver_due_event_starts(feed_id)
            return

        # handle deliveries for immediate mode
        for item_id in await fetch_and_store_feed(feed_id):
            await self._maybe_deliver_immediate(item_id)

    async def _poll_myshows(self, feed_id: int) -> None:
        with session_scope() as session:
            feed = session.get(Feed, feed_id)
            if feed is None or not feed.enabled or feed.mode != "immediate":
                return
            chat_id = feed.user.chat_id
            user_id = feed.user_id
        if self.myshows is None or not self.myshows.allows(chat_id):
            return
        episodes = await self.myshows.unwatched()
        for item_id, episode in delivery_candidates(feed_id, episodes):
            with session_scope() as session:
                sent = session.query(Delivery.id).filter_by(
                    item_id=item_id, channel="immediate", status="ok"
                ).first()
            if sent:
                continue
            card_id = ensure_item_card(chat_id, item_id)
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="✓", callback_data=f"myshows:watched:{card_id}"),
            ]])
            message = await self.ctx.bot.send_message(
                chat_id=chat_id, text=linked_title(episode.title, episode.link), reply_markup=keyboard
            )
            register_card_message(card_id, chat_id, getattr(message, "message_id", None))
            with session_scope() as session:
                session.add(Delivery(
                    item_id=item_id, feed_id=feed_id, user_id=user_id,
                    channel="immediate", status="ok",
                ))

    async def _send_event_start_message(
        self, chat_id: int, title: str, link: str, item_id: Optional[int] = None,
        *, show_start_prefix: bool = True,
    ) -> tuple[str, Optional[str]]:
        text = linked_title(title, link)
        if show_start_prefix:
            text = f"Старт трансляции: {text}"
        try:
            card_id = ensure_item_card(chat_id, item_id) if item_id is not None else None
            rows = (
                [[InlineKeyboardButton(text="Сделать /ai", callback_data=f"ai:item:{item_id}")]]
                if item_id is not None and _is_http_link(link)
                else []
            )
            kb = choice_keyboard(card_id, rows) if card_id is not None else _with_mark_seen_button(rows)
            sent = await self.ctx.bot.send_message(chat_id=chat_id, text=text, reply_markup=kb)
            if card_id is not None:
                register_card_message(card_id, chat_id, getattr(sent, "message_id", None))
            return "ok", None
        except Exception as e:
            return "fail", str(e)[:1000]

    async def _send_video_message(
        self,
        chat_id: int,
        title: str,
        link: str,
        feed_name: Optional[str] = None,
        item_id: Optional[int] = None,
    ) -> tuple[str, Optional[str]]:
        normalized_feed_name = (feed_name or "").strip()
        feed_name_text = normalized_feed_name or "без названия ленты"
        duration_sec = None
        if item_id is not None:
            with session_scope() as session:
                item = session.get(Item, item_id)
                duration_sec = item.duration_sec if item else None
        if duration_sec is None:
            duration_sec = await video_duration_for_link(link)
            if duration_sec is not None and item_id is not None:
                with session_scope() as session:
                    item = session.get(Item, item_id)
                    if item:
                        item.duration_sec = duration_sec
        text = f"Новый ролик: {linked_title(title, link, duration_sec)} [{html_escape(feed_name_text, quote=False)}]"
        rows = (
            [[InlineKeyboardButton(text="Сделать /ai", callback_data=f"ai:item:{item_id}")]]
            if item_id is not None and _is_http_link(link)
            else []
        )
        try:
            card_id = ensure_item_card(chat_id, item_id) if item_id is not None else None
            kb = choice_keyboard(card_id, rows) if card_id is not None else _with_mark_seen_button(rows)
            sent = await self.ctx.bot.send_message(chat_id=chat_id, text=text, reply_markup=kb)
            if card_id is not None:
                register_card_message(card_id, chat_id, getattr(sent, "message_id", None))
            return "ok", None
        except Exception as e:
            return "fail", str(e)[:1000]

    async def _maybe_deliver_immediate(self, item_id: int) -> None:
        with session_scope() as s:
            item = s.get(Item, item_id)
            if not item:
                return
            feed = s.get(Feed, item.feed_id)
            if not feed or not feed.enabled or feed.mode != "immediate":
                return
            user = s.get(User, feed.user_id)
            rules = feed.rules

            content = Content(
                title=item.title or "",
                description="",
                categories=item.categories,
                duration_sec=item.duration_sec,
                link=item.link or "",
            )
            # Skip future items (scheduled/premieres) until available_at
            settings = Settings()
            if settings.HIDE_FUTURE_VIDEOS:
                available_at = compute_available_at(item.title or "", item.published_at)
                available_at = _to_utc_aware(available_at)
                if available_at and datetime.now(timezone.utc) < available_at:
                    return
            if not matches_rules(content, rules):
                return

            # Check deduplication
            d = (
                s.query(Delivery.id)
                .filter(
                    Delivery.item_id == item.id,
                    Delivery.feed_id == feed.id,
                    Delivery.user_id == user.id,
                    Delivery.channel == "immediate",
                )
                .first()
            )
            if d:
                return

            # snapshot values
            chat_id = user.chat_id
            item_id_v = item.id
            feed_id_v = feed.id
            title = item.title or "(без названия)"
            link = item.link or ""
            feed_name = (feed.label or feed.name or "").strip()

        # Send message outside of transaction
        status, error = await self._send_video_message(
            chat_id, title, link, feed_name, item_id=item_id_v
        )

        with session_scope() as s:
            s.add(
                Delivery(
                    item_id=item_id_v,
                    feed_id=feed_id_v,
                    user_id=s.query(User.id).filter(User.chat_id == chat_id).scalar(),
                    channel="immediate",
                    status=status,
                    error_message=error,
                )
            )

    async def _deliver_due_event_starts(self, feed_id: int) -> int:
        now_utc = datetime.now(timezone.utc)
        with session_scope() as s:
            feed = s.get(Feed, feed_id)
            if not feed or not feed.enabled:
                return 0
            feed_type = (feed.type or "").strip().lower()
            if feed_type not in {"event_json", "event_ics", "event_manual"}:
                return 0
            user = s.get(User, feed.user_id)
            if not user:
                return 0
            baseline = s.get(FeedBaseline, feed.id)
            # For remote event feeds (JSON/ICS), skip historical backlog on first run.
            if feed_type in {"event_json", "event_ics"} and baseline is None:
                s.add(
                    FeedBaseline(
                        feed_id=feed.id,
                        baseline_published_at=now_utc,
                    )
                )
                return 0

            baseline_published_at = _to_utc_aware(
                baseline.baseline_published_at if baseline else None
            )
            due_query = (
                s.query(Item.id, Item.title, Item.published_at)
                .filter(
                    Item.feed_id == feed_id,
                    Item.published_at.isnot(None),
                    Item.published_at <= now_utc,
                )
                .order_by(Item.published_at.asc(), Item.id.asc())
            )
            if baseline_published_at is not None:
                due_query = due_query.filter(Item.published_at > baseline_published_at)
            if feed_type == "event_ics":
                due_query = due_query.filter(Item.published_at >= now_utc - timedelta(days=1))

            due_items = due_query.all()
            user_id = user.id
            delivered_event_keys: set[str] = set()
            delivered_query = (
                s.query(Item.title, Item.published_at)
                .join(Delivery, Delivery.item_id == Item.id)
                .filter(
                    Delivery.feed_id == feed_id,
                    Delivery.user_id == user_id,
                    Delivery.channel == "immediate",
                    Item.feed_id == feed_id,
                    Item.published_at.isnot(None),
                )
            )
            if feed_type == "event_ics":
                delivered_query = delivered_query.filter(
                    Item.published_at >= now_utc - timedelta(days=1)
                )
            delivered_rows = delivered_query.all()
            for title_raw, published_raw in delivered_rows:
                published_at = _to_utc_aware(published_raw)
                if not published_at:
                    continue
                delivered_event_keys.add(event_identity_hash(str(title_raw or ""), published_at))

        sent = 0
        for item_id, title, published_raw in due_items:
            published_at = _to_utc_aware(published_raw)
            if not published_at:
                continue
            event_key = event_identity_hash(title or "", published_at)
            if event_key in delivered_event_keys:
                continue
            with session_scope() as s:
                item = s.get(Item, item_id)
                if not item:
                    continue
                feed = s.get(Feed, item.feed_id)
                if not feed or not feed.enabled:
                    continue
                user = s.get(User, feed.user_id)
                if not user or user.id != user_id:
                    continue
                published_at = _to_utc_aware(item.published_at)
                if not published_at or published_at > datetime.now(timezone.utc):
                    continue
                event_key = event_identity_hash(item.title or "", published_at)
                if event_key in delivered_event_keys:
                    continue

                delivered = (
                    s.query(Delivery.id)
                    .filter(
                        Delivery.item_id == item.id,
                        Delivery.feed_id == feed.id,
                        Delivery.user_id == user.id,
                        Delivery.channel == "immediate",
                    )
                    .first()
                )
                if delivered:
                    continue

                content = Content(
                    title=item.title or "",
                    description="",
                    categories=item.categories,
                    duration_sec=item.duration_sec,
                    link=item.link or "",
                )
                if not matches_rules(content, feed.rules):
                    continue

                chat_id = user.chat_id
                item_id_v = item.id
                feed_id_v = feed.id
                user_id_v = user.id
                title = item.title or "(без названия)"
                link = item.link or ""
                event_key_v = event_key

            status, error = await self._send_event_start_message(
                chat_id, title, link, item_id_v, show_start_prefix=feed_type != "event_ics"
            )
            with session_scope() as s:
                s.add(
                    Delivery(
                        item_id=item_id_v,
                        feed_id=feed_id_v,
                        user_id=user_id_v,
                        channel="immediate",
                        status=status,
                        error_message=error,
                    )
                )
            if status == "ok":
                sent += 1
            delivered_event_keys.add(event_key_v)
        return sent

    async def _digest_scan_tick(self) -> None:
        # Send at the configured local time and optional weekday, once per day.
        with session_scope() as s:
            rows = (
                s.query(Feed, User)
                .join(User, Feed.user_id == User.id)
                .filter(Feed.enabled == True, Feed.mode == "digest")
                .all()
            )

        now_utc = datetime.now(timezone.utc)
        for feed, user in rows:
            if not is_digest_source(feed):
                continue
            if not feed.digest_time_local:
                continue
            try:
                hh, mm = [int(x) for x in feed.digest_time_local.split(":", 1)]
            except Exception:
                continue
            tz = ZoneInfo(user.tz or "UTC")
            now_local = now_utc.astimezone(tz)
            if feed.digest_weekday is not None and now_local.weekday() != feed.digest_weekday:
                continue
            want = time(hour=hh, minute=mm)
            if now_local.hour != want.hour or now_local.minute != want.minute:
                continue
            # Check if already sent today
            if feed.last_digest_at:
                last_digest_at = _to_utc_aware(feed.last_digest_at)
                if not last_digest_at:
                    continue
                last_local = last_digest_at.astimezone(tz)
                if last_local.date() == now_local.date():
                    continue
            await self._send_digest_for_feed(feed.id)

    async def _send_digest_for_feed(
        self, feed_id: int, *, update_last_digest_at: bool = True
    ) -> int:
        with session_scope() as s:
            feed = s.get(Feed, feed_id)
            if not feed or not is_digest_source(feed):
                return 0
            user = s.get(User, feed.user_id)
            rules = feed.rules
            baseline = s.get(FeedBaseline, feed.id)

            delivered_item_ids = {
                r[0]
                for r in s.query(Delivery.item_id)
                .filter(Delivery.feed_id == feed.id, Delivery.user_id == user.id, Delivery.status == "ok")
                .all()
            }
            items = (
                s.query(Item)
                .filter(Item.feed_id == feed.id)
                .order_by(Item.published_at.desc().nullslast(), Item.id.desc())
                .all()
            )

            def after_baseline(it: Item) -> bool:
                if not baseline:
                    return True
                # Exclude the baseline item itself
                if baseline.baseline_item_external_id and it.external_id == baseline.baseline_item_external_id:
                    return False
                if baseline.baseline_published_at and it.published_at:
                    left = _to_utc_aware(it.published_at)
                    right = _to_utc_aware(baseline.baseline_published_at)
                    if left and right:
                        return left > right
                # Fallback to creation time cutoff
                ref = baseline.baseline_set_at
                # created_at could be None for legacy rows
                return (it.created_at or ref) > ref

            kept_info = []
            settings = Settings()
            now_utc = datetime.now(timezone.utc)
            subscribed_at = _to_utc_aware(feed.created_at)
            for it in items:
                if it.id in delivered_item_ids:
                    continue
                published_at = _to_utc_aware(it.published_at)
                # An old entry discovered by a later poll is not a new subscription event.
                if not published_at or (subscribed_at and published_at <= subscribed_at):
                    continue
                content = Content(
                    title=it.title or "",
                    categories=it.categories,
                    duration_sec=it.duration_sec,
                    link=it.link or "",
                )
                if settings.HIDE_FUTURE_VIDEOS:
                    available_at = compute_available_at(it.title or "", it.published_at)
                    available_at = _to_utc_aware(available_at)
                    if available_at and now_utc < available_at:
                        continue
                if after_baseline(it) and matches_rules(content, rules):
                    kept_info.append(
                        {
                            "id": it.id,
                            "title": it.title or "(без названия)",
                            "link": it.link or "",
                            "published_at": it.published_at,
                        }
                    )

            chat_id = user.chat_id
            feed_id_v = feed.id
            feed_name = (feed.label or feed.name or "").strip()

        if not kept_info:
            if update_last_digest_at:
                with session_scope() as s:
                    f = s.get(Feed, feed_id)
                    if f:
                        f.last_digest_at = datetime.now(timezone.utc)
            return 0

        kept_info = kept_info[:20]
        send_results = []
        for info in kept_info:
            status, error = await self._send_video_message(
                chat_id, info["title"], info["link"], feed_name, item_id=info["id"]
            )
            send_results.append(
                {
                    "id": info["id"],
                    "status": status,
                    "error": error,
                    "sent_at": datetime.now(timezone.utc),
                }
            )

        now = datetime.now(timezone.utc)
        with session_scope() as s:
            # find user id for chat_id
            user_id_v = s.query(User.id).filter(User.chat_id == chat_id).scalar()
            for result in send_results:
                s.add(
                    Delivery(
                        item_id=result["id"],
                        feed_id=feed_id_v,
                        user_id=user_id_v,
                        channel="digest",
                        status=result["status"],
                        error_message=result["error"],
                        sent_at=result["sent_at"],
                    )
                )
            if update_last_digest_at:
                f = s.get(Feed, feed_id)
                if f:
                    f.last_digest_at = now
        return sum(result["status"] == "ok" for result in send_results)

    async def _send_item_once_ignore_mode(self, item_id: int) -> tuple[bool, str]:
        """Send a single item immediately regardless of feed mode.

        Also marks digest delivery for digest feeds to avoid duplicating in the next digest.
        Returns (delivered, reason).
        """
        with session_scope() as s:
            item = s.get(Item, item_id)
            if not item:
                return False, "item_not_found"
            feed = s.get(Feed, item.feed_id)
            if not feed or not feed.enabled:
                return False, "feed_disabled"
            user = s.get(User, feed.user_id)
            rules = feed.rules

            content = Content(
                title=item.title or "",
                description="",
                categories=item.categories,
                duration_sec=item.duration_sec,
                link=item.link or "",
            )
            # Skip future items
            settings = Settings()
            if settings.HIDE_FUTURE_VIDEOS:
                available_at = compute_available_at(item.title or "", item.published_at)
                available_at = _to_utc_aware(available_at)
                if available_at and datetime.now(timezone.utc) < available_at:
                    return False, "not_available_yet"
            if not matches_rules(content, rules):
                return False, "filtered"

            chat_id = user.chat_id
            user_id_v = user.id
            feed_id_v = feed.id
            title = item.title or "(без названия)"
            feed_name = (feed.label or feed.name or "").strip()
        link = item.link or ""
        is_digest_mode = feed.mode == "digest"

        status, error = await self._send_video_message(
            chat_id, title, link, feed_name, item_id=item_id
        )

        now = datetime.now(timezone.utc)
        with session_scope() as s:
            s.add(
                Delivery(
                    item_id=item_id,
                    feed_id=feed_id_v,
                    user_id=user_id_v,
                    channel="immediate",
                    status=status,
                    error_message=error,
                    sent_at=now,
                )
            )
            if is_digest_mode:
                s.add(
                    Delivery(
                        item_id=item_id,
                        feed_id=feed_id_v,
                        user_id=user_id_v,
                        channel="digest",
                        status="ok" if status == "ok" else "fail",
                        error_message=error,
                        sent_at=now,
                    )
                )
        return (status == "ok"), ("ok" if status == "ok" else (error or "send_failed"))
