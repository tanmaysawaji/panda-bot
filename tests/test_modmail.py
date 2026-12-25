"""modmail.py and /modmail reply: DMs reach the admins, replies reach the member."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from panda.commands.modmail import MAX_REPLY, ModmailCommands
from panda.db import Database
from panda.modmail import COULD_NOT_REACH, SENT_TO_ADMINS, Modmail
from panda.setup import MODMAIL_CHANNEL_KEY
from tests.interaction_fakes import FakeInteraction, FakeRole, FakeUser, forbidden

GUILD_ID = 1234
MAIL_ID = 70
EVERYONE = SimpleNamespace(id=GUILD_ID)
PANDA_ID = 2


class FakeMailChannel:
    def __init__(self, *, public: bool = False, fail: bool = False) -> None:
        self.id = MAIL_ID
        self.public = public
        self.fail = fail
        self.sent: list[discord.Embed] = []

    def permissions_for(self, role: Any) -> Any:
        return SimpleNamespace(view_channel=self.public and role is EVERYONE)

    async def send(self, **kwargs: Any) -> None:
        assert set(kwargs) == {"embed"}
        if self.fail:
            raise forbidden()
        self.sent.append(kwargs["embed"])


class FakeDM(discord.DMChannel):
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[str] = []
        self.fail = fail

    async def send(self, content: str, **kwargs: Any) -> None:  # type: ignore[override]
        assert not kwargs
        if self.fail:
            raise forbidden()
        self.sent.append(content)


class FakeGuild:
    id = GUILD_ID
    default_role = EVERYONE

    def __init__(self, channel: FakeMailChannel | None) -> None:
        self.channel = channel

    def get_channel(self, channel_id: int) -> Any:
        return self.channel if self.channel and channel_id == MAIL_ID else None


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    database.set_setting(MODMAIL_CHANNEL_KEY, str(MAIL_ID))
    yield database
    database.close()


@pytest.fixture
def channel() -> FakeMailChannel:
    return FakeMailChannel()


@pytest.fixture
def bot(db: Database, channel: FakeMailChannel) -> Any:
    guild = FakeGuild(channel)
    ns = SimpleNamespace(
        db=db,
        config=SimpleNamespace(guild_id=GUILD_ID),
        user=SimpleNamespace(id=PANDA_ID),
        guild=guild,
    )
    ns.get_guild = lambda _id: ns.guild
    ns.modmail = Modmail(ns)
    return ns


def sender(user_id: int = 5, *, bot: bool = False, name: str = "fro_g*") -> Any:
    return SimpleNamespace(id=user_id, bot=bot, name=name, mention=f"<@{user_id}>")


def dm(text: str, *, author: Any = None, urls: tuple[str, ...] = (), fail: bool = False) -> Any:
    return SimpleNamespace(
        channel=FakeDM(fail),
        author=author or sender(),
        content=text,
        attachments=[SimpleNamespace(url=u) for u in urls],
    )


async def test_a_dm_is_posted_with_sender_text_and_attachments_and_confirmed(
    bot: Any, channel: FakeMailChannel
) -> None:
    message = dm("hello *there*", urls=("https://cdn/a.png?x=1", "https://cdn/b.mp4"))
    await bot.modmail.on_message(message)
    [embed] = channel.sent
    assert embed.description == "📨 From <@5> (fro\\_g\\*)\nhello \\*there\\*"
    [field] = embed.fields
    assert field.name == "Attachments"
    assert field.value == "https://cdn/a.png?x=1\nhttps://cdn/b.mp4"
    assert message.channel.sent == [SENT_TO_ADMINS]
    assert SENT_TO_ADMINS == "Sent to the admins. They'll reply here."


async def test_an_attachment_only_dm_is_posted(bot: Any, channel: FakeMailChannel) -> None:
    await bot.modmail.on_message(dm("", urls=("https://cdn/a.png",)))
    [embed] = channel.sent
    assert embed.description == "📨 From <@5> (fro\\_g\\*)"


async def test_a_dm_with_nothing_shows_no_text(bot: Any, channel: FakeMailChannel) -> None:
    await bot.modmail.on_message(dm(""))
    assert channel.sent[0].description.endswith("(no text)")


async def test_mentions_in_a_dm_are_shown_inert(bot: Any, channel: FakeMailChannel) -> None:
    await bot.modmail.on_message(dm("@everyone <@9>"))
    text = channel.sent[0].description
    assert "@everyone" not in text and "\\<@9\\>" in text


async def test_a_failed_post_gives_the_sender_the_fallback(
    bot: Any, channel: FakeMailChannel, caplog: pytest.LogCaptureFixture
) -> None:
    channel.fail = True
    message = dm("help")
    await bot.modmail.on_message(message)
    assert message.channel.sent == [COULD_NOT_REACH]
    assert COULD_NOT_REACH == "I couldn't reach the admins just now. Try again in a moment."
    assert any(r.levelname == "ERROR" for r in caplog.records)


async def test_an_unknown_channel_gives_the_sender_the_fallback(bot: Any) -> None:
    bot.guild.channel = None
    message = dm("help")
    await bot.modmail.on_message(message)
    assert message.channel.sent == [COULD_NOT_REACH]


async def test_a_public_modmail_channel_is_never_posted_in(
    bot: Any, channel: FakeMailChannel, caplog: pytest.LogCaptureFixture
) -> None:
    channel.public = True
    message = dm("secret")
    await bot.modmail.on_message(message)
    assert channel.sent == []
    assert message.channel.sent == [COULD_NOT_REACH]
    assert any("visible beyond panda-admin" in r.getMessage() for r in caplog.records)


async def test_the_public_refusal_is_logged_once(
    bot: Any, channel: FakeMailChannel, caplog: pytest.LogCaptureFixture
) -> None:
    channel.public = True
    for _ in range(3):
        await bot.modmail.on_message(dm("secret"))
    assert sum("visible beyond panda-admin" in r.getMessage() for r in caplog.records) == 1


async def test_a_failed_confirmation_is_logged_not_raised(
    bot: Any, channel: FakeMailChannel, caplog: pytest.LogCaptureFixture
) -> None:
    await bot.modmail.on_message(dm("hi", fail=True))
    assert len(channel.sent) == 1
    assert any("could not answer" in r.getMessage() for r in caplog.records)


async def test_dms_from_bots_and_panda_are_ignored(bot: Any, channel: FakeMailChannel) -> None:
    for author in (sender(7, bot=True), sender(PANDA_ID)):
        message = dm("beep", author=author)
        await bot.modmail.on_message(message)
        assert message.channel.sent == []
    assert channel.sent == []


async def test_guild_messages_are_ignored(bot: Any, channel: FakeMailChannel) -> None:
    message = dm("hi")
    message.channel = SimpleNamespace(id=3, sent=[])
    await bot.modmail.on_message(message)
    assert channel.sent == []


async def test_long_text_is_cut_safely_within_the_embed_limit(
    bot: Any, channel: FakeMailChannel
) -> None:
    await bot.modmail.on_message(dm("*" * 5000))
    description = channel.sent[0].description
    assert len(description) <= 4096
    assert description.endswith("…")
    body = description.split("\n", 1)[1]
    assert body[:-1].replace("\\*", "") == ""


async def test_many_long_attachment_urls_stay_inside_the_field_limit(
    bot: Any, channel: FakeMailChannel
) -> None:
    urls = tuple(f"https://cdn.example/{i}/" + "a" * 400 for i in range(10))
    await bot.modmail.on_message(dm("x", urls=urls))
    value = channel.sent[0].fields[0].value
    assert len(value) <= 1024
    assert value.endswith("more)")
    assert len(channel.sent[0]) <= 6000


# /modmail reply


class FakeMember:
    def __init__(self, *, closed: bool = False, error: Exception | None = None) -> None:
        self.id = 5
        self.mention = "<@5>"
        self.display_name = "Fro*g"
        self.closed = closed
        self.error = error
        self.dms: list[str] = []

    async def send(self, content: str, **kwargs: Any) -> None:
        assert not kwargs
        if self.error is not None:
            raise self.error
        if self.closed:
            raise discord.Forbidden(
                SimpleNamespace(status=403, reason="Forbidden"),
                {"code": 50007, "message": "Cannot send messages to this user"},
            )
        self.dms.append(content)


class FakeAdmin(FakeUser):
    display_name: str = "Ad*min"


@pytest.fixture
def cog(bot: Any) -> ModmailCommands:
    return ModmailCommands(bot)  # type: ignore[arg-type]


def reply_interaction(bot: Any) -> FakeInteraction:
    admin = FakeAdmin(id=9, roles=[FakeRole(77)])
    return FakeInteraction(bot, user=admin, channel_id=MAIL_ID)


async def test_a_reply_dms_the_member_posts_a_copy_and_says_sent(
    cog: ModmailCommands, bot: Any, channel: FakeMailChannel
) -> None:
    member, interaction = FakeMember(), reply_interaction(bot)
    await cog.reply.callback(cog, interaction, member, "See you *soon*")  # type: ignore[arg-type]
    assert member.dms == ["**Ad\\*min** (admins): See you *soon*"]
    [copy] = channel.sent
    assert copy.description == "📤 Reply to <@5> from Ad\\*min\nSee you \\*soon\\*"
    assert interaction.response.deferred == {"ephemeral": True}
    assert [(s.content, s.ephemeral) for s in interaction.followup.sent] == [("Sent.", True)]


async def test_a_reply_to_closed_dms_says_so_privately_and_posts_no_copy(
    cog: ModmailCommands, bot: Any, channel: FakeMailChannel
) -> None:
    interaction = reply_interaction(bot)
    await cog.reply.callback(cog, interaction, FakeMember(closed=True), "hi")  # type: ignore[arg-type]
    assert [(s.content, s.ephemeral) for s in interaction.followup.sent] == [
        ("I couldn't DM Fro\\*g: their DMs are closed.", True)
    ]
    assert channel.sent == []


async def test_other_dm_failures_are_not_called_closed_dms(
    cog: ModmailCommands, bot: Any, channel: FakeMailChannel
) -> None:
    interaction = reply_interaction(bot)
    other = discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"), {"code": 50001, "message": "Missing"}
    )
    with pytest.raises(discord.Forbidden):
        await cog.reply.callback(cog, interaction, FakeMember(error=other), "hi")  # type: ignore[arg-type]
    assert interaction.followup.sent == [] and channel.sent == []


async def test_a_failed_copy_still_says_sent(
    cog: ModmailCommands, bot: Any, channel: FakeMailChannel
) -> None:
    channel.fail = True
    member, interaction = FakeMember(), reply_interaction(bot)
    await cog.reply.callback(cog, interaction, member, "hi")  # type: ignore[arg-type]
    assert member.dms and [s.content for s in interaction.followup.sent] == ["Sent."]


async def test_the_copy_is_not_posted_in_a_public_channel(
    cog: ModmailCommands, bot: Any, channel: FakeMailChannel
) -> None:
    channel.public = True
    member, interaction = FakeMember(), reply_interaction(bot)
    await cog.reply.callback(cog, interaction, member, "hi")  # type: ignore[arg-type]
    assert channel.sent == []


def test_the_reply_limit_leaves_room_for_the_name_prefix() -> None:
    assert MAX_REPLY + len("**" + "x" * 64 + "** (admins): ") <= 2000


async def test_system_messages_in_the_dm_are_not_relayed(bot: Any, channel: Any) -> None:
    message = dm("")
    message.type = discord.MessageType.pins_add
    await bot.modmail.on_message(message)
    assert channel.sent == [] and message.channel.sent == []


async def test_a_reply_in_the_dm_is_relayed(bot: Any, channel: Any) -> None:
    message = dm("about that")
    message.type = discord.MessageType.reply
    await bot.modmail.on_message(message)
    assert len(channel.sent) == 1


async def test_forwarded_text_and_stickers_are_relayed(bot: Any, channel: Any) -> None:
    message = dm("")
    message.message_snapshots = [SimpleNamespace(content="look at this")]
    message.stickers = [SimpleNamespace(name="wave")]
    await bot.modmail.on_message(message)
    [embed] = channel.sent
    # Escaped like all relayed text; Discord shows "(forwarded)" and "(sticker: wave)".
    assert "\\(forwarded\\) look at this" in embed.description
    assert "\\(sticker\\: wave\\)" in embed.description
    assert "(no text)" not in embed.description
