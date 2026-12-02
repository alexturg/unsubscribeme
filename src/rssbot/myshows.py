from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

import aiohttp

from .config import Settings
from .db import CardEntry, Feed, Item, User, session_scope

FEED_TYPE = "myshows"
SOURCE_URL = "https://myshows.me/"
SESSION_URL = "https://myshows.me/api/session"
RPC_URL = "https://myshows.me/v3/rpc/"


class MyShowsError(Exception):
    pass


class MyShowsAuthError(MyShowsError):
    pass


@dataclass(frozen=True)
class Episode:
    id: int
    show_id: int
    show_title: str
    season: int
    number: int
    air_date: date | None

    @property
    def title(self) -> str:
        return f"{self.show_title} – s{self.season:02d}e{self.number:02d}"

    @property
    def link(self) -> str:
        return f"https://myshows.me/view/episode/{self.id}/"


def first_aired_by_show(episodes: list[Episode], today: date) -> list[Episode]:
    first = {}
    for episode in sorted(episodes, key=lambda ep: (ep.season, ep.number, ep.id)):
        if episode.air_date is not None and episode.air_date <= today:
            first.setdefault(episode.show_id, episode)
    return list(first.values())


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    if len(value) >= 10 and value[4] == "-":
        return date.fromisoformat(value[:10])
    return datetime.strptime(value, "%d.%m.%Y").date()


class MyShowsClient:
    def __init__(self, settings: Settings) -> None:
        self.chat_id = settings.MYSHOWS_CHAT_ID
        self._login = settings.MYSHOWS_LOGIN
        self._password = settings.MYSHOWS_PASSWORD
        self._configured_token = settings.MYSHOWS_TOKEN
        self._token = self._configured_token.get_secret_value() if self._configured_token else ""
        self._auth_lock: asyncio.Lock | None = None

    def allows(self, chat_id: int) -> bool:
        return self.chat_id == chat_id and bool(
            self._configured_token or (self._login and self._password)
        )

    async def _post(self, url: str, body: dict, token: str = "") -> dict:
        headers = {"Accept": "application/json", "Accept-Language": "ru"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
            headers["authorization2"] = f"Bearer {token}"
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=8), cookie_jar=aiohttp.DummyCookieJar()
            ) as session:
                async with session.post(url, json=body, headers=headers, allow_redirects=False) as response:
                    if response.status in {401, 403}:
                        raise MyShowsAuthError("MyShows отклонил авторизацию.")
                    if not 200 <= response.status < 300:
                        raise MyShowsError(f"MyShows вернул HTTP {response.status}.")
                    payload = await response.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, UnicodeError):
            raise MyShowsError("MyShows недоступен или вернул некорректный ответ.") from None
        if not isinstance(payload, dict):
            raise MyShowsError("MyShows вернул некорректный ответ.")
        return payload

    async def _ensure_token(self, rejected: str = "") -> str:
        if self._auth_lock is None:
            self._auth_lock = asyncio.Lock()
        async with self._auth_lock:
            if self._token and self._token != rejected:
                return self._token
            if self._configured_token or not (self._login and self._password):
                raise MyShowsAuthError("Требуется действующая авторизация MyShows.")
            payload = await self._post(
                SESSION_URL, {"login": self._login, "password": self._password.get_secret_value()}
            )
            token = payload.get("token")
            if not isinstance(token, str) or not token:
                raise MyShowsAuthError("MyShows не выдал токен сессии.")
            self._token = token
            return token

    async def _rpc(self, method: str, params: dict):
        token = await self._ensure_token()
        request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        try:
            return await self._call_rpc(request, token)
        except MyShowsAuthError:
            return await self._call_rpc(request, await self._ensure_token(rejected=token))

    async def _call_rpc(self, request: dict, token: str):
        response = await self._post(RPC_URL, request, token)
        error = response.get("error")
        if isinstance(error, dict) and error.get("code") in {401, 403, -32001}:
            raise MyShowsAuthError("MyShows отклонил авторизацию.")
        if error is not None or "result" not in response:
            raise MyShowsError("MyShows отклонил запрос.")
        return response["result"]

    async def unwatched(self) -> list[Episode]:
        result = await self._rpc("lists.Episodes", {"list": "unwatched"})
        if not isinstance(result, list):
            raise MyShowsError("MyShows вернул список серий в неизвестном формате.")
        try:
            return [
                Episode(
                    id=int(row["episode"]["id"]),
                    show_id=int(row["show"]["id"]),
                    show_title=row["show"]["title"],
                    season=int(row["episode"]["seasonNumber"]),
                    number=int(row["episode"]["episodeNumber"]),
                    air_date=_parse_date(row["episode"].get("airDate")),
                )
                for row in result
            ]
        except (KeyError, ValueError, TypeError, AttributeError):
            raise MyShowsError("MyShows вернул серию в неизвестном формате.") from None

    async def check_episode(self, episode_id: int) -> None:
        result = await self._rpc("manage.CheckEpisode", {"id": episode_id})
        if result is False:
            raise MyShowsError("MyShows не подтвердил отметку просмотра.")


def card_episode(chat_id: int, card_id: int) -> tuple[int, int] | None:
    with session_scope() as session:
        card = session.get(CardEntry, card_id)
        if card is None or card.kind != FEED_TYPE or not card.source_key.startswith("item:"):
            return None
        item = session.get(Item, int(card.source_key.removeprefix("item:")))
        user = session.get(User, card.user_id)
        if item is None or user is None or user.chat_id != chat_id:
            return None
        feed = session.get(Feed, item.feed_id)
        if feed is None or feed.type != FEED_TYPE or feed.user_id != user.id:
            return None
        return feed.id, int(item.external_id)


def delivery_candidates(feed_id: int, episodes: list[Episode]) -> list[tuple[int, Episode]]:
    with session_scope() as session:
        feed = session.get(Feed, feed_id)
        if feed is None or not feed.enabled or feed.mode != "immediate":
            return []
        today = datetime.now(ZoneInfo(feed.user.tz)).date()
        first = first_aired_by_show(episodes, today)
        if not first:
            return []
        existing = {
            item.external_id: item
            for item in session.query(Item).filter(
                Item.feed_id == feed_id, Item.external_id.in_([str(episode.id) for episode in first])
            )
        }
        candidates = []
        for episode in first:
            key = str(episode.id)
            item = existing.get(key)
            if item is None:
                item = Item(feed_id=feed_id, external_id=key, title=episode.title, link=episode.link)
                session.add(item)
                session.flush()
            candidates.append((item.id, episode))
        return candidates
