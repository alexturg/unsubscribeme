from __future__ import annotations
import asyncio
import csv
import hashlib
from functools import wraps
from html import escape as html_escape
import json
import logging
import re
from datetime import datetime, timezone
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Awaitable, Callable, Optional
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from .config import Settings
from .db import Delivery, Feed, FeedBaseline, FeedRule, Item, MyShowsConnection, Session, User, session_scope
from .db import CardEntry, CardMessage, delete_feed_data
from .cards import (
    MYSHOWS_CHAT_CARD_KIND,
    SOMEDAY_SERIES_KINDS,
    advance_someday_view,
    choice_keyboard,
    choose_card,
    create_ai_card,
    ensure_item_card,
    ensure_link_card,
    get_someday_page,
    linked_title,
    register_card_message,
    start_someday_view,
    video_preview_options,
)
from .myshows_chat import MyShows, MyShowsError as ChatMyShowsError, RejectedToken
from cryptography.fernet import InvalidToken
from .scheduler import BotScheduler, is_digest_source
from .myshows import FEED_TYPE as MYSHOWS_FEED_TYPE, SOURCE_URL as MYSHOWS_SOURCE_URL, MyShowsError, card_episode
from .digest_schedule import digest_day_label, parse_digest_day
from .rss import fetch_and_store_event_source, fetch_and_store_latest_item
from .web_summarize import _is_reddit_host, fetch_webpage_content
from .youtube_context import fetch_video_metadata, fetch_video_title, video_duration_for_link
from .ai_summarizer import (
    AiSummarizerError,
    parse_ai_request_text,
    split_message_chunks,
    summarize_video,
)
from .bullshit_detector import (
    BullshitDetectorError,
    parse_bullshit_request_text,
    run_bullshit_detector,
)
from .youtube_transcribe import (
    TranscriptError,
    TranscriptSegment,
    WhisperTranscriptionError,
    YouTubeMediaError,
    download_audio_for_export,
    extract_video_id,
    fetch_transcript,
    fetch_video_info,
    transcript_options_from_settings,
    transcribe_video_with_whisper,
)
from utils.yt_channel_id import get_channel_id


router = Router()


@dataclass
class BotDeps:
    settings: Settings
    scheduler: BotScheduler
    myshows_chat: MyShows | None = None


DEPS: Optional[BotDeps] = None


def set_deps(settings: Settings, scheduler: BotScheduler, myshows_chat: MyShows | None = None) -> None:
    global DEPS
    DEPS = BotDeps(settings=settings, scheduler=scheduler, myshows_chat=myshows_chat)


def _normalize_ics_url(url: str) -> str:
    value = (url or "").strip()
    if value.lower().startswith("webcal://"):
        return "https://" + value[len("webcal://") :]
    return value


def _is_allowed(chat_id: int) -> bool:
    assert DEPS is not None
    allowed = DEPS.settings.allowed_chat_ids()
    return True if not allowed else chat_id in allowed


def _ensure_user_id(message: Message) -> Optional[int]:
    if not _is_allowed(message.chat.id):
        return None
    with session_scope() as s:
        user = s.query(User).filter(User.chat_id == message.chat.id).first()
        if user:
            return user.id
        # Auto-register on first interaction
        user = User(chat_id=message.chat.id, tz=DEPS.settings.TZ)
        s.add(user)
        s.flush()
        return user.id


def _delete_management_command(handler):
    """Remove the user's command after its handler finishes and replies."""
    @wraps(handler)
    async def wrapped(message: Message, *args, **kwargs):
        result = await handler(message, *args, **kwargs)
        try:
            await message.delete()
        except Exception as exc:
            logging.debug("Could not delete management command %s: %s", handler.__name__, exc)
        return result

    return wrapped


@router.message(Command("start"))
async def cmd_start(message: Message) -> None:
    if not _is_allowed(message.chat.id):
        await message.answer("Доступ запрещен.")
        return
    with session_scope() as s:
        user = s.query(User).filter(User.chat_id == message.chat.id).first()
        if not user:
            user = User(chat_id=message.chat.id, tz=DEPS.settings.TZ)
            s.add(user)
            s.flush()
    web_link = f"http://{DEPS.settings.WEB_HOST}:{DEPS.settings.WEB_PORT}/u/{message.chat.id}"
    await message.answer(
        "Привет! Я <b>UnsubscribeMe</b>.\n"
        "Помогаю следить за YouTube/RSS и событиями с фильтрацией и AI.\n\n"
        f"<b>Веб-интерфейс:</b> {web_link}\n\n"
        "<b>Быстрый старт:</b>\n"
        "1) Добавь источник: /youtube, /channel, /playlist или /addfeed\n"
        "   Или просто отправь ссылку, чтобы сохранить её карточкой.\n"
        "2) Проверь список: /list\n"
        "3) Настрой режим/фильтры: /setmode, /setfilter\n\n"
        "<b>MyShows:</b> /myshows\n"
        "<b>События:</b> /addeventsource, /addics, /addevents\n"
        "<b>AI:</b> /ai, /audio, /transcribe, /bullshit\n"
        "<b>Управление:</b> /remove, /mute, /unmute, /digest, /someday"
    )


# NOTE: Bot trimmed to minimal commands per request


async def _create_feed_and_seed_reply(
    message: Message,
    user_id: int,
    url: str,
    mode: str,
    label: Optional[str],
    interval: int,
    digest_time: Optional[str],
) -> None:
    # Remove duplicates (same URL) for this user before adding/reusing
    removed = _dedupe_user_feeds(user_id)

    with session_scope() as s:
        existing = (
            s.query(Feed)
            .filter(Feed.user_id == user_id, Feed.url == url)
            .order_by(Feed.id.asc())
            .first()
        )
        if existing:
            existing.enabled = True
            existing.mode = mode
            existing.label = label
            existing.poll_interval_min = interval
            if mode == "digest":
                if digest_time:
                    existing.digest_time_local = digest_time
                elif not existing.digest_time_local:
                    existing.digest_time_local = DEPS.settings.DIGEST_DEFAULT_TIME
            else:
                existing.digest_time_local = None
                existing.digest_weekday = None
            s.flush()
            feed_id = existing.id
            already_exists = True
        else:
            digest_time_local = None
            if mode == "digest":
                digest_time_local = digest_time or DEPS.settings.DIGEST_DEFAULT_TIME
            feed = Feed(
                user_id=user_id,
                url=url,
                type="youtube",
                label=label,
                mode=mode,
                poll_interval_min=interval,
                digest_time_local=digest_time_local,
                enabled=True,
            )
            s.add(feed)
            s.flush()
            feed_id = feed.id
            already_exists = False

    DEPS.scheduler.schedule_feed_poll(feed_id, interval)

    notify = ""
    try:
        latest_item_id = await fetch_and_store_latest_item(feed_id)
        # Set baseline on first setup if absent
        with session_scope() as s:
            if s.get(FeedBaseline, feed_id) is None:
                if latest_item_id:
                    it = s.get(Item, latest_item_id)
                    s.add(
                        FeedBaseline(
                            feed_id=feed_id,
                            baseline_item_external_id=it.external_id,
                            baseline_published_at=it.published_at,
                        )
                    )
                else:
                    s.add(FeedBaseline(feed_id=feed_id))
        if latest_item_id:
            delivered, reason = await DEPS.scheduler._send_item_once_ignore_mode(latest_item_id)
            if delivered:
                notify = " Последняя запись отправлена."
            else:
                notify = f" Последняя запись не отправлена: {reason}."
        else:
            notify = " Последняя запись не найдена в RSS."
    except Exception as e:
        notify = f" Не удалось получить последнюю запись: {str(e)[:120]}"

    msg = (
        f"Лента {'уже существовала' if already_exists else 'добавлена'} (id={feed_id}), режим: {mode}.{notify}"
    )
    if removed:
        msg += f" Удалено дублей: {removed}."
    await message.answer(msg)


async def _create_event_source_feed_reply(
    message: Message,
    user_id: int,
    url: str,
    label: Optional[str],
    interval: int,
    source_type: str = "event_json",
) -> None:
    normalized_type = source_type.strip().lower()
    if normalized_type not in {"event_json", "event_ics"}:
        normalized_type = "event_json"
    if normalized_type == "event_ics":
        interval = max(60, interval)
    removed = _dedupe_user_feeds(user_id)

    with session_scope() as s:
        existing = (
            s.query(Feed)
            .filter(Feed.user_id == user_id, Feed.url == url)
            .order_by(Feed.id.asc())
            .first()
        )
        if existing:
            existing.enabled = True
            existing.mode = "immediate"
            existing.type = normalized_type
            existing.label = label
            existing.poll_interval_min = interval
            existing.digest_time_local = None
            s.flush()
            feed_id = existing.id
            already_exists = True
        else:
            feed = Feed(
                user_id=user_id,
                url=url,
                type=normalized_type,
                label=label,
                mode="immediate",
                poll_interval_min=interval,
                enabled=True,
            )
            s.add(feed)
            s.flush()
            feed_id = feed.id
            already_exists = False

    DEPS.scheduler.schedule_feed_poll(feed_id, interval)

    loaded = 0
    delivered = 0
    error = None
    try:
        created_ids = await fetch_and_store_event_source(feed_id)
        loaded = len(created_ids)
        delivered = await DEPS.scheduler._deliver_due_event_starts(feed_id)
    except Exception as e:
        error = str(e)[:160]

    msg = (
        f"Источник {'уже существовал' if already_exists else 'добавлен'} (id={feed_id}), тип: {normalized_type}."
        f" Загружено новых событий: {loaded}. Отправлено старт-уведомлений: {delivered}."
    )
    if removed:
        msg += f" Удалено дублей: {removed}."
    if error:
        msg += f" Ошибка первичного опроса: {error}."
    await message.answer(msg)


def _parse_manual_event_datetime(raw: str, tz_name: str) -> Optional[datetime]:
    value = (raw or "").strip()
    if not value:
        return None
    tz = ZoneInfo(tz_name or "UTC")

    # ISO-8601 (recommended), including trailing Z
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass

    # Common text formats in local TZ
    for fmt in ("%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M"):
        try:
            dt_local = datetime.strptime(value, fmt).replace(tzinfo=tz)
            return dt_local.astimezone(timezone.utc)
        except Exception:
            continue
    return None


def parse_bulk_events_text(block: str, tz_name: str) -> tuple[list[dict[str, object]], list[str]]:
    """Parse text lines into events.

    Supported row formats:
      1) start_at;title;link
    Delimiter: semicolon only.
    """
    items: list[dict[str, object]] = []
    errors: list[str] = []
    for idx, raw_line in enumerate((block or "").splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue

        if ";" not in line:
            errors.append(f"строка {idx}: используйте ';' как разделитель")
            continue
        parts = [p.strip() for p in next(csv.reader([line], delimiter=";"))]

        parts = [p for p in parts if p != ""]
        if len(parts) != 3:
            errors.append(f"строка {idx}: ожидается 3 колонки (start_at;title;link)")
            continue
        start_raw, title, link = parts

        start_at = _parse_manual_event_datetime(start_raw, tz_name)
        if not start_at:
            errors.append(f"строка {idx}: неверная дата/время '{start_raw}'")
            continue
        if not title.strip():
            errors.append(f"строка {idx}: пустой title")
            continue
        if not link.strip():
            errors.append(f"строка {idx}: пустой link")
            continue

        seed = f"{start_at.isoformat()}\n{title.strip()}\n{link.strip()}"
        ext_id = hashlib.sha1(seed.encode("utf-8")).hexdigest()

        items.append(
            {
                "external_id": ext_id,
                "title": title.strip(),
                "link": link.strip(),
                "published_at": start_at,
            }
        )
    return items, errors


def _dedupe_user_feeds(user_id: int) -> int:
    """Remove duplicate feeds (same URL) for a user.

    Keeps the oldest feed, reassigns items and deliveries, merges rules when possible,
    and unschedules duplicates. Returns number of removed duplicate feeds.
    """
    removed_ids: list[int] = []
    with session_scope() as s:
        feeds = s.query(Feed).filter(Feed.user_id == user_id).order_by(Feed.id.asc()).all()
        by_url: dict[str, list[Feed]] = {}
        for f in feeds:
            by_url.setdefault(f.url, []).append(f)

        for url, same in by_url.items():
            if len(same) <= 1:
                continue
            # Prefer an enabled feed; if multiple, prefer the newest id; else newest id overall
            keep = sorted(same, key=lambda x: (not x.enabled, -x.id))[0]
            existing_ext = {
                ext for (ext,) in s.query(Item.external_id).filter(Item.feed_id == keep.id).all()
            }
            for dup in same[1:]:
                if dup.id == keep.id:
                    continue
                # Move/dedup items
                for it in s.query(Item).filter(Item.feed_id == dup.id).all():
                    if it.external_id in existing_ext:
                        s.query(Delivery).filter(Delivery.item_id == it.id).delete(
                            synchronize_session=False
                        )
                        s.delete(it)
                    else:
                        it.feed_id = keep.id
                        existing_ext.add(it.external_id)
                # Reassign deliveries to kept feed
                s.query(Delivery).filter(Delivery.feed_id == dup.id).update(
                    {Delivery.feed_id: keep.id}, synchronize_session=False
                )
                # Merge or drop rules
                if keep.rules is None and dup.rules is not None:
                    dup.rules.feed_id = keep.id
                elif dup.rules is not None:
                    s.delete(dup.rules)
                removed_ids.append(dup.id)
                s.delete(dup)

    # Unschedule removed duplicates
    for fid in removed_ids:
        try:
            DEPS.scheduler.unschedule_feed_poll(fid)
        except Exception:
            pass
    return len(removed_ids)


def _resolve_feed_display_url(feed_url: str) -> Optional[str]:
    """Return a public page URL for a feed if it is a supported YouTube feed."""
    parsed = urlparse((feed_url or "").strip())
    host = (parsed.netloc or "").lower()
    path = (parsed.path or "").lower()
    if "youtube.com" not in host or not path.endswith("/feeds/videos.xml"):
        return None

    qs = parse_qs(parsed.query or "")
    channel_id = (qs.get("channel_id") or [""])[0].strip()
    if channel_id:
        return f"https://www.youtube.com/channel/{channel_id}/videos"
    playlist_id = (qs.get("playlist_id") or [""])[0].strip()
    if playlist_id:
        return f"https://www.youtube.com/playlist?list={playlist_id}"
    return None


def _format_feed_list_line(feed: Feed) -> str:
    """Format one line for /list with a clickable title when possible."""
    status = "✓" if feed.enabled else "✗"
    display_name = feed.label or feed.name or feed.url[:50]
    safe_display_name = html_escape(display_name, quote=False)
    display_url = _resolve_feed_display_url(feed.url)

    if display_url:
        safe_url = html_escape(display_url, quote=True)
        title = f"<a href=\"{safe_url}\">{safe_display_name}</a>"
    else:
        title = safe_display_name

    safe_mode = html_escape(feed.mode, quote=False)
    safe_type = html_escape(feed.type or "unknown", quote=False)
    time_part = (
        f" в <code>{html_escape(feed.digest_time_local, quote=False)}</code>"
        if feed.digest_time_local
        else ""
    )
    if feed.mode == "digest" and feed.digest_weekday is not None:
        time_part += f", {digest_day_label(feed.digest_weekday)}"
    return f"{status} {feed.id}: {title} — {safe_mode}{time_part} [{safe_type}]"


TRANSCRIBE_WHISPER_CONFIRM_PREFIX = "transcribe:whisper:"
MARK_SEEN_CALLBACK_DATA = "msg:viewed"
TRANSCRIPT_MISSING_MARKERS = (
    "no transcripts were found",
    "transcriptsdisabled",
    "transcript is disabled",
    "subtitles are disabled",
    "requested transcript is not available",
    "no transcript",
    "requestblocked",
    "ipblocked",
    "youtube is blocking requests from your ip",
    "connection aborted",
    "remotedisconnected",
    "proxyerror",
    "unable to connect to proxy",
    "max retries exceeded with url",
    "tunnel connection failed",
    "httpsconnectionpool",
    "connection reset by peer",
    "read timed out",
    "connect timeout",
    "timed out",
)
YOUTUBE_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{22}$")


def _format_timestamp(seconds: float) -> str:
    total_seconds = max(0, int(seconds))
    hours = total_seconds // 3600
    minutes = (total_seconds % 3600) // 60
    secs = total_seconds % 60
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def _parse_command_single_arg(raw_text: str, *, command_name: str) -> str:
    parts = (raw_text or "").strip().split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        raise ValueError(f"Использование: /{command_name} <youtube_url_or_video_id>")
    return parts[1].strip().split(maxsplit=1)[0]


def _single_http_link(raw_text: str) -> Optional[str]:
    value = (raw_text or "").strip()
    if not value or any(char.isspace() for char in value) or len(value) > 1000:
        return None
    try:
        parsed = urlparse(value)
        host = parsed.hostname
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not host:
        return None
    return value


async def _page_title_for_link(link: str) -> str:
    fallback = (urlparse(link).hostname or link).strip()
    host = fallback.lower()
    if (
        host in {"youtu.be", "www.youtu.be", "youtube.com", "youtube-nocookie.com"}
        or host.endswith((".youtube.com", ".youtube-nocookie.com"))
    ):
        try:
            video_id = extract_video_id(link)
        except ValueError:
            pass
        else:
            try:
                return await asyncio.wait_for(
                    asyncio.to_thread(fetch_video_title, video_id, timeout_sec=3), timeout=7,
                )
            except Exception as exc:
                logging.debug("Could not read YouTube video title for %s: %s", video_id, exc)
                link = f"https://www.youtube.com/watch?v={video_id}"
    options = {"timeout_sec": 3, "max_bytes": 256_000, "max_words": 30}
    title_timeout = 4
    if _is_reddit_host(urlparse(link).hostname):
        # Keep the same extraction budget and persistent cache as /ai, so a
        # successful title lookup also supplies the source for the summary.
        settings = DEPS.settings
        options = {
            "timeout_sec": min(8, max(3, int(getattr(settings, "AI_SUMMARIZER_WEB_FETCH_TIMEOUT_SEC", 15)))),
            "max_bytes": max(200_000, int(getattr(settings, "AI_SUMMARIZER_WEB_MAX_RESPONSE_BYTES", 2_000_000))),
            "max_words": max(320, int(getattr(settings, "AI_SUMMARIZER_WEB_MAX_EXTRACTED_WORDS", 4500))),
            "cache_dir": getattr(settings, "AI_SUMMARIZER_OUTPUT_DIR", Path("data/ai_summaries")) / "web_cache",
        }
        title_timeout = 12
    try:
        page = await asyncio.wait_for(
            asyncio.to_thread(
                fetch_webpage_content,
                link,
                **options,
            ),
            timeout=title_timeout,
        )
        return (page.title or "").strip()[:500] or fallback
    except Exception as exc:
        logging.debug("Could not read title for %s: %s", link, exc)
        return fallback


async def _link_card_details(link: str) -> tuple[str, Optional[str]]:
    host = (urlparse(link).hostname or "").lower()
    if host in {"youtu.be", "www.youtu.be", "youtube.com", "youtube-nocookie.com"} or host.endswith(
        (".youtube.com", ".youtube-nocookie.com")
    ):
        try:
            video_id = extract_video_id(link)
            metadata = await asyncio.wait_for(
                asyncio.to_thread(fetch_video_metadata, video_id, timeout_sec=3), timeout=7,
            )
        except Exception:
            pass
        else:
            channel_id = None
            if metadata.channel_url:
                try:
                    channel_id = await asyncio.wait_for(
                        asyncio.to_thread(get_channel_id, metadata.channel_url, timeout=3), timeout=4,
                    )
                except Exception:
                    logging.debug("Could not resolve YouTube channel for %s", video_id)
            if not _looks_like_channel_id(channel_id or ""):
                channel_id = None
            return metadata.title, channel_id
    return await _page_title_for_link(link), None


def _channel_feed(session: Session, user_id: int, channel_id: str) -> Optional[Feed]:
    # Compare channel IDs, so equivalent RSS URLs do not create duplicate subscriptions.
    feeds = session.query(Feed).filter(Feed.user_id == user_id).order_by(Feed.enabled.desc(), Feed.id.asc())
    for feed in feeds:
        parsed = urlparse(feed.url)
        host = (parsed.hostname or "").lower()
        if (host == "youtube.com" or host.endswith(".youtube.com")) and (
            parse_qs(parsed.query).get("channel_id") == [channel_id]
        ):
            return feed
    return None


def _subscription_rows(card_id: int) -> list[list[InlineKeyboardButton]]:
    with session_scope() as session:
        card = session.get(CardEntry, card_id)
        if card is None or not card.youtube_channel_id:
            return []
        feed = _channel_feed(session, card.user_id, card.youtube_channel_id)
        if feed is not None and feed.enabled:
            return []
    return [[InlineKeyboardButton(text="Подписаться", callback_data=f"subscribe:card:{card_id}")]]


def _looks_like_channel_id(value: str) -> bool:
    return bool(YOUTUBE_CHANNEL_ID_RE.fullmatch((value or "").strip()))


def _render_transcript_txt(segments: list[TranscriptSegment]) -> str:
    lines: list[str] = []
    for segment in segments:
        text = (segment.text or "").strip()
        if not text:
            continue
        lines.append(f"[{_format_timestamp(segment.start)}] {text}")
    return "\n".join(lines).strip()


def _looks_like_missing_subtitles_error(exc: TranscriptError) -> bool:
    message = str(exc).lower()
    return any(marker in message for marker in TRANSCRIPT_MISSING_MARKERS)


def _format_duration_hhmmss(total_seconds: Optional[int]) -> str:
    if total_seconds is None or total_seconds < 0:
        return "unknown"
    hours = total_seconds // 3600
    minutes = (total_seconds % 3600) // 60
    seconds = total_seconds % 60
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def _video_info_text(info_title: str, duration_seconds: Optional[int], video_id: str) -> str:
    title = info_title.strip() if info_title else "(без названия)"
    watch_url = f"https://www.youtube.com/watch?v={video_id}"
    return (
        f"Видео: {title}\n"
        f"Длительность: {_format_duration_hhmmss(duration_seconds)}\n"
        f"Оригинал: {watch_url}"
    )


def _transcript_document_name(video_id: str, source_label: str) -> str:
    safe_source = "".join(ch for ch in source_label.lower() if ch.isalnum() or ch in {"_", "-"}).strip("-_")
    safe_source = safe_source or "source"
    return f"{video_id}_transcript_{safe_source}.txt"


def _whisper_confirm_keyboard(video_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Подтвердить Whisper-транскрибацию",
                    callback_data=f"{TRANSCRIBE_WHISPER_CONFIRM_PREFIX}{video_id}",
                )
            ]
        ]
    )


def _mark_seen_keyboard(
    rows: Optional[list[list[InlineKeyboardButton]]] = None,
) -> InlineKeyboardMarkup:
    inline_rows = list(rows or [])
    inline_rows.append(
        [
            InlineKeyboardButton(
                text="✓",
                callback_data=MARK_SEEN_CALLBACK_DATA,
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=inline_rows)


async def _extract_youtube_channel_id(url: str) -> Optional[str]:
    """Extract YouTube channel_id from a URL using utils.yt_channel_id."""
    try:
        return await asyncio.to_thread(get_channel_id, url)
    except Exception as exc:
        logging.warning(
            "Failed to extract channel_id from %s via utils.yt_channel_id: %s",
            url,
            exc,
            exc_info=True,
        )
        return None


async def _run_ai_summary(
    chat_id: int,
    video_url: str,
    custom_prompt: Optional[str],
    send_text: Callable[[str, Optional[InlineKeyboardMarkup]], Awaitable[Optional[Message]]],
    *,
    force_whisper: bool = False,
    long_summary: bool = False,
    source_request_message: Optional[Message] = None,
    card_message: Optional[Message] = None,
    existing_card_id: Optional[int] = None,
    retry_callback: Optional[str] = None,
) -> bool:
    if card_message is not None:
        return await _run_ai_summary_in_card(
            card_message, video_url, custom_prompt,
            card_id=existing_card_id, force_whisper=force_whisper,
            retry_callback=retry_callback,
        )
    async def _safe_send(
        text: str,
        reply_markup: Optional[InlineKeyboardMarkup] = None,
    ) -> Optional[Message]:
        try:
            return await send_text(text, reply_markup)
        except Exception as exc:
            logging.error("Failed to send /ai message to chat_id=%s: %s", chat_id, exc, exc_info=True)
            return None

    progress_message: Optional[Message] = None
    progress_task: Optional[asyncio.Task] = None
    request_message = source_request_message

    async def _cleanup_progress_message() -> None:
        nonlocal progress_message
        if progress_task is not None:
            progress_task.cancel()
            await asyncio.gather(progress_task, return_exceptions=True)
        if progress_message is None:
            return
        try:
            await progress_message.delete()
        except Exception as exc:
            logging.debug(
                "Failed to delete /ai progress message for chat_id=%s: %s",
                chat_id,
                exc,
                exc_info=True,
            )
        finally:
            progress_message = None

    async def _cleanup_source_request_message() -> None:
        nonlocal request_message
        if request_message is None:
            return
        try:
            await request_message.delete()
        except Exception as exc:
            logging.debug(
                "Failed to delete /ai source message for chat_id=%s: %s",
                chat_id,
                exc,
                exc_info=True,
            )
        finally:
            request_message = None

    start_text = (
        "Запускаю транскрипцию видео через Whisper и суммаризацию. Это может занять 30-180 секунд."
        if force_whisper
        else "Запускаю суммаризацию контента. Это может занять 20-90 секунд."
    )
    if long_summary:
        start_text = "Разбираю длинное видео по частям и собираю общую сводку. Это может занять несколько минут."
    progress_message = await _safe_send(start_text)
    if progress_message is None:
        return False

    progress_stage = "Запуск"
    summary_options = {}
    if long_summary:
        loop = asyncio.get_running_loop()
        stage_changed = asyncio.Event()
        started = loop.time()

        def set_stage(stage: str) -> None:
            nonlocal progress_stage
            progress_stage = stage
            stage_changed.set()

        async def show_progress() -> None:
            while True:
                await stage_changed.wait()
                stage_changed.clear()
                elapsed = int(loop.time() - started)
                try:
                    await progress_message.edit_text(
                        f"Разбираю длинное видео…\n{progress_stage} · {elapsed // 60}:{elapsed % 60:02d}",
                    )
                except Exception as exc:
                    logging.debug("Could not edit ai_long progress: %s", type(exc).__name__)
                await asyncio.sleep(4)

        def report_progress(stage: str) -> None:
            if not loop.is_closed():
                loop.call_soon_threadsafe(set_stage, stage)

        summary_options.update(long_summary=True, on_progress=report_progress)
        progress_task = asyncio.create_task(show_progress())

    try:
        result = await summarize_video(
            DEPS.settings,
            chat_id=chat_id,
            video_url=video_url,
            custom_prompt=custom_prompt,
            force_whisper=force_whisper,
            **summary_options,
        )
    except asyncio.CancelledError:
        await _cleanup_progress_message()
        raise
    except AiSummarizerError as exc:
        await _cleanup_progress_message()
        await _safe_send(
            "Не удалось сделать суммаризацию.\n"
            f"Источник: {video_url}\n"
            f"Ошибка: {str(exc)}"
            + (f"\nПоследний этап: {progress_stage}" if long_summary else "")
        )
        return False
    except Exception as exc:
        await _cleanup_progress_message()
        logging.error("Unexpected /ai failure for chat_id=%s: %s", chat_id, exc, exc_info=True)
        await _safe_send(
            "Не удалось сделать суммаризацию.\n"
            f"Источник: {video_url}\n"
            "Ошибка: внутренняя ошибка."
        )
        return False

    await _cleanup_progress_message()

    focus_text = ""
    if custom_prompt:
        focus_text = f"\nФокус: {custom_prompt}"

    if result.summary_basis == "metadata_comments":
        status_line = (
            "Не удалось получить субтитры. Ниже предварительная краткая сводка по описанию и комментариям."
        )
    elif result.summary_basis == "whisper":
        status_line = "Суммаризация готова по транскрипции Whisper."
    else:
        status_line = "Суммаризация готова."

    response_text = f"{status_line}\nИсточник: {video_url}{focus_text}\n\n{result.summary_text}"
    card_id = create_ai_card(chat_id, f"AI: {video_url}", video_url, response_text)
    if long_summary and result.short_summary_text:
        source = f"https://youtu.be/{result.video_id}" if result.video_id else video_url
        preview = f"{status_line}\nИсточник: {source}\n\n{result.short_summary_text}"
        more = InlineKeyboardButton(text="More", callback_data=f"ai:page:{card_id}:0")
        sent = await _safe_send(preview, reply_markup=choice_keyboard(card_id, rows=[[more]]))
        if sent is None:
            return False
        register_card_message(card_id, chat_id, getattr(sent, "message_id", None))
        await _cleanup_source_request_message()
        return True

    rows = []
    if result.summary_basis == "metadata_comments" and result.video_id and not force_whisper:
        rows.append([InlineKeyboardButton(
            text="Сделать транскрипцию через Whisper",
            callback_data=f"ai:whisper:{result.video_id}",
        )])
    keyboard = choice_keyboard(card_id, rows=rows)
    chunks = split_message_chunks(response_text, max_len=1900 if long_summary else 3800)
    for index, chunk in enumerate(chunks, start=1):
        sent = await _safe_send(chunk, reply_markup=keyboard if index == len(chunks) else None)
        if sent is None:
            return False
        register_card_message(card_id, chat_id, getattr(sent, "message_id", None))

    await _cleanup_source_request_message()
    return True


_AI_CARD_JOBS: set[tuple[int, int]] = set()


def _ai_card_page(title, link, body, card_id, page=0, extra_rows=None, duration_sec=None):
    # Half the character budget also accommodates characters using two UTF-16
    # units, which Telegram counts towards its message length limit.
    label = (title or link or "AI")[:150]
    chunks = split_message_chunks(body, max_len=1700)
    page = max(0, min(page, len(chunks) - 1))
    rows = list(extra_rows or [])
    if len(chunks) > 1:
        buttons = []
        if page > 0:
            buttons.append(InlineKeyboardButton(text="←", callback_data=f"ai:page:{card_id}:{page - 1}"))
        if page + 1 < len(chunks):
            buttons.append(InlineKeyboardButton(text="→", callback_data=f"ai:page:{card_id}:{page + 1}"))
        rows.append(buttons)
    counter = f"\n\n{page + 1}/{len(chunks)}" if len(chunks) > 1 else ""
    text = f"{linked_title(label, link, duration_sec)}\n\n{html_escape(chunks[page], quote=False)}{counter}"
    return text, choice_keyboard(card_id, rows + _subscription_rows(card_id))


async def _run_ai_summary_in_card(
    message: Message, video_url: str, custom_prompt: Optional[str], *,
    card_id: Optional[int], force_whisper: bool, retry_callback: Optional[str],
) -> bool:
    job_key = (message.chat.id, message.message_id)
    if job_key in _AI_CARD_JOBS:
        return False
    _AI_CARD_JOBS.add(job_key)
    try:
        if card_id is None:
            card_id = create_ai_card(message.chat.id, f"AI: {video_url}", video_url, "")
            register_card_message(card_id, message.chat.id, message.message_id)
        with session_scope() as session:
            user = session.query(User).filter(User.chat_id == message.chat.id).first()
            card = session.get(CardEntry, card_id)
            if user is None or card is None or card.user_id != user.id:
                return False
            title, link = card.title, card.link
            duration_sec = card.duration_sec
        start = "Запускаю Whisper-транскрипцию и суммаризацию…" if force_whisper else "Запускаю суммаризацию…"
        await message.edit_text(
            f"{linked_title(title[:150], link, duration_sec)}\n\n{start}",
            parse_mode="HTML", reply_markup=None, disable_web_page_preview=True,
        )
        try:
            result = await summarize_video(
                DEPS.settings, chat_id=message.chat.id, video_url=video_url,
                custom_prompt=custom_prompt, force_whisper=force_whisper,
            )
        except Exception as exc:
            if not isinstance(exc, AiSummarizerError):
                logging.exception("Unexpected AI card failure for chat_id=%s", message.chat.id)
            error = str(exc)[:1000] if isinstance(exc, AiSummarizerError) else "внутренняя ошибка"
            rows = [[InlineKeyboardButton(text="Повторить /ai", callback_data=retry_callback)]] if retry_callback else []
            text, markup = _ai_card_page(
                title, link, f"Не удалось сделать суммаризацию.\nОшибка: {error}",
                card_id, extra_rows=rows, duration_sec=duration_sec,
            )
            await message.edit_text(text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)
            return False
        if result.summary_basis == "metadata_comments":
            status = "Не удалось получить субтитры. Предварительная сводка по описанию и комментариям."
        elif result.summary_basis == "whisper":
            status = "Суммаризация готова по транскрипции Whisper."
        else:
            status = "Суммаризация готова."
        focus = f"\nФокус: {custom_prompt}" if custom_prompt else ""
        body = f"{status}{focus}\n\n{result.summary_text}"
        with session_scope() as session:
            session.get(CardEntry, card_id).body = body
        rows = []
        if result.summary_basis == "metadata_comments" and result.video_id and not force_whisper:
            rows.append([InlineKeyboardButton(
                text="Сделать транскрипцию через Whisper",
                callback_data=f"ai:whisper:{result.video_id}",
            )])
        text, markup = _ai_card_page(title, link, body, card_id, extra_rows=rows, duration_sec=duration_sec)
        await message.edit_text(text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)
        return True
    except Exception:
        logging.exception("Could not update AI card for chat_id=%s", message.chat.id)
        return False
    finally:
        _AI_CARD_JOBS.discard(job_key)


@router.callback_query(F.data.startswith("ai:page:"))
async def cb_ai_page(callback: CallbackQuery) -> None:
    message = callback.message
    if message is None or not _is_allowed(message.chat.id):
        await callback.answer("Доступ запрещён.", show_alert=True)
        return
    try:
        _, _, raw_id, raw_page = (callback.data or "").split(":")
        card_id, page = int(raw_id), int(raw_page)
    except ValueError:
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return
    with session_scope() as session:
        user = session.query(User).filter(User.chat_id == message.chat.id).first()
        card = session.get(CardEntry, card_id)
        if user is None or card is None or card.user_id != user.id or not card.body:
            await callback.answer("Запись недоступна.", show_alert=True)
            return
        title, link, body = card.title, card.link, card.body
        duration_sec = card.duration_sec
    rows = [row for row in (message.reply_markup.inline_keyboard if message.reply_markup else [])
            if any((button.callback_data or "").startswith("ai:whisper:") for button in row)]
    text, markup = _ai_card_page(title, link, body, card_id, page, rows, duration_sec)
    await callback.answer()
    try:
        await message.edit_text(text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)
    except Exception as exc:
        if "message is not modified" not in str(exc).lower():
            logging.exception("Could not turn AI card page")


def _transcript_languages_from_settings() -> list[str]:
    raw = (getattr(DEPS.settings, "AI_SUMMARIZER_LANGUAGES", "") or "").strip()
    languages = [part.strip() for part in raw.split(",") if part.strip()]
    return languages or ["en"]


async def _run_whisper_transcription_to_txt(
    *,
    chat_id: int,
    video_id: str,
    send_text: Callable[[str], Awaitable[None]],
    send_document: Callable[[BufferedInputFile, str], Awaitable[None]],
) -> None:
    await send_text("Запускаю Whisper-транскрибацию. Это может занять 30-180 секунд.")

    try:
        transcript_text = await asyncio.to_thread(
            transcribe_video_with_whisper,
            video_id,
            model=str(getattr(DEPS.settings, "AI_SUMMARIZER_WHISPER_MODEL", "whisper-1")),
            api_key=getattr(DEPS.settings, "OPENAI_API_KEY", None),
            max_audio_megabytes=max(
                8,
                int(getattr(DEPS.settings, "AI_SUMMARIZER_WHISPER_MAX_AUDIO_MB", 24)),
            ),
            download_timeout_sec=max(
                20,
                int(getattr(DEPS.settings, "AI_SUMMARIZER_WHISPER_DOWNLOAD_TIMEOUT_SEC", 240)),
            ),
            yt_dlp_binary=str(getattr(DEPS.settings, "AI_SUMMARIZER_WHISPER_YTDLP_BINARY", "yt-dlp")),
        )
    except (WhisperTranscriptionError, ValueError) as exc:
        await send_text(f"Не удалось сделать Whisper-транскрибацию: {exc}")
        return
    except Exception as exc:
        logging.error("Unexpected whisper transcription failure for chat_id=%s: %s", chat_id, exc, exc_info=True)
        await send_text("Внутренняя ошибка при Whisper-транскрибации.")
        return

    payload = (transcript_text.strip() + "\n").encode("utf-8")
    max_bytes = 48 * 1024 * 1024
    if len(payload) > max_bytes:
        await send_text("Транскрипт слишком большой для отправки одним TXT-файлом.")
        return

    doc_name = _transcript_document_name(video_id, "whisper")
    await send_document(
        BufferedInputFile(payload, filename=doc_name),
        f"Готово. Транскрипция из Whisper.\nВидео: https://www.youtube.com/watch?v={video_id}",
    )


@router.message(Command("audio"))
async def cmd_audio(message: Message) -> None:
    user_id = _ensure_user_id(message)
    if not user_id:
        await message.answer("Доступ запрещен.")
        return

    try:
        arg = _parse_command_single_arg(message.text or "", command_name="audio")
        video_id = extract_video_id(arg)
    except ValueError as exc:
        await message.answer(html_escape(str(exc), quote=False))
        return

    await message.answer("Готовлю аудио-файл из YouTube. Это может занять 20-90 секунд.")

    watch_url = f"https://www.youtube.com/watch?v={video_id}"
    info_text = f"Оригинал: {watch_url}"
    try:
        info = await asyncio.to_thread(
            fetch_video_info,
            video_id,
            yt_dlp_binary=str(getattr(DEPS.settings, "AI_SUMMARIZER_WHISPER_YTDLP_BINARY", "yt-dlp")),
            timeout_sec=60,
        )
        title = (info.title or "").strip()
        if title:
            info_text = f"Видео: {title}\nОригинал: {watch_url}"
    except Exception:
        info_text = f"Оригинал: {watch_url}"

    max_audio_send_bytes = int(getattr(DEPS.settings, "AI_AUDIO_EXPORT_MAX_BYTES", 48 * 1024 * 1024))

    try:
        with TemporaryDirectory(prefix="yt_audio_export_") as tmp_dir:
            audio_path = await asyncio.to_thread(
                download_audio_for_export,
                video_id,
                output_dir=Path(tmp_dir),
                yt_dlp_binary=str(getattr(DEPS.settings, "AI_SUMMARIZER_WHISPER_YTDLP_BINARY", "yt-dlp")),
                timeout_sec=max(
                    20,
                    int(getattr(DEPS.settings, "AI_SUMMARIZER_WHISPER_DOWNLOAD_TIMEOUT_SEC", 240)),
                ),
            )
            audio_size = audio_path.stat().st_size
            if audio_size > max_audio_send_bytes:
                await message.answer(
                    html_escape(
                        f"Аудиофайл слишком большой для отправки в Telegram.\n{info_text}",
                        quote=False,
                    )
                )
                return

            await message.answer_document(
                document=FSInputFile(str(audio_path)),
                caption=html_escape(
                    f"Аудио готово.\n{info_text}",
                    quote=False,
                ),
            )
    except (YouTubeMediaError, OSError, ValueError) as exc:
        await message.answer(html_escape(f"Не удалось выгрузить аудио: {exc}", quote=False))
    except Exception as exc:
        logging.error("Unexpected /audio failure for chat_id=%s: %s", message.chat.id, exc, exc_info=True)
        await message.answer("Внутренняя ошибка при выгрузке аудио.")


@router.message(Command("transcribe"))
async def cmd_transcribe(message: Message) -> None:
    user_id = _ensure_user_id(message)
    if not user_id:
        await message.answer("Доступ запрещен.")
        return

    try:
        arg = _parse_command_single_arg(message.text or "", command_name="transcribe")
        video_id = extract_video_id(arg)
    except ValueError as exc:
        await message.answer(html_escape(str(exc), quote=False))
        return

    await message.answer("Проверяю субтитры и готовлю транскрипт.")

    info_title = ""
    info_duration: Optional[int] = None
    try:
        info = await asyncio.to_thread(
            fetch_video_info,
            video_id,
            yt_dlp_binary=str(getattr(DEPS.settings, "AI_SUMMARIZER_WHISPER_YTDLP_BINARY", "yt-dlp")),
            timeout_sec=60,
        )
        info_title = info.title
        info_duration = info.duration_seconds
    except Exception:
        pass

    try:
        segments = await asyncio.to_thread(
            fetch_transcript,
            video_id=video_id,
            languages=_transcript_languages_from_settings(),
            **transcript_options_from_settings(DEPS.settings),
        )
    except TranscriptError as exc:
        if not _looks_like_missing_subtitles_error(exc):
            await message.answer(html_escape(f"Не удалось получить субтитры: {exc}", quote=False))
            return
        details = _video_info_text(info_title, info_duration, video_id)
        await message.answer(
            html_escape(
                "Не удалось получить субтитры видео.\n"
                f"Причина: {str(exc)[:700]}\n"
                "Можно сделать транскрипцию через Whisper (OpenAI).\n"
                f"{details}",
                quote=False,
            ),
            reply_markup=_whisper_confirm_keyboard(video_id),
        )
        return
    except Exception as exc:
        logging.error("Unexpected /transcribe subtitles failure for chat_id=%s: %s", message.chat.id, exc, exc_info=True)
        await message.answer("Внутренняя ошибка при получении субтитров.")
        return

    transcript_text = _render_transcript_txt(segments)
    if not transcript_text:
        await message.answer("Субтитры были получены, но текст пустой.")
        return

    payload = (transcript_text.strip() + "\n").encode("utf-8")
    max_bytes = 48 * 1024 * 1024
    if len(payload) > max_bytes:
        await message.answer("Транскрипт слишком большой для отправки одним TXT-файлом.")
        return

    details = _video_info_text(info_title, info_duration, video_id)
    await message.answer_document(
        document=BufferedInputFile(
            payload,
            filename=_transcript_document_name(video_id, "captions"),
        ),
        caption=html_escape(f"Готово. Транскрипция из субтитров.\n{details}", quote=False),
    )


@router.callback_query(F.data.startswith(TRANSCRIBE_WHISPER_CONFIRM_PREFIX))
async def cb_transcribe_whisper_confirm(callback: CallbackQuery) -> None:
    message = callback.message
    if message is None:
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return

    chat_id = message.chat.id
    if not _is_allowed(chat_id):
        await callback.answer("Доступ запрещен.", show_alert=True)
        return

    raw_data = callback.data or ""
    try:
        video_id = extract_video_id(raw_data.split(TRANSCRIBE_WHISPER_CONFIRM_PREFIX, 1)[1])
    except Exception:
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return

    await callback.answer("Подтверждено. Запускаю Whisper...")

    async def _send_text(text: str) -> None:
        await callback.bot.send_message(chat_id=chat_id, text=html_escape(text, quote=False))

    async def _send_document(doc: BufferedInputFile, caption: str) -> None:
        await callback.bot.send_document(
            chat_id=chat_id,
            document=doc,
            caption=html_escape(caption, quote=False),
        )

    await _run_whisper_transcription_to_txt(
        chat_id=chat_id,
        video_id=video_id,
        send_text=_send_text,
        send_document=_send_document,
    )


@router.message(Command("ai"))
async def cmd_ai(message: Message) -> None:
    await _handle_ai_command(message)


@router.message(Command("ai_long"))
async def cmd_ai_long(message: Message) -> None:
    await _handle_ai_command(message, long_summary=True)


async def _handle_ai_command(message: Message, *, long_summary: bool = False) -> None:
    user_id = _ensure_user_id(message)
    if not user_id:
        await message.answer(html_escape("Доступ запрещен.", quote=False))
        return

    try:
        request = parse_ai_request_text(message.text or "")
    except ValueError:
        command = "/ai_long" if long_summary else "/ai"
        source = "youtube_url_or_video_id" if long_summary else "youtube_url_or_video_id_or_page_url"
        await message.answer(
            html_escape(
                f"Использование: {command} <{source}> [дополнительный фокус]\n"
                f"Пример: {command} https://www.youtube.com/watch?v=dQw4w9WgXcQ "
                "Выдели только практические выводы и риски.",
                quote=False,
            )
        )
        return

    async def _send_text(
        text: str,
        reply_markup: Optional[InlineKeyboardMarkup] = None,
    ) -> Optional[Message]:
        return await message.answer(
            html_escape(text, quote=False),
            reply_markup=reply_markup,
        )

    await _run_ai_summary(
        message.chat.id,
        request.video_url,
        request.custom_prompt,
        _send_text,
        source_request_message=message,
        long_summary=long_summary,
    )


def _bullshit_usage_text() -> str:
    return (
        "Использование: /bullshit <youtube_channel_url_or_channel_id> [videos=15] [top=5]\n"
        "Примеры:\n"
        "/bullshit https://www.youtube.com/@somechannel videos=20 top=5\n"
        "/bullshit UC_x5XG1OV2P6uZZ5FSM9Ttw top=3"
    )


@router.message(Command("bullshit"))
async def cmd_bullshit(message: Message) -> None:
    user_id = _ensure_user_id(message)
    if not user_id:
        await message.answer(html_escape("Доступ запрещен.", quote=False))
        return

    default_max_videos = max(1, int(getattr(DEPS.settings, "AI_BULLSHIT_MAX_VIDEOS", 15)))
    default_top_k = max(1, int(getattr(DEPS.settings, "AI_BULLSHIT_TOP_K", 5)))
    try:
        request = parse_bullshit_request_text(
            message.text or "",
            default_max_videos=default_max_videos,
            default_top_k=default_top_k,
        )
    except ValueError as exc:
        details = str(exc)
        if details in {"bad_command"}:
            details = _bullshit_usage_text()
        await message.answer(html_escape(details, quote=False))
        return

    channel_ref = request.channel_ref
    channel_id = channel_ref if _looks_like_channel_id(channel_ref) else None
    if not channel_id:
        await message.answer("Определяю channel_id...")
        channel_id = await _extract_youtube_channel_id(channel_ref)
    if not channel_id:
        await message.answer(
            html_escape(
                "Не удалось определить channel_id.\n" + _bullshit_usage_text(),
                quote=False,
            )
        )
        return

    await message.answer(
        html_escape(
            f"Собираю последние видео канала ({request.max_videos}) и выбираю top-{request.top_k} "
            "подозрительных для проверки.",
            quote=False,
        )
    )

    try:
        result = await run_bullshit_detector(
            DEPS.settings,
            channel_id=channel_id,
            max_videos=request.max_videos,
            top_k=request.top_k,
        )
    except BullshitDetectorError as exc:
        await message.answer(html_escape(f"/bullshit не выполнен: {exc}", quote=False))
        return
    except Exception as exc:
        logging.error(
            "Unexpected /bullshit failure for chat_id=%s: %s",
            message.chat.id,
            exc,
            exc_info=True,
        )
        await message.answer("Внутренняя ошибка при анализе /bullshit.")
        return

    selected_lines: list[str] = []
    for idx, video in enumerate(result.analyzed_videos, start=1):
        reason = "; ".join(video.suspicion_reasons[:2]) if video.suspicion_reasons else "нет сигналов"
        selected_lines.append(f"{idx}. {video.title} ({video.suspicion_score}%) — {reason}")
    if not selected_lines:
        selected_lines.append("- Нет доступных видео для итогового анализа.")

    skipped_line = ""
    if result.skipped_videos:
        skipped_line = f"\nПропущено видео из shortlist: {len(result.skipped_videos)}."

    await message.answer(
        html_escape(
            f"Channel ID: {result.channel_id}\n"
            f"Просканировано последних видео: {result.scanned_count}\n"
            f"Отобрано в shortlist: {result.shortlisted_count}\n"
            f"Проанализировано: {len(result.analyzed_videos)}{skipped_line}\n\n"
            f"Shortlist:\n" + "\n".join(selected_lines),
            quote=False,
        )
    )

    for chunk in split_message_chunks(result.raw_analysis_text):
        await message.answer(html_escape(chunk, quote=False))


@router.callback_query(F.data == MARK_SEEN_CALLBACK_DATA)
async def cb_mark_seen(callback: CallbackQuery) -> None:
    message = callback.message
    if message is None:
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return

    chat_id = message.chat.id
    if not _is_allowed(chat_id):
        await callback.answer("Доступ запрещен.", show_alert=True)
        return

    try:
        await message.delete()
        await callback.answer("Удалено.")
    except Exception as exc:
        logging.debug(
            "Failed to delete viewed message for chat_id=%s: %s",
            chat_id,
            exc,
            exc_info=True,
        )
        await callback.answer("Не удалось удалить сообщение.", show_alert=True)


@router.callback_query(F.data.startswith("myshows:watched:"))
async def cb_myshows_watched(callback: CallbackQuery) -> None:
    message = callback.message
    if message is None or not _is_allowed(message.chat.id):
        await callback.answer("Доступ запрещён.", show_alert=True)
        return
    chat_id = message.chat.id
    client = DEPS.scheduler.myshows
    if client is None or not client.allows(chat_id):
        await callback.answer("MyShows не подключён.", show_alert=True)
        return
    try:
        card_id = int(callback.data.removeprefix("myshows:watched:"))
    except ValueError:
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return
    episode = card_episode(chat_id, card_id)
    if episode is None:
        await callback.answer("Запись недоступна.", show_alert=True)
        return
    feed_id, episode_id = episode
    try:
        await client.check_episode(episode_id)
    except MyShowsError as exc:
        await callback.answer(f"{exc} Можно повторить.", show_alert=True)
        return

    await DEPS.scheduler._enqueue_feed_poll(feed_id)
    await _finish_card_choice(callback, card_id, "done", label="Отмечено в MyShows ✓")


@router.callback_query(F.data.startswith("card:"))
async def cb_card_choice(callback: CallbackQuery) -> None:
    message = callback.message
    if message is None or not _is_allowed(message.chat.id):
        await callback.answer("Доступ запрещён.", show_alert=True)
        return
    try:
        _, status, raw_id = (callback.data or "").split(":", 2)
        card_id = int(raw_id)
    except (ValueError, TypeError):
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return
    if status not in {"done", "skipped", "someday"}:
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return
    await _finish_card_choice(callback, card_id, status)


async def _finish_card_choice(
    callback: CallbackQuery, card_id: int, status: str, label: Optional[str] = None
) -> None:
    message = callback.message
    found, message_ids = choose_card(message.chat.id, card_id, status)
    if not found:
        await callback.answer("Запись недоступна.", show_alert=True)
        return
    failed = False
    current_id = getattr(message, "message_id", None)
    for message_id in message_ids:
        if message_id == current_id:
            continue
        try:
            await callback.bot.delete_message(chat_id=message.chat.id, message_id=message_id)
        except Exception:
            failed = True
    try:
        await message.delete()
    except Exception:
        failed = True
    label = label or {"done": "Отмечено ✓", "skipped": "Пропущено", "someday": "Добавлено в Someday"}[status]
    await callback.answer(label if not failed else f"{label}, но не все сообщения удалось удалить.", show_alert=failed)


def _someday_markup(view_id: int, page: int, cards: list[CardEntry], has_more: bool) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for number, card in enumerate(cards, start=1):
        row = [
            InlineKeyboardButton(text=f"✓ {number}", callback_data=f"sm:a:{view_id}:{page}:{card.id}:d"),
        ]
        if card.kind in SOMEDAY_SERIES_KINDS:
            if card.kind == MYSHOWS_CHAT_CARD_KIND:
                row.append(InlineKeyboardButton(
                    text=f"Вернуть в очередь {number}", callback_data=f"sm:a:{view_id}:{page}:{card.id}:r",
                ))
        else:
            row.append(InlineKeyboardButton(
                text=f"Skip {number}", callback_data=f"sm:a:{view_id}:{page}:{card.id}:s",
            ))
            if _single_http_link(card.link or ""):
                row.append(InlineKeyboardButton(
                    text=f"AI {number}", callback_data=f"sm:ai:{view_id}:{page}:{card.id}",
                ))
        if card.kind == "ai" and card.body:
            row.append(InlineKeyboardButton(text=f"Подробнее {number}", callback_data=f"sm:d:{card.id}"))
        rows.append(row)
    navigation = []
    if page > 1:
        navigation.append(InlineKeyboardButton(text="Back", callback_data=f"sm:b:{view_id}:{page - 1}"))
    if has_more and cards:
        navigation.append(
            InlineKeyboardButton(text="More", callback_data=f"sm:m:{view_id}:{page}:{cards[-1].id}")
        )
    if navigation:
        rows.append(navigation)
    rows.append([InlineKeyboardButton(text="Закрыть", callback_data="sm:close")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _someday_text(page: int, cards: list[CardEntry], has_more: bool) -> str:
    heading = f"<b>Someday · страница {page}</b>" if page > 1 or has_more else "<b>Someday</b>"
    if not cards:
        return f"{heading}\nСписок пуст."
    lines = [heading]
    series_heading = False
    for number, card in enumerate(cards, start=1):
        if card.kind in SOMEDAY_SERIES_KINDS and not series_heading:
            lines.extend(["", "<b>Сериалы</b>"])
            series_heading = True
        link = (card.link or "").strip()
        title = linked_title(card.title[:160], link, card.duration_sec)
        lines.append(f"{number}. {title}")
        if card.kind == "ai" and card.body:
            preview = " ".join(card.body.split())[:150]
            lines.append(f"   {html_escape(preview, quote=False)}…")
    return "\n".join(lines)


async def _show_someday_page(message: Message, user_id: int, view_id: int, page: int, *, edit: bool) -> bool:
    result = get_someday_page(user_id, view_id, page)
    if result is None:
        return False
    cards, has_more = result
    while edit and not cards and page > 1:
        page -= 1
        result = get_someday_page(user_id, view_id, page)
        if result is None:
            return False
        cards, has_more = result
    if edit and not cards:
        try:
            await message.delete()
            return True
        except Exception as exc:
            logging.debug("Could not delete empty /someday list message: %s", exc)
    text = _someday_text(page, cards, has_more)
    markup = _someday_markup(view_id, page, cards, has_more)
    if edit:
        await message.edit_text(text, reply_markup=markup)
    else:
        await message.answer(text, reply_markup=markup)
    return True


async def open_someday(message: Message) -> bool:
    user_id = _ensure_user_id(message)
    if user_id is None:
        await message.answer("Доступ запрещён.")
        return False
    view_id = start_someday_view(user_id)
    return await _show_someday_page(message, user_id, view_id, 1, edit=False)


@router.message(Command("someday", "myshows_later"))
async def cmd_someday(message: Message) -> None:
    if await open_someday(message):
        try:
            await message.delete()
        except Exception as exc:
            logging.debug("Could not delete /someday command message: %s", exc)


@router.callback_query(F.data.startswith("sm:"))
async def cb_someday(callback: CallbackQuery) -> None:
    message = callback.message
    if message is None or not _is_allowed(message.chat.id):
        await callback.answer("Доступ запрещён.", show_alert=True)
        return
    if callback.data == "sm:close":
        try:
            await message.delete()
        except Exception as exc:
            logging.debug("Could not close /someday list message: %s", exc)
            await callback.answer("Не удалось удалить сообщение.", show_alert=True)
        else:
            await callback.answer()
        return
    with session_scope() as session:
        user = session.query(User).filter(User.chat_id == message.chat.id).first()
        user_id = user.id if user else None
    if user_id is None:
        await callback.answer("Пользователь не найден.", show_alert=True)
        return
    parts = (callback.data or "").split(":")
    try:
        action = parts[1]
        if action == "d" and len(parts) == 3:
            card_id = int(parts[2])
            with session_scope() as session:
                card = session.get(CardEntry, card_id)
                body = card.body if card and card.user_id == user_id and card.status == "someday" else None
            if not body:
                await callback.answer("Запись недоступна.", show_alert=True)
                return
            await callback.answer()
            for chunk in split_message_chunks(body):
                await callback.bot.send_message(chat_id=message.chat.id, text=html_escape(chunk, quote=False))
            return
        if action == "ai" and len(parts) == 5:
            view_id, page, card_id = (int(value) for value in parts[2:5])
            current = get_someday_page(user_id, view_id, page)
            card = next((entry for entry in current[0] if entry.id == card_id), None) if current else None
            link = _single_http_link(card.link or "") if card and card.kind not in SOMEDAY_SERIES_KINDS else None
            if not link:
                await callback.answer("Запись недоступна. Откройте /someday снова.", show_alert=True)
                return
            await callback.answer("Запускаю /ai...")

            async def _send_text(
                text: str,
                reply_markup: Optional[InlineKeyboardMarkup] = None,
            ) -> Optional[Message]:
                return await callback.bot.send_message(
                    chat_id=message.chat.id,
                    text=html_escape(text, quote=False),
                    reply_markup=reply_markup,
                )

            if await _run_ai_summary(message.chat.id, link, None, _send_text):
                choose_card(message.chat.id, card_id, "done")
                await _show_someday_page(message, user_id, view_id, page, edit=True)
            return
        view_id = int(parts[2])
        page = int(parts[3])
        if action == "m" and len(parts) == 5:
            if not advance_someday_view(user_id, view_id, page, int(parts[4])):
                await callback.answer("Список изменился. Откройте /someday снова.", show_alert=True)
                return
            page += 1
        elif action == "b" and len(parts) == 4:
            pass
        elif action == "a" and len(parts) == 6:
            status = {"d": "done", "s": "skipped", "r": "resume"}[parts[5]]
            card_id = int(parts[4])
            current = get_someday_page(user_id, view_id, page)
            card = next((entry for entry in current[0] if entry.id == card_id), None) if current else None
            if card is None:
                await callback.answer("Список изменился. Откройте /someday снова.", show_alert=True)
                return
            if status == "skipped" and card.kind in SOMEDAY_SERIES_KINDS:
                await callback.answer("Откройте /someday снова, чтобы обновить кнопки.", show_alert=True)
                return
            if card.kind == MYSHOWS_CHAT_CARD_KIND:
                service = DEPS.myshows_chat
                try:
                    found = service is not None and await service.choose_saved(
                        message, callback.from_user.id, card_id, status,
                    )
                except RejectedToken:
                    await callback.answer("MyShows отклонил токен. Замени его через /myshows.", show_alert=True)
                    return
                except (ChatMyShowsError, InvalidToken):
                    await callback.answer("Запрос MyShows не завершился. Можно повторить.", show_alert=True)
                    return
            elif status == "resume":
                found = False
            else:
                found, _ = choose_card(message.chat.id, card_id, status)
            if not found:
                await callback.answer("Запись недоступна.", show_alert=True)
                return
        else:
            raise ValueError("Invalid Someday action")
    except (ValueError, IndexError, KeyError):
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return
    if not await _show_someday_page(message, user_id, view_id, page, edit=True):
        await callback.answer("Откройте /someday снова.", show_alert=True)
        return
    await callback.answer()


@router.callback_query(F.data.startswith("ai:item:"))
async def cb_ai_item(callback: CallbackQuery) -> None:
    message = callback.message
    if message is None:
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return

    chat_id = message.chat.id
    if not _is_allowed(chat_id):
        await callback.answer("Доступ запрещен.", show_alert=True)
        return

    raw_data = callback.data or ""
    try:
        item_id = int(raw_data.split(":", 2)[2])
    except Exception:
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return

    error_text: Optional[str] = None
    video_url = ""
    with session_scope() as s:
        user = s.query(User).filter(User.chat_id == chat_id).first()
        item = s.get(Item, item_id)
        if not user or not item:
            error_text = "Запись не найдена."
        else:
            feed = s.get(Feed, item.feed_id)
            if not feed or feed.user_id != user.id:
                error_text = "Запись недоступна."
            else:
                video_url = (item.link or "").strip()
                if not video_url:
                    error_text = "У записи нет ссылки."

    if error_text:
        await callback.answer(error_text, show_alert=True)
        return

    await callback.answer("Запускаю /ai...")

    async def _send_text(
        text: str,
        reply_markup: Optional[InlineKeyboardMarkup] = None,
    ) -> Optional[Message]:
        return await callback.bot.send_message(
            chat_id=chat_id,
            text=html_escape(text, quote=False),
            reply_markup=reply_markup,
        )

    await _run_ai_summary(
        chat_id, video_url, None, _send_text,
        card_message=message, existing_card_id=ensure_item_card(chat_id, item_id),
        retry_callback=raw_data,
    )


@router.callback_query(F.data.startswith("ai:link:"))
async def cb_ai_link(callback: CallbackQuery) -> None:
    message = callback.message
    if message is None or not _is_allowed(message.chat.id):
        await callback.answer("Доступ запрещён.", show_alert=True)
        return
    try:
        card_id = int((callback.data or "").split(":", 2)[2])
    except (ValueError, IndexError):
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return
    with session_scope() as session:
        user = session.query(User).filter(User.chat_id == message.chat.id).first()
        card = session.get(CardEntry, card_id)
        link = card.link if user and card and card.user_id == user.id and card.kind == "link" else None
    if not link or not _single_http_link(link):
        await callback.answer("Запись недоступна.", show_alert=True)
        return
    await callback.answer("Запускаю /ai...")

    async def _send_text(
        text: str,
        reply_markup: Optional[InlineKeyboardMarkup] = None,
    ) -> Optional[Message]:
        return await callback.bot.send_message(
            chat_id=message.chat.id,
            text=html_escape(text, quote=False),
            reply_markup=reply_markup,
        )

    await _run_ai_summary(
        message.chat.id, link, None, _send_text,
        card_message=message, existing_card_id=card_id, retry_callback=callback.data,
    )


@router.callback_query(F.data.startswith("ai:whisper:"))
async def cb_ai_whisper(callback: CallbackQuery) -> None:
    message = callback.message
    if message is None:
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return

    chat_id = message.chat.id
    if not _is_allowed(chat_id):
        await callback.answer("Доступ запрещен.", show_alert=True)
        return

    raw_data = callback.data or ""
    try:
        video_id = extract_video_id(raw_data.split(":", 2)[2])
    except Exception:
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return

    await callback.answer("Запускаю Whisper...")

    async def _send_text(
        text: str,
        reply_markup: Optional[InlineKeyboardMarkup] = None,
    ) -> Optional[Message]:
        return await callback.bot.send_message(
            chat_id=chat_id,
            text=html_escape(text, quote=False),
            reply_markup=reply_markup,
        )

    watch_url = f"https://www.youtube.com/watch?v={video_id}"
    with session_scope() as session:
        card_id = (
            session.query(CardEntry.id)
            .join(CardMessage, CardMessage.card_id == CardEntry.id)
            .join(User, User.id == CardEntry.user_id)
            .filter(User.chat_id == chat_id, CardMessage.chat_id == chat_id,
                    CardMessage.message_id == message.message_id)
            .order_by(CardEntry.id.desc()).limit(1)
            .scalar()
        )
    await _run_ai_summary(
        chat_id, watch_url, None, _send_text, force_whisper=True,
        card_message=message, existing_card_id=card_id, retry_callback=raw_data,
    )


@router.callback_query(F.data.startswith("subscribe:card:"))
async def cb_subscribe_card(callback: CallbackQuery) -> None:
    message = callback.message
    if message is None or not _is_allowed(message.chat.id):
        await callback.answer("Доступ запрещён.", show_alert=True)
        return
    try:
        card_id = int((callback.data or "").removeprefix("subscribe:card:"))
    except ValueError:
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return
    with session_scope() as session:
        user = session.query(User).filter(User.chat_id == message.chat.id).first()
        card = session.get(CardEntry, card_id)
        if user is None or card is None or card.user_id != user.id or not _looks_like_channel_id(
            card.youtube_channel_id or ""
        ):
            await callback.answer("Запись недоступна.", show_alert=True)
            return
        user_id, channel_id, link = user.id, card.youtube_channel_id, card.link
    # Old cards may contain an ID extracted from channel recommendations.
    # Resolve ownership again before creating or re-enabling a subscription.
    _, verified_channel_id = await _link_card_details(link or "")
    if not _looks_like_channel_id(verified_channel_id or ""):
        await callback.answer("Не удалось проверить канал. Попробуй ещё раз.", show_alert=True)
        return
    channel_id = verified_channel_id
    with session_scope() as session:
        card = session.get(CardEntry, card_id)
        if card is None or card.user_id != user_id:
            await callback.answer("Запись недоступна.", show_alert=True)
            return
        card.youtube_channel_id = channel_id
        feed = _channel_feed(session, user_id, channel_id)
        existing = feed is not None
        already_enabled = existing and feed.enabled
        if existing:
            feed.enabled = True
            feed_id, interval = feed.id, feed.poll_interval_min
    await callback.answer("Уже подписаны." if already_enabled else "Подписываю…")
    try:
        if existing:
            if not already_enabled:
                DEPS.scheduler.schedule_feed_poll(feed_id, interval)
        else:
            await _create_feed_and_seed_reply(
                message, user_id,
                f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}",
                "digest", None, DEPS.settings.DEFAULT_POLL_INTERVAL_MIN, None,
            )
    except Exception:
        logging.exception("Could not subscribe from card %s", card_id)
        await message.answer("Не удалось завершить подписку. Попробуй ещё раз.")
        return
    rows = [
        [button for button in row if not (button.callback_data or "").startswith("subscribe:card:")]
        for row in (message.reply_markup.inline_keyboard if message.reply_markup else [])
    ]
    try:
        await message.edit_reply_markup(
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[row for row in rows if row])
        )
    except Exception as exc:
        if "message is not modified" not in str(exc).lower():
            logging.debug("Could not remove subscription button from card %s", card_id)


@router.message(Command("youtube"))
@_delete_management_command
async def cmd_youtube(message: Message) -> None:
    """Добавить ленту YouTube по ссылке на канал.
    
    Автоматически определяет channel_id из различных форматов ссылок:
    - https://www.youtube.com/channel/CHANNEL_ID
    - https://www.youtube.com/@CHANNEL_HANDLE
    - https://www.youtube.com/c/CHANNEL_NAME
    - https://www.youtube.com/user/USERNAME
    
    Формат: /youtube <youtube_link> [mode=...] [label=...] [interval=10] [time=HH:MM]
    """
    user_id = _ensure_user_id(message)
    if not user_id:
        await message.answer("Доступ запрещен.")
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer(
            "Использование: /youtube <youtube_link> [mode=immediate|digest|on_demand] [label=...] [interval=10] [time=HH:MM]\n\n"
            "Поддерживаемые форматы ссылок:\n"
            "- https://www.youtube.com/channel/CHANNEL_ID\n"
            "- https://www.youtube.com/@CHANNEL_HANDLE\n"
            "- https://www.youtube.com/c/CHANNEL_NAME\n"
            "- https://www.youtube.com/user/USERNAME"
        )
        return
    
    # Extract URL and parse additional arguments
    rest = parts[1]
    # Split by spaces, URL is first part (may contain query params)
    url_parts = rest.split()
    youtube_url = url_parts[0]
    
    # Parse additional arguments
    mode = "immediate"
    label = None
    interval = DEPS.settings.DEFAULT_POLL_INTERVAL_MIN
    digest_time = None
    for a in url_parts[1:]:
        aval = a.strip().lower()
        if aval in ("immediate", "digest", "on_demand"):
            mode = aval
        elif a.startswith("mode="):
            mode = a.split("=", 1)[1]
        elif a.startswith("label="):
            label = a.split("=", 1)[1]
        elif a.startswith("interval="):
            try:
                interval = int(a.split("=", 1)[1])
            except Exception:
                pass
        elif a.startswith("time="):
            digest_time = a.split("=", 1)[1] or None
    
    # Extract channel_id
    await message.answer("Определяю channel_id...")
    try:
        channel_id = await _extract_youtube_channel_id(youtube_url)
    except Exception as e:
        logging.error(f"Error extracting channel_id from {youtube_url}: {e}", exc_info=True)
        await message.answer(
            f"Ошибка при определении channel_id: {str(e)[:100]}\n"
            "Попробуйте использовать /channel с прямым channel_id."
        )
        return
    
    if not channel_id:
        logging.warning(f"Could not extract channel_id from URL: {youtube_url}")
        await message.answer(
            f"Не удалось определить channel_id из ссылки: {youtube_url}\n"
            "Убедитесь, что ссылка корректна, или используйте /channel с прямым channel_id.\n"
            "Проверьте логи сервера для деталей."
        )
        return
    
    url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    await _create_feed_and_seed_reply(message, user_id, url, mode, label, interval, digest_time)


@router.message(Command("channel"))
@_delete_management_command
async def cmd_channel(message: Message) -> None:
    """Добавить ленту YouTube по channel_id.

    Формат: /channel <channel_id> [mode=...] [label=...] [interval=10] [time=HH:MM]
    """
    user_id = _ensure_user_id(message)
    if not user_id:
        await message.answer("Доступ запрещен.")
        return
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer(
            "Использование: /channel <channel_id> [mode=immediate|digest|on_demand] [label=...] [interval=10] [time=HH:MM]"
        )
        return
    channel_id = parts[1]
    mode = "immediate"
    label = None
    interval = DEPS.settings.DEFAULT_POLL_INTERVAL_MIN
    digest_time = None
    for a in parts[2:]:
        aval = a.strip().lower()
        if aval in ("immediate", "digest", "on_demand"):
            mode = aval
        elif a.startswith("mode="):
            mode = a.split("=", 1)[1]
        elif a.startswith("label="):
            label = a.split("=", 1)[1]
        elif a.startswith("interval="):
            try:
                interval = int(a.split("=", 1)[1])
            except Exception:
                pass
        elif a.startswith("time="):
            digest_time = a.split("=", 1)[1] or None
    url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    await _create_feed_and_seed_reply(message, user_id, url, mode, label, interval, digest_time)


@router.message(Command("playlist"))
@_delete_management_command
async def cmd_playlist(message: Message) -> None:
    """Добавить ленту YouTube по playlist_id.

    Формат: /playlist <playlist_id> [mode=...] [label=...] [interval=10] [time=HH:MM]
    """
    user_id = _ensure_user_id(message)
    if not user_id:
        await message.answer("Доступ запрещен.")
        return
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer(
            "Использование: /playlist <playlist_id> [mode=immediate|digest|on_demand] [label=...] [interval=10] [time=HH:MM]"
        )
        return
    playlist_id = parts[1]
    mode = "immediate"
    label = None
    interval = DEPS.settings.DEFAULT_POLL_INTERVAL_MIN
    digest_time = None
    for a in parts[2:]:
        aval = a.strip().lower()
        if aval in ("immediate", "digest", "on_demand"):
            mode = aval
        elif a.startswith("mode="):
            mode = a.split("=", 1)[1]
        elif a.startswith("label="):
            label = a.split("=", 1)[1]
        elif a.startswith("interval="):
            try:
                interval = int(a.split("=", 1)[1])
            except Exception:
                pass
        elif a.startswith("time="):
            digest_time = a.split("=", 1)[1] or None
    url = f"https://www.youtube.com/feeds/videos.xml?playlist_id={playlist_id}"
    await _create_feed_and_seed_reply(message, user_id, url, mode, label, interval, digest_time)


@router.message(Command("addfeed"))
@_delete_management_command
async def cmd_addfeed(message: Message) -> None:
    """Добавить ленту по URL.

    Формат: /addfeed <url> [mode=immediate|digest|on_demand] [label=...] [interval=10] [time=HH:MM]
    """
    user_id = _ensure_user_id(message)
    if not user_id:
        await message.answer("Доступ запрещен.")
        return
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer(
            "Использование: /addfeed <url> [mode=immediate|digest|on_demand] [label=...] [interval=10] [time=HH:MM]"
        )
        return
    url = parts[1]
    mode = "immediate"
    label = None
    interval = DEPS.settings.DEFAULT_POLL_INTERVAL_MIN
    digest_time = None
    for a in parts[2:]:
        aval = a.strip().lower()
        if aval in ("immediate", "digest", "on_demand"):
            mode = aval
        elif a.startswith("mode="):
            mode = a.split("=", 1)[1]
        elif a.startswith("label="):
            label = a.split("=", 1)[1]
        elif a.startswith("interval="):
            try:
                interval = int(a.split("=", 1)[1])
            except Exception:
                pass
        elif a.startswith("time="):
            digest_time = a.split("=", 1)[1] or None
    await _create_feed_and_seed_reply(message, user_id, url, mode, label, interval, digest_time)


@router.message(Command("addeventsource"))
@_delete_management_command
async def cmd_addeventsource(message: Message) -> None:
    """Добавить источник событий (JSON или ICS).

    Формат: /addeventsource <url> [type=json|ics] [label=...] [interval=1]

    Ожидаемый формат для type=json:
    {"events":[{"id":"...", "title":"...", "link":"...", "start_at":"2026-02-08T19:30:00+03:00"}]}
    """
    user_id = _ensure_user_id(message)
    if not user_id:
        await message.answer("Доступ запрещен.")
        return
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer(
            "Использование: /addeventsource <url> [type=json|ics] [label=...] [interval=1]\n"
            "Для JSON: массив событий или объект с полем events.\n"
            "Каждое событие: id (рекомендуется), title, link/url, start_at.\n"
            "Для ICS: стандартный .ics с VEVENT."
        )
        return
    url = parts[1]
    label = None
    interval = 1
    source_type = "event_ics" if url.lower().split("?", 1)[0].endswith(".ics") else "event_json"
    for a in parts[2:]:
        aval = a.strip().lower()
        if aval in {"json", "ics"}:
            source_type = "event_ics" if aval == "ics" else "event_json"
        elif a.startswith("type="):
            tv = a.split("=", 1)[1].strip().lower()
            if tv in {"json", "ics"}:
                source_type = "event_ics" if tv == "ics" else "event_json"
        elif a.startswith("label="):
            label = a.split("=", 1)[1]
        elif a.startswith("interval="):
            try:
                interval = max(1, int(a.split("=", 1)[1]))
            except Exception:
                pass
    if source_type == "event_ics":
        url = _normalize_ics_url(url)
    await _create_event_source_feed_reply(message, user_id, url, label, interval, source_type=source_type)


@router.message(Command("addmyshows"))
@_delete_management_command
async def cmd_addmyshows(message: Message) -> None:
    with session_scope() as session:
        connected = session.get(MyShowsConnection, message.chat.id) is not None
    if connected:
        await message.answer("Подключение MyShows уже настроено. Управляй им через /myshows.")
        return
    client = DEPS.scheduler.myshows
    if message.chat.type != "private" or not _is_allowed(message.chat.id):
        await message.answer("MyShows подключается в личном чате с ботом.")
        return
    if client is None or not client.allows(message.chat.id):
        await message.answer("Укажи настройки MyShows в окружении тестового бота.")
        return
    try:
        await client.unwatched()
    except MyShowsError as exc:
        await message.answer(str(exc))
        return
    user_id = _ensure_user_id(message)
    interval = max(1, DEPS.settings.DEFAULT_POLL_INTERVAL_MIN)
    with session_scope() as session:
        feed = session.query(Feed).filter_by(user_id=user_id, type=MYSHOWS_FEED_TYPE).first()
        if feed is None:
            feed = Feed(user_id=user_id, type=MYSHOWS_FEED_TYPE, url=MYSHOWS_SOURCE_URL, name="MyShows")
            session.add(feed)
        feed.enabled = True
        feed.mode = "immediate"
        feed.poll_interval_min = interval
        session.flush()
        feed_id = feed.id

    DEPS.scheduler.schedule_feed_poll(feed_id, interval)
    await DEPS.scheduler._enqueue_feed_poll(feed_id)
    await message.answer(f"MyShows подключён (id={feed_id}).")


@router.message(Command("addics"))
@_delete_management_command
async def cmd_addics(message: Message) -> None:
    """Добавить источник событий в формате ICS.

    Формат: /addics <url> [label=...] [interval=60]
    """
    user_id = _ensure_user_id(message)
    if not user_id:
        await message.answer("Доступ запрещен.")
        return
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer("Использование: /addics <url> [label=...] [interval=60]")
        return
    url = parts[1]
    label = None
    interval = 60
    for a in parts[2:]:
        if a.startswith("label="):
            label = a.split("=", 1)[1]
        elif a.startswith("interval="):
            try:
                interval = max(1, int(a.split("=", 1)[1]))
            except Exception:
                pass
    url = _normalize_ics_url(url)
    await _create_event_source_feed_reply(message, user_id, url, label, interval, source_type="event_ics")


@router.message(Command("addevents"))
@_delete_management_command
async def cmd_addevents(message: Message) -> None:
    """Массовое добавление событий прямо из текста в Telegram.

    Формат:
      /addevents [feed=<id>|<id>] [label=...] [interval=1]
      <start_at>;<title>;<link>
      <start_at>;<title>;<link>
    """
    user_id = _ensure_user_id(message)
    if not user_id:
        await message.answer("Доступ запрещен.")
        return

    text = message.text or ""
    head, sep, body = text.partition("\n")
    parts = head.split()

    # If no block provided - show short help.
    if not sep or not body.strip():
        await message.answer(
            "Использование:\n"
            "/addevents [feed=<id>|<id>] [label=...] [interval=1]\\n"
            "2026-02-10T19:30:00+03:00;Женщины. Короткая программа;https://...\\n"
            "2026-02-10 21:00;Мужчины. Короткая программа;https://...\n\n"
            "Разделитель только ';'. Если в названии есть ';', берите поле в двойные кавычки."
        )
        return

    feed_id: Optional[int] = None
    label: Optional[str] = None
    interval_opt: Optional[int] = None
    bad_args: list[str] = []
    for tok in parts[1:]:
        if tok.isdigit() and feed_id is None:
            feed_id = int(tok)
        elif tok.startswith("feed="):
            try:
                feed_id = int(tok.split("=", 1)[1])
            except Exception:
                bad_args.append(tok)
        elif tok.startswith("label="):
            label = tok.split("=", 1)[1]
        elif tok.startswith("interval="):
            try:
                interval_opt = max(1, int(tok.split("=", 1)[1]))
            except Exception:
                bad_args.append(tok)
        else:
            bad_args.append(tok)
    if bad_args:
        await message.answer("Не понял параметры: " + " ".join(bad_args))
        return

    with session_scope() as s:
        if feed_id is not None:
            feed = s.get(Feed, feed_id)
            if not feed or feed.user_id != user_id:
                await message.answer("Лента не найдена.")
                return
            if (feed.type or "").strip().lower() not in ("event_json", "event_ics", "event_manual"):
                await message.answer(
                    "Эта лента не подходит для событий. Укажите event-ленту или не указывайте feed, "
                    "тогда будет создана новая."
                )
                return
            feed.enabled = True
            feed.mode = "immediate"
            if label is not None:
                feed.label = label
            if interval_opt is not None:
                feed.poll_interval_min = interval_opt
            elif not feed.poll_interval_min:
                feed.poll_interval_min = 1
            poll_interval = feed.poll_interval_min
        else:
            poll_interval = interval_opt or 1
            manual_url = (
                f"manual://events/{user_id}/{int(datetime.now(timezone.utc).timestamp() * 1000)}"
            )
            feed = Feed(
                user_id=user_id,
                url=manual_url,
                type="event_manual",
                label=label or "manual events",
                mode="immediate",
                poll_interval_min=poll_interval,
                enabled=True,
            )
            s.add(feed)
            s.flush()
            feed_id = feed.id

    assert feed_id is not None

    settings = Settings()
    parsed_items, errors = parse_bulk_events_text(body, settings.TZ)
    if not parsed_items:
        err_preview = "\n".join(errors[:8]) if errors else "Нет корректных строк."
        await message.answer(f"События не добавлены.\n{err_preview}")
        return

    created = 0
    updated = 0
    with session_scope() as s:
        feed = s.get(Feed, feed_id)
        for event in parsed_items:
            ext_id = str(event["external_id"])
            existing = (
                s.query(Item).filter(Item.feed_id == feed_id, Item.external_id == ext_id).first()
            )
            if existing:
                existing.title = str(event["title"])
                existing.link = str(event["link"])
                existing.published_at = event["published_at"]  # type: ignore[assignment]
                updated += 1
                continue
            it = Item(
                feed_id=feed_id,
                external_id=ext_id,
                title=str(event["title"]),
                link=str(event["link"]),
                published_at=event["published_at"],  # type: ignore[arg-type]
                categories=["event_start"],
                summary_hash=hashlib.sha1(
                    f"{event['title']}\n{event['link']}\n{event['published_at']}".encode("utf-8")
                ).hexdigest(),
            )
            s.add(it)
            created += 1
        # Make sure this feed is treated as manual events if newly adapted.
        if (feed.type or "").strip().lower() not in {"event_json", "event_ics"}:
            feed.type = "event_manual"

    DEPS.scheduler.schedule_feed_poll(feed_id, poll_interval)
    delivered = await DEPS.scheduler._deliver_due_event_starts(feed_id)

    msg = (
        f"Готово. Лента id={feed_id}. Добавлено: {created}, обновлено: {updated}, "
        f"отправлено старт-уведомлений: {delivered}."
    )
    if errors:
        msg += "\nОшибки парсинга (первые):\n" + "\n".join(errors[:8])
    await message.answer(msg)


@router.message(Command("list"))
@_delete_management_command
async def cmd_list(message: Message) -> None:
    """Показать список лент пользователя."""
    user_id = _ensure_user_id(message)
    if not user_id:
        await message.answer("Доступ запрещен.")
        return
    with session_scope() as s:
        feeds = s.query(Feed).filter(Feed.user_id == user_id).order_by(Feed.id.asc()).all()
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Закрыть", callback_data="list:close")]
        ])
        if not feeds:
            await message.answer(
                "У вас нет лент. Используйте /addfeed, /channel, /playlist, /addeventsource или /addics.",
                reply_markup=markup,
            )
            return
        lines = []
        for enabled, heading in ((True, "Включённые ленты:"), (False, "Выключенные ленты:")):
            section = [_format_feed_list_line(f) for f in feeds if f.enabled == enabled]
            if section:
                if lines:
                    lines.append("")
                lines.append(heading)
                lines.extend(section)
        # A YouTube preview makes Telegram interpret HH:MM as video timestamps.
        await message.answer(
            "\n".join(lines), parse_mode="HTML", disable_web_page_preview=True,
            reply_markup=markup,
        )


@router.callback_query(F.data == "list:close")
async def cb_list_close(callback: CallbackQuery) -> None:
    message = callback.message
    if message is None or not _is_allowed(message.chat.id):
        await callback.answer("Доступ запрещён.", show_alert=True)
        return
    try:
        await message.delete()
    except Exception as exc:
        logging.debug("Could not close /list message: %s", exc)
        await callback.answer("Не удалось удалить сообщение.", show_alert=True)
    else:
        await callback.answer()


@router.message(Command("remove"))
@_delete_management_command
async def cmd_remove(message: Message) -> None:
    """Удалить ленту."""
    user_id = _ensure_user_id(message)
    if not user_id:
        await message.answer("Доступ запрещен.")
        return
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer("Использование: /remove <feed_id>")
        return
    try:
        feed_id = int(parts[1])
    except Exception:
        await message.answer("Неверный id.")
        return
    with session_scope() as s:
        feed = s.get(Feed, feed_id)
        if not feed or feed.user_id != user_id:
            await message.answer("Лента не найдена.")
            return
        delete_feed_data(s, feed_id)
    DEPS.scheduler.unschedule_feed_poll(feed_id)
    await message.answer(f"Лента {feed_id} удалена.")


@router.message(Command("setmode"))
@_delete_management_command
async def cmd_setmode(message: Message) -> None:
    user_id = _ensure_user_id(message)
    if not user_id:
        await message.answer("Доступ запрещен.")
        return
    parts = (message.text or "").split()
    if len(parts) < 3:
        await message.answer("Использование: /setmode <feed_id> <mode> [HH:MM] [day=пт|daily]")
        return
    try:
        feed_id = int(parts[1])
    except Exception:
        await message.answer("Неверный id.")
        return

    mode = parts[2].strip().lower()
    allowed_modes = {"immediate", "digest", "on_demand"}
    if mode not in allowed_modes:
        await message.answer("Неверный режим. Доступные: immediate, digest, on_demand.")
        return

    def _normalize_hhmm(value: str) -> Optional[str]:
        if ":" not in value:
            return None
        hh, mm = value.split(":", 1)
        if not (hh.isdigit() and mm.isdigit()):
            return None
        if len(mm) != 2:
            return None
        try:
            h = int(hh)
            m = int(mm)
        except Exception:
            return None
        if h < 0 or h > 23 or m < 0 or m > 59:
            return None
        return f"{h:02d}:{m:02d}"

    digest_time_raw = None
    digest_time_provided = False
    digest_day_provided = False
    digest_weekday = None
    extra_parts: list[str] = []
    for p in parts[3:]:
        if p.startswith("day="):
            if digest_day_provided:
                extra_parts.append(p)
                continue
            digest_day_provided = True
            try:
                digest_weekday = parse_digest_day(p.split("=", 1)[1])
            except ValueError as exc:
                await message.answer(str(exc))
                return
        elif p.startswith("time="):
            digest_time_provided = True
            digest_time_raw = p.split("=", 1)[1].strip()
        else:
            normalized = _normalize_hhmm(p.strip())
            if normalized:
                if digest_time_provided:
                    extra_parts.append(p)
                else:
                    digest_time_provided = True
                    digest_time_raw = p.strip()
            else:
                extra_parts.append(p)

    if extra_parts:
        await message.answer(
            "Неверные параметры: " + " ".join(extra_parts) + ". Формат: /setmode <feed_id> <mode> [HH:MM] [day=пт|daily]"
        )
        return

    digest_time = None
    if digest_time_provided:
        digest_time = _normalize_hhmm(digest_time_raw or "")
        if not digest_time:
            await message.answer("Неверный формат времени. Используйте HH:MM, например 23:00.")
            return
        if mode != "digest":
            await message.answer("Время можно задавать только для режима digest.")
            return
    if digest_day_provided and mode != "digest":
        await message.answer("День можно задавать только для режима digest.")
        return
    with session_scope() as s:
        feed = s.get(Feed, feed_id)
        if not feed or feed.user_id != user_id:
            await message.answer("Лента не найдена.")
            return
        if feed.type == MYSHOWS_FEED_TYPE and mode != "immediate":
            await message.answer("MyShows поддерживает только режим immediate.")
            return
        feed.mode = mode
        if mode == "digest":
            if digest_day_provided:
                feed.digest_weekday = digest_weekday
            if digest_time_provided:
                feed.digest_time_local = digest_time
            elif not feed.digest_time_local:
                feed.digest_time_local = DEPS.settings.DIGEST_DEFAULT_TIME
        else:
            feed.digest_time_local = None
            feed.digest_weekday = None
        interval = feed.poll_interval_min
        new_mode = feed.mode
        new_time = feed.digest_time_local
        new_day = digest_day_label(feed.digest_weekday)
    # Reschedule polling job (unchanged interval)
    DEPS.scheduler.schedule_feed_poll(feed_id, interval)
    if new_mode == "digest":
        await message.answer(f"Режим обновлён для ленты {feed_id}: digest, {new_day}, время {new_time}.")
    else:
        await message.answer(f"Режим обновлён для ленты {feed_id}: {new_mode}.")


@router.message(Command("setfilter"))
@_delete_management_command
async def cmd_setfilter(message: Message) -> None:
    """Установить фильтры для ленты.

    Формат: /setfilter <feed_id|all> <json>
    Пример: /setfilter 1 {"include_keywords": ["обзор"], "exclude_keywords": ["стрим"]}
    """
    user_id = _ensure_user_id(message)
    if not user_id:
        await message.answer("Доступ запрещен.")
        return
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 3:
        await message.answer(
            'Использование: /setfilter <feed_id|all> <json>\n'
            'Пример: /setfilter 1 {"include_keywords": ["обзор"], "exclude_keywords": ["стрим"]}'
        )
        return
    try:
        feed_id = None if parts[1].lower() == "all" else int(parts[1])
    except Exception:
        await message.answer("Неверный id.")
        return
    try:
        filter_data = json.loads(parts[2])
    except json.JSONDecodeError as e:
        await message.answer(f"Неверный JSON: {str(e)}")
        return
    if not isinstance(filter_data, dict):
        await message.answer("Фильтры должны быть JSON-объектом.")
        return
    if "exclude_shorts" in filter_data and not isinstance(filter_data["exclude_shorts"], bool):
        await message.answer("exclude_shorts должен быть true или false.")
        return
    with session_scope() as s:
        if feed_id is None:
            feeds = s.query(Feed).filter(Feed.user_id == user_id).all()
        else:
            feed = s.get(Feed, feed_id)
            feeds = [feed] if feed and feed.user_id == user_id else []
        if not feeds:
            await message.answer("Лента не найдена.")
            return
        for feed in feeds:
            # Get or create rules
            rules = feed.rules
            if not rules:
                rules = FeedRule(feed_id=feed.id)
                s.add(rules)
            # Update rules from JSON
            if "include_keywords" in filter_data:
                rules.include_keywords = filter_data["include_keywords"]
            if "exclude_keywords" in filter_data:
                rules.exclude_keywords = filter_data["exclude_keywords"]
            if "include_regex" in filter_data:
                rules.include_regex = filter_data["include_regex"]
            if "exclude_regex" in filter_data:
                rules.exclude_regex = filter_data["exclude_regex"]
            if "require_all" in filter_data:
                rules.require_all = bool(filter_data["require_all"])
            if "case_sensitive" in filter_data:
                rules.case_sensitive = bool(filter_data["case_sensitive"])
            if "categories" in filter_data:
                rules.categories = filter_data["categories"]
            if "min_duration_sec" in filter_data:
                rules.min_duration_sec = filter_data["min_duration_sec"]
            if "max_duration_sec" in filter_data:
                rules.max_duration_sec = filter_data["max_duration_sec"]
            if "exclude_shorts" in filter_data:
                rules.exclude_shorts = filter_data["exclude_shorts"]
    await message.answer("Фильтры обновлены.")


@router.message(Command("digest"))
async def cmd_digest(message: Message) -> None:
    """Запустить дайджест вручную.

    Формат: /digest [feed_id|all]. Без аргумента проверяет все ленты.
    """
    user_id = _ensure_user_id(message)
    if not user_id:
        await message.answer("Доступ запрещен.")
        return
    parts = (message.text or "").split()
    arg = parts[1].lower() if len(parts) > 1 else "all"
    with session_scope() as s:
        if arg == "all":
            feeds = s.query(Feed).filter(Feed.user_id == user_id, Feed.enabled == True).all()
            feed_ids = [
                f.id for f in feeds
                if is_digest_source(f) and f.mode in {"digest", "on_demand"}
            ]
        else:
            try:
                feed_id = int(arg)
            except Exception:
                await message.answer("Неверный id.")
                return
            feed = s.get(Feed, feed_id)
            if not feed or feed.user_id != user_id:
                await message.answer("Лента не найдена.")
                return
            if not is_digest_source(feed):
                await message.answer("Для источников событий дайджест недоступен.")
                return
            if feed.mode not in {"digest", "on_demand"}:
                await message.answer("Лента не в режиме digest или on_demand.")
                return
            feed_ids = [feed_id]
    if not feed_ids:
        await message.answer("Нет активных лент в режиме digest или on_demand.")
    else:
        for fid in feed_ids:
            await DEPS.scheduler._send_digest_for_feed(fid, update_last_digest_at=False)
    try:
        await message.delete()
    except Exception as exc:
        logging.debug("Could not delete /digest command message: %s", exc)


@router.message(Command("mute"))
@_delete_management_command
async def cmd_mute(message: Message) -> None:
    """Отключить ленту (временно)."""
    user_id = _ensure_user_id(message)
    if not user_id:
        await message.answer("Доступ запрещен.")
        return
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer("Использование: /mute <feed_id>")
        return
    try:
        feed_id = int(parts[1])
    except Exception:
        await message.answer("Неверный id.")
        return
    with session_scope() as s:
        feed = s.get(Feed, feed_id)
        if not feed or feed.user_id != user_id:
            await message.answer("Лента не найдена.")
            return
        feed.enabled = False
        # Unschedule polling
        DEPS.scheduler.unschedule_feed_poll(feed_id)
    await message.answer(f"Лента {feed_id} отключена.")


@router.message(Command("unmute"))
@_delete_management_command
async def cmd_unmute(message: Message) -> None:
    """Включить ленту."""
    user_id = _ensure_user_id(message)
    if not user_id:
        await message.answer("Доступ запрещен.")
        return
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer("Использование: /unmute <feed_id>")
        return
    try:
        feed_id = int(parts[1])
    except Exception:
        await message.answer("Неверный id.")
        return
    with session_scope() as s:
        feed = s.get(Feed, feed_id)
        if not feed or feed.user_id != user_id:
            await message.answer("Лента не найдена.")
            return
        feed.enabled = True
        # Reschedule polling
        DEPS.scheduler.schedule_feed_poll(feed_id, feed.poll_interval_min)
    await message.answer(f"Лента {feed_id} включена.")


# Removed latest inspector


# Removed backfill utility


# Removed dedupe command; duplicates are handled on add


@router.message(F.text)
async def cmd_plain_link(message: Message) -> None:
    """Turn a message containing only one HTTP(S) URL into a saved card."""
    link = _single_http_link(message.text or "")
    if link is None:
        return
    user_id = _ensure_user_id(message)
    if user_id is None:
        await message.answer("Доступ запрещён.")
        return
    title, channel_id = await _link_card_details(link)
    duration_sec = await video_duration_for_link(link)
    card_id = ensure_link_card(
        message.chat.id, message.message_id, link, title, youtube_channel_id=channel_id,
        duration_sec=duration_sec,
    )
    row = [InlineKeyboardButton(text="Сделать /ai", callback_data=f"ai:link:{card_id}")]
    text = f"Ссылка: {linked_title(title, link, duration_sec)}"
    markup = choice_keyboard(card_id, [row] + _subscription_rows(card_id))
    preview = video_preview_options(link)
    try:
        for attempt in range(3):
            try:
                sent = await message.answer(text, reply_markup=markup, link_preview_options=preview)
                break
            except TelegramRetryAfter as exc:
                if attempt == 2:
                    raise
                # Telegram may rate-limit webpage preview generation itself.
                # Retrying the same forced preview can repeat that error forever.
                if preview is not None and not preview.is_disabled:
                    preview = preview.model_copy(update={"is_disabled": True, "url": None, "prefer_large_media": None})
                    logging.warning(
                        "Retrying link card without preview for chat_id=%s after Telegram rate limit",
                        message.chat.id,
                    )
                logging.info(
                    "Telegram delayed link card for chat_id=%s; retrying in %s seconds",
                    message.chat.id, exc.retry_after,
                )
                await asyncio.sleep(exc.retry_after)
    except Exception as exc:
        logging.warning("Could not create link card for chat_id=%s: %s", message.chat.id, exc)
        return
    register_card_message(card_id, message.chat.id, getattr(sent, "message_id", None))
    try:
        await message.delete()
    except Exception as exc:
        logging.debug("Could not delete original link message for chat_id=%s: %s", message.chat.id, exc)
