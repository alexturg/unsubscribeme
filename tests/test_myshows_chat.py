import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import DeleteMessage, EditMessageReplyMarkup
from cryptography.fernet import Fernet

from rssbot.config import Settings
from rssbot import bot as bot_handlers
from rssbot.cards import choose_card, ensure_link_card, get_someday_page, start_someday_view
from rssbot.db import CardEntry, Feed, MyShowsConnection, MyShowsProgress, User, init_engine, session_scope
from rssbot.myshows import FEED_TYPE, SOURCE_URL
from rssbot.myshows_chat import Episode, MyShows, MyShowsAPI, MyShowsError, RejectedToken, TokenStorageError


AIRED = datetime(2000, 1, 1, tzinfo=timezone.utc)
SHOW = {"show": {"id": 50, "title": "A & B"}, "watchStatus": "watching", "watchedEpisodes": 0}
EPISODES = [Episode(i, 1, i, f"Name {i}", AIRED) for i in range(1, 4)]


@pytest.fixture
def integration(tmp_path):
    init_engine(tmp_path / "bot.sqlite")
    send = AsyncMock(side_effect=[Obj(message_id=i) for i in range(10, 50)])
    bot = Obj(send_message=send, edit_message_reply_markup=AsyncMock(), delete_message=AsyncMock())
    settings = Settings(
        TELEGRAM_BOT_TOKEN="123456:TEST_ONLY_NO_NETWORK",
        MYSHOWS_TOKEN_KEY=Fernet.generate_key().decode(),
        ALLOWED_CHAT_IDS="",
        DB_PATH=tmp_path / "bot.sqlite",
    )
    service = MyShows(bot, settings)
    service.api = Obj(
        watching=AsyncMock(return_value=[SHOW]),
        recent_watches=AsyncMock(return_value=set()),
        episodes=AsyncMock(return_value=EPISODES),
        check=AsyncMock(),
        mark=AsyncMock(),
    )
    return service


def message(chat_id=100, message_id=1, **attrs):
    return Obj(chat=Obj(id=chat_id, type="private"), from_user=Obj(id=chat_id),
               answer=AsyncMock(), delete=AsyncMock(), message_id=message_id, **attrs)


def test_one_card_at_a_time_and_remote_failure_is_retryable(integration):
    service = integration
    token = "test-scrobble-token"

    async def scenario():
        await service.connect(message(), "viewer")
        await service.sync(100)
        assert service.bot.send_message.await_count == 1
        assert "A &amp; B · S01E01" in service.bot.send_message.call_args.args[1]

        await service.save_token(message(), token)
        with session_scope() as session:
            connection = session.get(MyShowsConnection, 100)
            assert token not in connection.token
            assert session.get(MyShowsConnection, 101) is None
        service.api.check.assert_awaited_once_with(token)

        service.api.mark.side_effect = RejectedToken
        with pytest.raises(RejectedToken):
            await service.mark_watched(message(message_id=10), connection, 50, 1)
        with session_scope() as session:
            assert session.get(MyShowsProgress, (100, 50)).notified_id == 1

        service.bot.delete_message.assert_not_awaited()

        service.api.mark.side_effect = None
        card = message(message_id=10)
        await service.mark_watched(card, connection, 50, 1)
        service.bot.delete_message.assert_awaited_once_with(chat_id=100, message_id=10)
        card.answer.assert_not_awaited()
        assert service.api.mark.call_args.args == (token, 50, EPISODES[0])
        assert "S01E02" in service.bot.send_message.call_args.args[1]
        await service.mark_watched(message(message_id=10), connection, 50, 1)
        assert service.api.mark.await_count == 2
        assert service.bot.send_message.await_count == 2

        await service.apply_button(message(), "disconnect", [])
        with session_scope() as session:
            assert session.get(MyShowsConnection, 100) is None
            assert session.get(MyShowsProgress, (100, 50)) is None

    asyncio.run(scenario())


def test_suggests_next_but_waits_for_initial_confirmation(integration):
    service = integration
    service.api.watching.return_value = [{**SHOW, "watchedEpisodes": 2}]
    service.api.recent_watches.return_value = {2}

    async def scenario():
        await service.connect(message(), "viewer")
        await service.poll()
        assert service.bot.send_message.await_count == 1
        buttons = service.bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard
        assert buttons[0][0].text == "Продолжить с S01E03"
        await service.apply_button(message(message_id=9), "start", ["50", "1", "3"])
        assert service.bot.send_message.await_count == 1
        await service.apply_button(message(message_id=10), "start", ["50", "1", "3"])
        assert service.bot.send_message.await_count == 2
        assert "S01E03" in service.bot.send_message.call_args.args[1]

    asyncio.run(scenario())


def test_only_reply_from_the_owner_consumes_token_prompt(integration):
    service = integration

    async def scenario():
        await service.connect(message(), "viewer")
        origin = message()
        origin.answer.return_value = Obj(message_id=99)
        await service.apply_button(origin, "token", [])
        reply = Obj(message_id=99)
        wrong_chat = message(chat_id=101, text="token", reply_to_message=reply)
        assert not await service.is_reply(wrong_chat)
        supplied = message(text="my-test-token", reply_to_message=reply)
        await service.reply(supplied)
        supplied.delete.assert_awaited_once()
        service.api.check.assert_awaited_once_with("my-test-token")
        assert not await service.is_reply(supplied)

    asyncio.run(scenario())


def test_scrobble_payload_and_catalog_filters():
    api = MyShowsAPI()
    api.request = AsyncMock(return_value={
        "action": "scrobble", "match": "exact", "objectType": "episode", "objectId": 2,
    })
    asyncio.run(api.mark("token", 50, EPISODES[1]))
    _, call = api.request.call_args
    assert call["token"] == "token"
    assert call["payload"]["show"]["ids"]["myshowsId"] == "50"
    assert call["payload"]["episode"]["ids"]["myshowsId"] == "2"

    api.rpc = AsyncMock(return_value={"episodes": [
        {"id": 100, "title": "Special", "seasonNumber": 1, "episodeNumber": 0, "isSpecial": True},
        {"id": 2, "title": "Regular", "seasonNumber": 1, "episodeNumber": 2,
         "isSpecial": False, "airDate": "2000-01-01T00:00:00+0300"},
    ]})
    episodes = asyncio.run(api.episodes(50))
    assert [episode.id for episode in episodes] == [2]
    assert episodes[0].aired_at is not None


def test_automatically_created_key_survives_restart(integration):
    service = integration
    service.configured_key = None
    assert not service.key_path.exists()

    async def save():
        await service.connect(message(), "viewer")
        service.api.check.side_effect = RejectedToken
        with pytest.raises(RejectedToken):
            await service.save_token(message(), "bad-token")
        assert not service.key_path.exists()
        service.api.check.side_effect = None
        await service.save_token(message(), "good-token")

    asyncio.run(save())
    assert service.key_path.stat().st_mode & 0o777 == 0o600
    original = service.key_path.read_bytes()
    restarted = MyShows(service.bot, Settings(
        TELEGRAM_BOT_TOKEN="123456:TEST_ONLY_NO_NETWORK",
        MYSHOWS_TOKEN_KEY=None,
        DB_PATH=service.key_path.parent / "bot.sqlite",
    ))
    with session_scope() as session:
        token = session.get(MyShowsConnection, 100).token
    assert restarted.token_cipher().decrypt(token.encode()) == b"good-token"
    assert service.key_path.read_bytes() == original

    service.key_path.unlink()
    with pytest.raises(TokenStorageError):
        restarted.token_cipher(create=True)
    assert not service.key_path.exists()


def test_chat_setup_disables_only_legacy_myshows_feed(integration):
    with session_scope() as session:
        user = User(chat_id=100)
        session.add(user)
        session.flush()
        session.add_all([
            Feed(user_id=user.id, type=FEED_TYPE, url=SOURCE_URL),
            Feed(user_id=user.id, type="event_ics", url="https://example.org/cal.ics"),
        ])
    asyncio.run(integration.connect(message(), "viewer"))
    with session_scope() as session:
        assert session.query(Feed).filter_by(type=FEED_TYPE).one().enabled is False
        assert session.query(Feed).filter_by(type="event_ics").one().enabled is True


def test_sync_removes_watched_card_or_disables_button_if_deletion_is_refused(integration):
    service = integration
    service.bot.delete_message.side_effect = TelegramBadRequest(
        method=DeleteMessage(chat_id=100, message_id=10), message="message can't be deleted"
    )

    async def scenario():
        await service.connect(message(), "viewer")
        service.api.recent_watches.return_value = {1}
        await service.sync(100)
        service.bot.delete_message.assert_awaited_once_with(chat_id=100, message_id=10)
        service.bot.edit_message_reply_markup.assert_awaited_once_with(chat_id=100, message_id=10)
        assert "S01E02" in service.bot.send_message.call_args.args[1]

    asyncio.run(scenario())


def test_episode_and_video_share_someday_and_episode_can_be_resumed(integration):
    service = integration

    async def scenario():
        await service.connect(message(), "viewer")
        await service.sync(100, repeat_setup=True)
        updated = service.bot.edit_message_reply_markup.call_args.kwargs["reply_markup"]
        assert updated.inline_keyboard[1][0].text == "Someday"

        await service.apply_button(message(message_id=10, text="A & B · S01E01"), "later_card", ["50", "1"])
        service.bot.delete_message.assert_awaited_once_with(chat_id=100, message_id=10)
        await service.poll()
        assert service.bot.send_message.await_count == 1
        service.api.mark.assert_not_awaited()

        video_id = ensure_link_card(100, 99, "https://youtu.be/dQw4w9WgXcQ", "Video")
        assert choose_card(100, video_id, "someday")[0]
        with session_scope() as session:
            user_id = session.query(User).filter_by(chat_id=100).one().id
        view = start_someday_view(user_id)
        cards, has_more = get_someday_page(user_id, view, 1)
        assert [card.title for card in cards] == ["Video", "A & B · S01E01"]
        episode = cards[1]
        markup = bot_handlers._someday_markup(view, 1, cards, has_more)
        resume = f"sm:a:{view}:1:{episode.id}:r"
        assert [button.text for button in markup.inline_keyboard[0]] == ["✓ 1", "Skip 1", "AI 1"]
        assert [button.text for button in markup.inline_keyboard[1]] == ["✓ 2", "Вернуть в очередь 2"]
        assert markup.inline_keyboard[1][1].callback_data == resume
        assert not await service.choose_saved(message(chat_id=101), 101, episode.id, "resume")

        service.api.episodes.side_effect = MyShowsError
        with pytest.raises(MyShowsError):
            await service.choose_saved(message(), 100, episode.id, "resume")
        assert len(get_someday_page(user_id, view, 1)[0]) == 2

        service.api.episodes.side_effect = None
        assert await service.choose_saved(message(), 100, episode.id, "resume")
        await service.poll()
        assert service.bot.send_message.await_count == 2
        assert "S01E01" in service.bot.send_message.call_args.args[1]
        assert [card.id for card in get_someday_page(user_id, view, 1)[0]] == [video_id]

    asyncio.run(scenario())


@pytest.mark.parametrize("action", ["done", "skipped", "remote"])
def test_finish_saved_episode_and_advance_queue(integration, action, monkeypatch):
    service = integration
    monkeypatch.setattr(bot_handlers, "DEPS", Obj(settings=Obj(allowed_chat_ids=set), myshows_chat=service))

    async def scenario():
        await service.connect(message(), "viewer")
        await service.save_token(message(), "test-token")
        await service.apply_button(message(message_id=10, text="S01E01"), "later_card", ["50", "1"])
        with session_scope() as session:
            card = session.query(CardEntry).filter_by(status="someday").one()
        view = start_someday_view(card.user_id)
        if action == "remote":
            service.api.recent_watches.return_value = {1}
            await service.poll()
            service.api.mark.assert_not_awaited()
        else:
            suffix = "d" if action == "done" else "s"
            callback = Obj(message=message(), from_user=Obj(id=100), answer=AsyncMock(),
                           data=f"sm:a:{view}:1:{card.id}:{suffix}")
            await bot_handlers.cb_someday(callback)
            if action == "skipped":
                callback.answer.assert_awaited_once()
                callback.message.delete.assert_not_awaited()
                service.api.mark.assert_not_awaited()
                assert [entry.id for entry in get_someday_page(card.user_id, view, 1)[0]] == [card.id]
                return
            callback.message.delete.assert_awaited_once()
            service.api.mark.assert_awaited_once_with("test-token", 50, EPISODES[0])
        assert "S01E02" in service.bot.send_message.call_args.args[1]
        assert get_someday_page(card.user_id, view, 1)[0] == []

    asyncio.run(scenario())

def test_bulk_defers_existing_and_unannounced_series(integration):
    service = integration

    async def scenario():
        await service.connect(message(), "viewer")
        service.api.watching.return_value = [
            SHOW, {**SHOW, "show": {"id": 60, "title": "New show"}},
        ]
        service.api.episodes.side_effect = lambda show_id: [
            Episode(show_id, 1, 1, f"Episode {show_id}", AIRED),
        ] if show_id == 60 else EPISODES
        menu = message()
        await service.apply_button(menu, "defer_all", [])
        menu.answer.assert_awaited_once_with("Добавлено в Someday: 2. Открой /someday.")
        await service.poll()
        assert await service.sync(100, defer_all=True) == 0
        with session_scope() as session:
            saved = session.query(CardEntry).filter_by(status="someday").all()
            assert {card.source_key for card in saved} == {"myshows-chat:50:1", "myshows-chat:60:60"}
        service.bot.delete_message.assert_awaited_once_with(chat_id=100, message_id=10)
        assert service.bot.send_message.await_count == 1
        service.api.mark.assert_not_awaited()

    asyncio.run(scenario())


def test_refresh_replaces_card_that_telegram_cannot_edit(integration):
    service = integration

    async def scenario():
        await service.connect(message(), "viewer")
        service.bot.edit_message_reply_markup.side_effect = TelegramBadRequest(
            method=EditMessageReplyMarkup(chat_id=100, message_id=10),
            message="Bad Request: message to edit not found",
        )
        await service.apply_button(message(), "sync", [])
        assert service.bot.send_message.await_count == 2
        service.bot.delete_message.assert_awaited_once_with(chat_id=100, message_id=10)
        with session_scope() as session:
            assert session.get(MyShowsProgress, (100, 50)).message_id == 11

    asyncio.run(scenario())
