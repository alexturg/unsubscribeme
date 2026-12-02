import asyncio
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from rssbot import bot as bot_module
from rssbot.config import Settings
from rssbot.db import CardEntry, Feed, User, init_engine, session_scope
from rssbot.myshows import (
    Episode,
    MyShowsAuthError,
    MyShowsClient,
    MyShowsError,
    RPC_URL,
    SESSION_URL,
)
from rssbot.scheduler import BotScheduler


def test_session_login_refresh_and_watch_request(monkeypatch):
    client = MyShowsClient(Settings(
        MYSHOWS_CHAT_ID=123, MYSHOWS_LOGIN="test", MYSHOWS_PASSWORD="test-only",
    ))
    post = AsyncMock(side_effect=[
        {"token": "expired"},
        MyShowsAuthError("expired"),
        {"token": "fresh"},
        {"result": [{
            "show": {"id": 5, "title": "Тест"},
            "episode": {"id": 8, "seasonNumber": 2, "episodeNumber": 1, "airDate": "02.12.2026"},
        }]},
        {"result": True},
    ])
    monkeypatch.setattr(client, "_post", post)

    async def run():
        assert client.allows(123)
        assert not client.allows(456)
        assert await client.unwatched() == [Episode(8, 5, "Тест", 2, 1, date(2026, 12, 2))]
        await client.check_episode(8)

    asyncio.run(run())
    assert post.await_args_list[0].args == (SESSION_URL, {"login": "test", "password": "test-only"})
    assert post.await_args_list[2].args[0] == SESSION_URL
    assert post.await_args_list[-1].args == (
        RPC_URL, {"jsonrpc": "2.0", "id": 1, "method": "manage.CheckEpisode", "params": {"id": 8}},
        "fresh",
    )


def test_one_notification_per_show_and_retryable_watch(tmp_path, monkeypatch):
    init_engine(tmp_path / "bot.sqlite")
    settings = Settings(MYSHOWS_CHAT_ID=123, MYSHOWS_TOKEN="test-only")
    telegram = SimpleNamespace(send_message=AsyncMock(
        side_effect=[SimpleNamespace(message_id=message_id) for message_id in (875, 876, 877)]
    ))
    scheduler = BotScheduler(telegram, settings)
    enqueue = AsyncMock()
    monkeypatch.setattr(scheduler, "_enqueue_feed_poll", enqueue)
    monkeypatch.setattr(bot_module, "DEPS", bot_module.BotDeps(settings, scheduler))
    with session_scope() as session:
        user = User(chat_id=123, tz="UTC")
        session.add(user)
        session.flush()
        feed = Feed(user_id=user.id, url="https://myshows.me/", type="myshows")
        session.add(feed)
        session.flush()
        feed_id = feed.id

    aired = date.today() - timedelta(days=1)
    first = Episode(10, 1, "Первый", 2, 1, aired)
    second = Episode(11, 1, "Первый", 2, 2, aired)
    other_show = Episode(20, 2, "Второй", 1, 1, aired)
    future = Episode(30, 3, "Будущий", 1, 1, aired + timedelta(days=5))
    unwatched = AsyncMock(side_effect=[
        [second, first, other_show, future],
        [other_show, second, first, future],
        [other_show, second, future],
    ])
    check = AsyncMock(side_effect=[MyShowsError("сбой"), None])
    monkeypatch.setattr(scheduler.myshows, "unwatched", unwatched)
    monkeypatch.setattr(scheduler.myshows, "check_episode", check)

    async def run():
        await scheduler._poll_feed_job(feed_id)
        await scheduler._poll_feed_job(feed_id)
        sent = telegram.send_message.await_args_list
        assert len(sent) == 2
        first_message = next(call.kwargs for call in sent if first.link in call.kwargs["text"])
        assert first_message["text"] == f'<a href="{first.link}">{first.title}</a>'
        button = first_message["reply_markup"].inline_keyboard[0][0]
        message = SimpleNamespace(chat=SimpleNamespace(id=123), message_id=875, delete=AsyncMock())
        callback = SimpleNamespace(message=message, data=button.callback_data, answer=AsyncMock())

        await bot_module.cb_myshows_watched(callback)
        message.delete.assert_not_awaited()
        enqueue.assert_not_awaited()

        await bot_module.cb_myshows_watched(callback)
        check.assert_awaited_with(first.id)
        message.delete.assert_awaited_once()
        enqueue.assert_awaited_once_with(feed_id)
        with session_scope() as session:
            assert session.get(CardEntry, int(button.callback_data.split(":")[-1])).status == "done"

        await scheduler._poll_feed_job(feed_id)
        assert len(telegram.send_message.await_args_list) == 3
        assert second.link in telegram.send_message.await_args.kwargs["text"]

    asyncio.run(run())
