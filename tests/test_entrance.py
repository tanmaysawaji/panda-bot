"""commands/entrance.py: /entrance set and /entrance clear."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from panda.commands.entrance import Entrance
from panda.db import Database
from tests.interaction_fakes import FakeBot, FakeInteraction, FakeUser


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    yield database
    database.close()


@pytest.fixture
def bot(db: Database) -> FakeBot:
    return FakeBot(db)


@pytest.fixture
def cog(bot: FakeBot) -> Entrance:
    return Entrance(bot)  # type: ignore[arg-type]


def _reply(interaction: FakeInteraction) -> tuple[str | None, bool]:
    [sent] = interaction.response.sent
    return sent.content, sent.ephemeral


async def _set(cog: Entrance, bot: FakeBot, value: str, user_id: int = 7) -> FakeInteraction:
    interaction = FakeInteraction(bot, user=FakeUser(id=user_id))
    await cog.set_.callback(cog, interaction, value)  # type: ignore[arg-type]
    return interaction


async def _clear(cog: Entrance, bot: FakeBot, user_id: int = 7) -> FakeInteraction:
    interaction = FakeInteraction(bot, user=FakeUser(id=user_id))
    await cog.clear.callback(cog, interaction)  # type: ignore[arg-type]
    return interaction


def test_is_a_group_named_entrance(cog: Entrance) -> None:
    group = cog.app_command
    assert group is not None and group.name == "entrance"
    assert sorted(c.name for c in group.commands) == ["clear", "set"]


async def test_set(cog: Entrance, bot: FakeBot, db: Database) -> None:
    sound_id = db.add_sound(name="**hey**", emoji="🐸", duration_ms=1000, added_by=1)
    interaction = await _set(cog, bot, str(sound_id))
    assert _reply(interaction) == (
        "Your entrance sound is 🐸 **\\*\\*hey\\*\\***. Panda plays it when you join voice.",
        True,
    )
    assert db.get_entrance(7).id == sound_id  # type: ignore[union-attr]


async def test_set_replaces_the_previous_choice(cog: Entrance, bot: FakeBot, db: Database) -> None:
    a = db.add_sound(name="a", emoji="🐸", duration_ms=1000, added_by=1)
    b = db.add_sound(name="b", emoji="🔨", duration_ms=1000, added_by=1)
    await _set(cog, bot, str(a))
    await _set(cog, bot, str(b))
    assert db.get_entrance(7).id == b  # type: ignore[union-attr]


@pytest.mark.parametrize("value", ["9999", "hey", ""])
async def test_set_unknown_sound(cog: Entrance, bot: FakeBot, db: Database, value: str) -> None:
    interaction = await _set(cog, bot, value)
    assert _reply(interaction) == ("I can't find that sound.", True)
    assert db.get_entrance(7) is None


async def test_clear(cog: Entrance, bot: FakeBot, db: Database) -> None:
    sound_id = db.add_sound(name="a", emoji="🐸", duration_ms=1000, added_by=1)
    db.set_entrance(7, sound_id)
    db.set_entrance(8, sound_id)
    assert _reply(await _clear(cog, bot)) == ("Your entrance sound is cleared.", True)
    assert db.get_entrance(7) is None
    assert db.get_entrance(8) is not None


async def test_clear_when_none_set(cog: Entrance, bot: FakeBot) -> None:
    assert _reply(await _clear(cog, bot)) == ("You don't have an entrance sound.", True)
