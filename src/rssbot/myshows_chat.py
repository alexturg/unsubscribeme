from __future__ import annotations

import asyncio
import logging
import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from html import escape
from tempfile import NamedTemporaryFile
from weakref import WeakValueDictionary

import aiohttp
from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message,
)
from cryptography.fernet import Fernet, InvalidToken

from .config import Settings
from .cards import MYSHOWS_CHAT_CARD_KIND, set_card_status
from .db import CardEntry, Feed, MyShowsConnection, MyShowsProgress, Session, User, session_scope
from .myshows import FEED_TYPE

logger = logging.getLogger(__name__)
BASE = "https://myshows.me"
LOGIN = re.compile(r"[a-zA-Z0-9_.-]{1,64}")
POSITION = re.compile(r"s(\d{1,3})e(\d{1,4})", re.IGNORECASE)


class MyShowsError(Exception):
    pass


class RejectedToken(MyShowsError):
    pass


class TokenStorageError(MyShowsError):
    pass


@dataclass(frozen=True)
class Episode:
    id: int
    season: int
    number: int
    title: str
    aired_at: datetime | None

    @property
    def position(self) -> str:
        return f"S{self.season:02d}E{self.number:02d}"


class MyShowsAPI:
    async def request(self, path: str, *, payload: dict | None = None, token: str | None = None):
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as http:
                async with http.request(
                    "POST" if payload is not None else "GET", BASE + path,
                    headers=headers, json=payload, allow_redirects=False,
                ) as response:
                    if response.status == 401 and token is not None:
                        raise RejectedToken
                    if response.status != 200 and not (
                        path == "/scrobble/stop" and response.status == 201
                    ):
                        raise MyShowsError
                    if path != "/scrobble/check":
                        return await response.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise MyShowsError from exc

    async def rpc(self, method: str, **params):
        result = await self.request(
            "/v3/rpc/", payload={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        )
        if not isinstance(result, dict) or result.get("result") is None:
            raise MyShowsError
        return result["result"]

    async def watching(self, login: str) -> list[dict]:
        # Without pagination parameters the endpoint returns the full public list.
        rows = await self.rpc("profile.Shows", login=login)
        return [row for row in rows if row["watchStatus"] == "watching"]

    async def recent_watches(self, login: str) -> set[int]:
        rows = await self.rpc("profile.Feed", login=login)
        return {
            episode["id"] for row in rows if row.get("type") == "e.check"
            for episode in row.get("episodes") or []
        }

    async def episodes(self, show_id: int) -> list[Episode]:
        show = await self.rpc("shows.GetById", showId=show_id, withEpisodes=True)
        episodes = []
        for row in show["episodes"]:
            if row["isSpecial"] or row["seasonNumber"] <= 0 or row["episodeNumber"] <= 0:
                continue
            air_date = row.get("airDate")
            try:
                # Python 3.10 expects a colon in offsets. The catalog uses +0300.
                if air_date and len(air_date) >= 5 and air_date[-5] in "+-" and air_date[-4:].isdigit():
                    air_date = f"{air_date[:-2]}:{air_date[-2:]}"
                if air_date and air_date.endswith("Z"):
                    air_date = f"{air_date[:-1]}+00:00"
                aired_at = datetime.fromisoformat(air_date) if air_date else None
                if aired_at is not None and aired_at.tzinfo is None:
                    aired_at = aired_at.replace(tzinfo=timezone.utc)
            except ValueError:
                aired_at = None
            episodes.append(Episode(
                row["id"], row["seasonNumber"], row["episodeNumber"], row["title"], aired_at,
            ))
        return sorted(episodes, key=lambda episode: (episode.season, episode.number))

    async def check(self, token: str) -> None:
        await self.request("/scrobble/check", token=token)

    async def mark(self, token: str, show_id: int, episode: Episode) -> None:
        result = await self.request("/scrobble/stop", token=token, payload={
            "progress": 100,
            "source_app": "unsubscribeme",
            "show": {"ids": {"myshowsId": str(show_id)}},
            "episode": {
                "season": episode.season, "number": episode.number,
                "ids": {"myshowsId": str(episode.id)},
            },
        })
        if not isinstance(result, dict) or (
            result.get("action"), result.get("match"), result.get("objectType"), result.get("objectId")
        ) != ("scrobble", "exact", "episode", episode.id):
            raise MyShowsError


def keyboard(*buttons: tuple[str, str]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=text, callback_data=f"myshows-chat:{data}")]
        for text, data in buttons
    ])


def episode_keyboard(show_id: int, episode_id: int) -> InlineKeyboardMarkup:
    return keyboard(
        ("✓ Просмотрено", f"watched:{show_id}:{episode_id}"),
        ("Someday", f"later_card:{show_id}:{episode_id}"),
    )


def next_episode(
    episodes: list[Episode], after: tuple[int, int], now: datetime,
) -> Episode | None:
    return next((
        episode for episode in episodes
        if (episode.season, episode.number) > after
        and episode.aired_at is not None and episode.aired_at <= now
    ), None)


class MyShows:
    def __init__(self, bot: Bot, settings: Settings) -> None:
        self.bot = bot
        self.allowed = settings.allowed_chat_ids()
        self.api = MyShowsAPI()
        self.configured_key = settings.MYSHOWS_TOKEN_KEY
        self.key_path = settings.DB_PATH.with_name(f".{settings.DB_PATH.name}.myshows-key")
        self.locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
        self.prompts: dict[int, tuple[int, str, int, datetime]] = {}
        self.router = Router()
        self.router.message.register(self.menu, Command("myshows"))
        self.router.message.register(self.reply, self.is_reply)
        self.router.callback_query.register(self.button, F.data.startswith("myshows-chat:"))

    def token_cipher(self, *, create: bool = False) -> Fernet:
        key = self.configured_key.get_secret_value() if self.configured_key is not None else ""
        try:
            if key:
                return Fernet(key.encode("ascii"))
            try:
                return self.read_token_key()
            except FileNotFoundError:
                if not create:
                    raise
            with session_scope() as session:
                existing = session.query(MyShowsConnection.chat_id).filter(
                    MyShowsConnection.token.is_not(None)
                ).first()
            if existing is not None:
                # A replacement key would leave existing tokens unreadable.
                return self.read_token_key()
            # Publish a complete, mode-0600 key without overwriting a concurrent writer.
            with NamedTemporaryFile(dir=self.key_path.parent, prefix=".myshows-key-") as temp:
                temp.write(Fernet.generate_key() + b"\n")
                temp.flush()
                os.fsync(temp.fileno())
                try:
                    os.link(temp.name, self.key_path)
                except FileExistsError:
                    pass
            return self.read_token_key()
        except (OSError, ValueError) as exc:
            logger.warning("MyShows key unavailable (%s)", type(exc).__name__)
            raise TokenStorageError from exc

    def read_token_key(self) -> Fernet:
        with os.fdopen(os.open(self.key_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                raise PermissionError("MyShows key requires an owner-only regular file")
            return Fernet(file.read(128).strip())

    def owns(self, message: Message, user_id: int) -> bool:
        return message.chat.type == "private" and user_id == message.chat.id and (
            not self.allowed or user_id in self.allowed
        )

    def lock(self, chat_id: int) -> asyncio.Lock:
        return self.locks.setdefault(chat_id, asyncio.Lock())

    async def menu(self, message: Message) -> None:
        if message.from_user is None or not self.owns(message, message.from_user.id):
            return
        with session_scope() as session:
            connection = session.get(MyShowsConnection, message.chat.id)
        if connection is None:
            await message.answer("Укажи логин из публичного профиля MyShows.", reply_markup=keyboard(
                ("Подключить MyShows", "login"),
            ))
            return
        await message.answer(
            f"MyShows · <b>{escape(connection.login)}</b>\n"
            + ("Токен сохранён." if connection.token else "Включены уведомления. Можно добавить токен для галочек в MyShows."),
            reply_markup=keyboard(
                ("Заменить токен" if connection.token else "Добавить токен", "token"),
                ("Отложенные", "later"),
                ("Отложить все сериалы", "defer_all"),
                ("Обновить очередь", "sync"),
                ("Отключить MyShows", "disconnect"),
            ),
        )

    async def prompt(self, message: Message, kind: str, text: str, show_id: int = 0) -> None:
        sent = await message.answer(text, reply_markup=ForceReply())
        self.prompts[message.chat.id] = (sent.message_id, kind, show_id, datetime.now(timezone.utc))

    async def is_reply(self, message: Message) -> bool:
        prompt = self.prompts.get(message.chat.id)
        return bool(
            message.text and message.from_user and self.owns(message, message.from_user.id)
            and prompt and message.reply_to_message and message.reply_to_message.message_id == prompt[0]
        )

    async def reply(self, message: Message) -> None:
        chat_id = message.chat.id
        async with self.lock(chat_id):
            if not await self.is_reply(message):
                return
            _, kind, show_id, created = self.prompts.pop(chat_id)
            value = (message.text or "").strip()
            if kind == "token":
                try:
                    await message.delete()
                except TelegramAPIError:
                    await message.answer("Telegram не удалил сообщение с токеном. Удали его вручную.")
            if (datetime.now(timezone.utc) - created).total_seconds() > 600:
                await message.answer("Запрос устарел. Открой /myshows и попробуй ещё раз.")
                return
            try:
                if kind == "login":
                    await self.connect(message, value)
                elif kind == "token":
                    await self.save_token(message, value)
                else:
                    await self.set_start(message, show_id, value)
            except RejectedToken:
                await message.answer("MyShows отклонил токен. Проверь его и попробуй снова через /myshows.")
            except (TokenStorageError, InvalidToken):
                await message.answer("Ключ хранения токенов недоступен. Проверь конфигурацию сервера.")
            except MyShowsError:
                await message.answer("Не удалось завершить запрос MyShows. Попробуй снова через /myshows.")

    async def connect(self, message: Message, login: str) -> None:
        if not LOGIN.fullmatch(login):
            await self.prompt(message, "login", "Введи имя профиля MyShows как в адресе страницы.")
            return
        shows = await self.api.watching(login)
        with session_scope() as session:
            if session.get(MyShowsConnection, message.chat.id) is not None:
                return
            session.add(MyShowsConnection(chat_id=message.chat.id, login=login))
            # The experimental connector uses separate credentials and creates ordinary feeds.
            user = session.query(User).filter_by(chat_id=message.chat.id).first()
            if user is not None:
                session.query(Feed).filter_by(user_id=user.id, type=FEED_TYPE).update(
                    {Feed.enabled: False}
                )
        await message.answer(
            f"Подключён MyShows · <b>{escape(login)}</b>.",
            reply_markup=keyboard(("Добавить токен", "token")),
        )
        await self.sync(message.chat.id, shows=shows)

    async def save_token(self, message: Message, token: str) -> None:
        if not re.fullmatch(r"[!-~]{1,512}", token):
            await self.prompt(message, "token", "Отправь только Scrobble-токен из MyShows.")
            return
        await self.api.check(token)
        cipher = self.token_cipher(create=True)
        with session_scope() as session:
            connection = session.get(MyShowsConnection, message.chat.id)
            if connection is None:
                return
            connection.token = cipher.encrypt(token.encode("ascii")).decode("ascii")
        await message.answer("MyShows принял токен. Проверь, что он от аккаунта с указанным логином.")

    async def button(self, callback: CallbackQuery) -> None:
        message = callback.message
        if not isinstance(message, Message) or not self.owns(message, callback.from_user.id):
            await callback.answer()
            return
        await callback.answer()
        _, action, *args = (callback.data or "").split(":")
        chat_id = message.chat.id
        try:
            async with self.lock(chat_id):
                await self.apply_button(message, action, args)
        except RejectedToken:
            await message.answer("MyShows отклонил токен. Замени его через /myshows и повтори отметку.")
        except (TokenStorageError, InvalidToken):
            await message.answer("Ключ хранения токенов недоступен. Проверь конфигурацию сервера.")
        except MyShowsError:
            await message.answer("Запрос MyShows не завершился. Попробуй снова через /myshows.")

    async def apply_button(self, message: Message, action: str, args: list[str]) -> None:
        chat_id = message.chat.id
        with session_scope() as session:
            connection = session.get(MyShowsConnection, chat_id)
        if connection is None:
            if action == "login":
                await self.prompt(message, "login", "Ответь на это сообщение логином MyShows.")
            return
        if action == "token":
            await self.prompt(message, "token", "Ответь на это сообщение Scrobble-токеном профиля MyShows.")
        elif action == "disconnect":
            with session_scope() as session:
                rows = session.query(MyShowsProgress).filter_by(chat_id=chat_id)
                message_ids = [
                    mid for row in rows for mid in (row.message_id, row.setup_message_id)
                    if mid is not None
                ]
                rows.delete()
                session.delete(session.get(MyShowsConnection, chat_id))
            self.prompts.pop(chat_id, None)
            for message_id in message_ids:
                await self.clear_card(chat_id, message_id)
            await message.answer("MyShows отключён.")
        elif action == "later":
            from .bot import open_someday

            await open_someday(message)
        elif action == "defer_all":
            count = await self.sync(chat_id, defer_all=True)
            await message.answer(
                f"Добавлено в Someday: {count}. Открой /someday."
                if count else "Сейчас нет новых серий, которые можно отложить."
            )
        elif action == "sync":
            await self.sync(chat_id, repeat_setup=True)
            await message.answer("Очередь MyShows обновлена.")
        elif (
            action in {"start", "choose", "watched", "later_card"}
            and args and all(arg.isdecimal() for arg in args)
        ):
            show_id = int(args[0])
            if action in {"choose", "start"}:
                with session_scope() as session:
                    row = session.get(MyShowsProgress, (chat_id, show_id))
                    if row is None or row.setup_message_id != message.message_id or row.season is not None:
                        return
            if action == "choose" and len(args) == 1:
                await self.prompt(message, "position", "Укажи следующую серию в формате S17E07.", show_id)
            elif action == "start" and len(args) == 3:
                await self.set_start(message, show_id, f"S{args[1]}E{args[2]}")
            elif action == "watched" and len(args) == 2:
                await self.mark_watched(message, connection, show_id, int(args[1]))
            elif action == "later_card" and len(args) == 2:
                await self.defer_card(message, show_id, int(args[1]))

    async def defer_card(self, message: Message, show_id: int, episode_id: int) -> None:
        chat_id = message.chat.id
        with session_scope() as session:
            progress = session.get(MyShowsProgress, (chat_id, show_id))
            if progress is None or progress.notified_id != episode_id or progress.message_id != message.message_id:
                return
            self.save_for_someday(session, progress, episode_id, message.text or "Серия MyShows")
        await self.remove_episode_card(chat_id, message.message_id)

    @staticmethod
    def save_for_someday(session: Session, progress: MyShowsProgress, episode_id: int, title: str) -> None:
        user = session.query(User).filter_by(chat_id=progress.chat_id).first()
        if user is None:
            user = User(chat_id=progress.chat_id)
            session.add(user)
            session.flush()
        source_key = f"myshows-chat:{progress.show_id}:{episode_id}"
        card = session.query(CardEntry).filter_by(user_id=user.id, source_key=source_key).first()
        if card is None:
            card = CardEntry(
                user_id=user.id, source_key=source_key, kind=MYSHOWS_CHAT_CARD_KIND,
                title=title[:500],
                link=f"{BASE}/view/episode/{episode_id}/",
            )
            session.add(card)
        set_card_status(card, "someday")
        progress.message_id = progress.notified_id = None

    async def choose_saved(self, message: Message, actor_id: int, card_id: int, action: str) -> bool:
        if not self.owns(message, actor_id):
            return False
        chat_id = message.chat.id
        async with self.lock(chat_id):
            with session_scope() as session:
                card = session.query(CardEntry).join(User, User.id == CardEntry.user_id).filter(
                    User.chat_id == chat_id, CardEntry.id == card_id,
                    CardEntry.kind == MYSHOWS_CHAT_CARD_KIND, CardEntry.status == "someday",
                ).first()
                connection = session.get(MyShowsConnection, chat_id)
            if card is None:
                return False
            _, show_id, episode_id = card.source_key.split(":")
            show_id, episode_id = int(show_id), int(episode_id)
            if action == "resume":
                if connection is None:
                    return False
                await self.sync(chat_id, resume=(show_id, card.id))
                with session_scope() as session:
                    return session.get(CardEntry, card.id).status != "someday"
            if connection is None and action == "done":
                return False
            episode = None
            if connection is not None:
                episodes = await self.api.episodes(show_id)
                episode = next((entry for entry in episodes if entry.id == episode_id), None)
            if action == "done":
                if episode is None:
                    return False
                await self.send_watch(connection, show_id, episode)
            with session_scope() as session:
                set_card_status(session.get(CardEntry, card.id), action)
                progress = session.get(MyShowsProgress, (chat_id, show_id))
                if episode is not None and progress is not None and progress.season is not None:
                    position = (episode.season, episode.number)
                    if position > (progress.season, progress.number):
                        progress.season, progress.number = position
            if connection is not None:
                try:
                    await self.sync(chat_id)
                except (MyShowsError, TelegramAPIError):
                    logger.warning("MyShows queue refresh failed after Someday action for chat %s", chat_id)
            return True

    async def set_start(self, message: Message, show_id: int, value: str) -> None:
        match = POSITION.fullmatch(value)
        if match is None:
            await self.prompt(message, "position", "Укажи следующую обычную серию в формате S17E07.", show_id)
            return
        selected = tuple(map(int, match.groups()))
        chat_id = message.chat.id
        with session_scope() as session:
            row = session.get(MyShowsProgress, (chat_id, show_id))
            if row is None or row.season is not None:
                return
        episodes = await self.api.episodes(show_id)
        for index, episode in enumerate(episodes):
            if (episode.season, episode.number) == selected:
                previous = episodes[index - 1] if index else None
                with session_scope() as session:
                    row = session.get(MyShowsProgress, (chat_id, show_id))
                    row.season, row.number = (previous.season, previous.number) if previous else (0, 0)
                    setup_message_id, row.setup_message_id = row.setup_message_id, None
                if setup_message_id is not None:
                    await self.clear_card(chat_id, setup_message_id)
                await self.sync(chat_id)
                return
        await self.prompt(message, "position", "Такой обычной серии нет. Укажи другую серию.", show_id)

    async def poll(self) -> None:
        with session_scope() as session:
            chat_ids = session.query(MyShowsConnection.chat_id).all()
        for (chat_id,) in chat_ids:
            if self.allowed and chat_id not in self.allowed:
                continue
            try:
                async with self.lock(chat_id):
                    await self.sync(chat_id)
            except Exception as exc:
                logger.warning("MyShows poll failed for chat %s (%s)", chat_id, type(exc).__name__)

    async def sync(
        self, chat_id: int, *, shows: list[dict] | None = None, repeat_setup: bool = False,
        resume: tuple[int, int] | None = None, defer_all: bool = False,
    ) -> int:
        with session_scope() as session:
            connection = session.get(MyShowsConnection, chat_id)
        if connection is None:
            return 0
        if shows is None:
            shows = await self.api.watching(connection.login)
        active_ids = {show["show"]["id"] for show in shows}
        with session_scope() as session:
            inactive = [
                row for row in session.query(MyShowsProgress).filter_by(chat_id=chat_id)
                if row.show_id not in active_ids and (row.message_id or row.setup_message_id)
            ]
        for row in inactive:
            for message_id in (row.message_id, row.setup_message_id):
                if message_id is not None:
                    await self.clear_card(chat_id, message_id)
            with session_scope() as session:
                current = session.get(MyShowsProgress, (chat_id, row.show_id))
                current.message_id = current.notified_id = current.setup_message_id = None
        if not shows:
            return 0
        # Catalog notifications can continue if the recent activity endpoint is unavailable.
        try:
            recent = await self.api.recent_watches(connection.login)
        except MyShowsError:
            recent = set()
        failed = False
        deferred_count = 0
        for row in shows:
            try:
                if resume is not None and row["show"]["id"] != resume[0]:
                    continue
                deferred = await self.sync_show(
                    chat_id, row, recent, repeat_setup,
                    resume_card_id=resume[1] if resume else None, defer=defer_all,
                )
                deferred_count += bool(deferred)
            except MyShowsError:
                failed = True
        if failed:
            raise MyShowsError
        return deferred_count

    async def sync_show(
        self, chat_id: int, show: dict, recent: set[int], repeat_setup: bool,
        *, resume_card_id: int | None = None, defer: bool = False,
    ) -> bool | None:
        show_id = show["show"]["id"]
        title = show["show"]["title"]
        with session_scope() as session:
            progress = session.get(MyShowsProgress, (chat_id, show_id))
            if progress is None:
                progress = MyShowsProgress(chat_id=chat_id, show_id=show_id)
                if show["watchedEpisodes"] == 0:
                    progress.season, progress.number = 0, 0
                session.add(progress)
        if progress.season is None and progress.setup_message_id and not repeat_setup:
            return
        episodes = await self.api.episodes(show_id)
        latest = next((episode for episode in reversed(episodes) if episode.id in recent), None)
        if progress.season is None:
            buttons = []
            if latest is not None:
                following = next(
                    (episode for episode in episodes if (episode.season, episode.number) > (latest.season, latest.number)),
                    None,
                )
                if following is not None:
                    buttons.append((
                        f"Продолжить с {following.position}",
                        f"start:{show_id}:{following.season}:{following.number}",
                    ))
            buttons.append(("Указать серию", f"choose:{show_id}"))
            if progress.setup_message_id is not None:
                await self.clear_card(chat_id, progress.setup_message_id)
            sent = await self.bot.send_message(
                chat_id, f"<b>{escape(title)}</b> · С какой серии продолжить?",
                reply_markup=keyboard(*buttons),
            )
            with session_scope() as session:
                session.get(MyShowsProgress, (chat_id, show_id)).setup_message_id = sent.message_id
            return
        after = (progress.season, progress.number)
        if latest is not None and (latest.season, latest.number) > after:
            after = (latest.season, latest.number)
            with session_scope() as session:
                row = session.get(MyShowsProgress, (chat_id, show_id))
                row.season, row.number = after
        episode = next_episode(episodes, after, datetime.now(timezone.utc))
        with session_scope() as session:
            saved = session.query(CardEntry).join(User, User.id == CardEntry.user_id).filter(
                User.chat_id == chat_id, CardEntry.kind == MYSHOWS_CHAT_CARD_KIND,
                CardEntry.status == "someday", CardEntry.source_key.startswith(f"myshows-chat:{show_id}:"),
            ).all()
            positions = {entry.id: (entry.season, entry.number) for entry in episodes}
            pending = []
            for card in saved:
                episode_id = int(card.source_key.rsplit(":", 1)[1])
                if episode_id in positions and positions[episode_id] <= after:
                    set_card_status(card, "done")
                else:
                    pending.append(card.id)
        if pending and resume_card_id not in pending:
            return
        if progress.message_id is not None and (episode is None or episode.id != progress.notified_id):
            if any(
                entry.id == progress.notified_id and (entry.season, entry.number) <= after
                for entry in episodes
            ):
                await self.remove_episode_card(chat_id, progress.message_id)
            else:
                await self.clear_card(chat_id, progress.message_id)
            with session_scope() as session:
                row = session.get(MyShowsProgress, (chat_id, show_id))
                row.message_id = row.notified_id = None
        if episode is None:
            return
        card_title = f"{title} · {episode.position} · {episode.title}"
        if defer:
            with session_scope() as session:
                row = session.get(MyShowsProgress, (chat_id, show_id))
                old_message_id = row.message_id
                self.save_for_someday(session, row, episode.id, card_title)
            if old_message_id is not None:
                await self.remove_episode_card(chat_id, old_message_id)
            return True
        if episode.id == progress.notified_id:
            if not repeat_setup or progress.message_id is None:
                return
            try:
                await self.bot.edit_message_reply_markup(
                    chat_id=chat_id, message_id=progress.message_id,
                    reply_markup=episode_keyboard(show_id, episode.id),
                )
                return
            except TelegramBadRequest as exc:
                description = exc.message.lower()
                if "message is not modified" in description:
                    return
                if "message to edit not found" not in description and "message can't be edited" not in description:
                    raise
                await self.remove_episode_card(chat_id, progress.message_id)
        sent = await self.bot.send_message(
            chat_id, f'<a href="{BASE}/view/episode/{episode.id}/">{escape(card_title)}</a>',
            reply_markup=episode_keyboard(show_id, episode.id),
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        with session_scope() as session:
            row = session.get(MyShowsProgress, (chat_id, show_id))
            row.message_id, row.notified_id = sent.message_id, episode.id
            if resume_card_id in pending:
                session.get(CardEntry, resume_card_id).status = None

    async def clear_card(self, chat_id: int, message_id: int) -> None:
        try:
            await self.bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id)
        except TelegramAPIError:
            pass

    async def remove_episode_card(self, chat_id: int, message_id: int) -> None:
        try:
            await self.bot.delete_message(chat_id=chat_id, message_id=message_id)
        except TelegramAPIError:
            # Telegram may refuse to delete older messages.
            await self.clear_card(chat_id, message_id)

    async def send_watch(self, connection: MyShowsConnection, show_id: int, episode: Episode) -> None:
        if connection.token:
            token = self.token_cipher().decrypt(connection.token.encode("ascii")).decode("ascii")
            await self.api.mark(token, show_id, episode)

    async def mark_watched(
        self, message: Message, connection: MyShowsConnection, show_id: int, episode_id: int,
    ) -> None:
        chat_id = message.chat.id
        with session_scope() as session:
            row = session.get(MyShowsProgress, (chat_id, show_id))
            if row is None or row.notified_id != episode_id or row.message_id != message.message_id:
                return
        shows = await self.api.watching(connection.login)
        if not any(row["show"]["id"] == show_id for row in shows):
            await self.clear_card(chat_id, message.message_id)
            return
        episodes = await self.api.episodes(show_id)
        episode = next((episode for episode in episodes if episode.id == episode_id), None)
        if episode is None or (episode.season, episode.number) <= (row.season, row.number):
            return
        await self.send_watch(connection, show_id, episode)
        with session_scope() as session:
            row = session.get(MyShowsProgress, (chat_id, show_id))
            row.season, row.number = episode.season, episode.number
            row.message_id = row.notified_id = None
        await self.remove_episode_card(chat_id, message.message_id)
        await self.sync(chat_id, shows=shows)
