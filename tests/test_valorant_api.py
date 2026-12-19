"""valorant/api.py: parsing recorded responses, the HTTP client and the rate limiter."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from panda.valorant import api
from panda.valorant.api import (
    COMMAND_MAX_WAIT_S,
    RESERVE_UNITS,
    Priority,
    RateLimiter,
    RiotIdNotFound,
    ValorantClient,
    ValorantUnavailable,
    parse_account,
    parse_history,
    parse_match,
    parse_match_list,
    parse_rank,
)
from tests.valorant_fakes import (
    MAIN_PUUID,
    MATCH_ID,
    OLDER_MATCH_ID,
    Clock,
    FakeQuota,
    FakeSession,
    load,
    puuid_of,
)

REGION = "eu"


# Parsing

def test_account() -> None:
    account = parse_account(load("account"))
    assert (account.puuid, account.region, account.name, account.tag, account.level) == (
        MAIN_PUUID, "eu", "Panda Tester", "EUW", 1103,
    )


def test_rank_and_peak() -> None:
    rank = parse_rank(load("mmr"))
    assert (rank.tier, rank.tier_name, rank.rr, rank.elo) == (27, "Radiant", 1177, 3277)
    assert rank.peak_tier_name == "Radiant"
    assert rank.ranked


def test_rank_without_a_peak_still_parses() -> None:
    body = load("mmr")
    body["data"]["peak"] = None
    assert parse_rank(body).peak_tier_name is None


def test_unrated_is_not_ranked() -> None:
    body = load("mmr")
    body["data"]["current"]["tier"] = {"id": 0, "name": "Unrated"}
    assert not parse_rank(body).ranked


def test_history_is_newest_first_with_dates_as_unix_seconds() -> None:
    history = parse_history(load("mmr_history"))
    assert (history.name, history.tag) == ("Panda Tester", "EUW")
    assert [e.match_id for e in history.entries][:2] == [MATCH_ID, OLDER_MATCH_ID]
    newest = history.entries[0]
    assert (newest.map_name, newest.rr_change, newest.rr, newest.elo) == ("Sunset", 15, 1177, 3277)
    assert newest.started_at == 1797273007  # 2026-12-14T18:30:07Z
    assert history.rank is not None and history.rank.elo == 3277
    assert history.entries[3].rr_change == -24


def test_history_skips_an_entry_missing_a_field(caplog: pytest.LogCaptureFixture) -> None:
    body = load("mmr_history")
    del body["data"]["history"][1]["last_change"]
    history = parse_history(body)
    assert OLDER_MATCH_ID not in [e.match_id for e in history.entries]
    assert len(history.entries) == 4
    assert any("last_change" in r.getMessage() for r in caplog.records)


def test_history_ignores_other_queues() -> None:
    body = load("mmr_history")
    body["data"]["history"][0]["queue_id"] = "premier"
    assert MATCH_ID not in [e.match_id for e in parse_history(body).entries]


def test_history_without_the_list_is_malformed() -> None:
    with pytest.raises(api._Malformed):
        parse_history({"data": {}})


def test_match() -> None:
    match = parse_match(load("match")["data"])
    assert (match.match_id, match.map_name, match.queue) == (MATCH_ID, "Sunset", "competitive")
    assert match.competitive
    red = match.team("Red")
    assert red is not None and (red.rounds_won, red.rounds_lost, red.won) == (13, 7, True)
    assert len(match.players) == 10
    me = next(p for p in match.players if p.puuid == MAIN_PUUID)
    assert (me.name, me.team_id, me.agent, me.tier_name, me.level) == (
        "Panda Tester", "Red", "Chamber", "Immortal 1", 1101,
    )
    assert (me.kills, me.deaths, me.assists, me.score) == (25, 11, 1, 6297)
    assert me.kd == pytest.approx(25 / 11)
    # 11 headshots out of 37 shots that hit.
    assert me.headshot_pct == 30
    assert me.riot_id == "Panda Tester#EUW"


def test_headshot_percentage_without_shots_is_none_and_zero_deaths_is_kills() -> None:
    match = parse_match(load("match")["data"])
    player = match.players[0]
    from dataclasses import replace

    quiet = replace(player, headshots=0, bodyshots=0, legshots=0, deaths=0, kills=4)
    assert quiet.headshot_pct is None
    assert quiet.kd == 4.0


def test_match_list() -> None:
    matches = parse_match_list(load("matches_competitive"))
    assert [m.match_id for m in matches] == [MATCH_ID, OLDER_MATCH_ID]


def test_match_missing_a_required_field_is_malformed() -> None:
    raw = load("match")["data"]
    del raw["metadata"]["map"]
    with pytest.raises(api._Malformed):
        parse_match(raw)


def test_match_drops_a_malformed_player_but_keeps_the_rest(
    caplog: pytest.LogCaptureFixture,
) -> None:
    raw = load("match")["data"]
    del raw["players"][0]["stats"]
    match = parse_match(raw)
    assert len(match.players) == 9
    assert any("stats.score" in r.getMessage() for r in caplog.records)


def test_match_list_skips_a_broken_match() -> None:
    body = load("matches_competitive")
    del body["data"][0]["metadata"]["match_id"]
    assert [m.match_id for m in parse_match_list(body)] == [OLDER_MATCH_ID]


# The HTTP client

def _client(routes: dict[str, Any], clock: Clock | None = None) -> tuple[ValorantClient, FakeSession]:
    clock = clock or Clock()
    session = FakeSession(routes)
    limiter = RateLimiter(clock=clock, sleep=clock.sleep)
    return ValorantClient("test-key", limiter=limiter, session=session), session  # type: ignore[arg-type]


async def test_account_request_shape_and_result() -> None:
    client, session = _client({"/valorant/v2/account/": (200, load("account"))})
    account = await client.account("Panda Tester", "EUW")
    assert account.puuid == MAIN_PUUID
    [(url, headers)] = session.calls
    assert url == "https://api.henrikdev.xyz/valorant/v2/account/Panda%20Tester/EUW"
    assert headers == {"Authorization": "test-key"}


async def test_account_path_escapes_slashes_and_hashes() -> None:
    client, session = _client({"/valorant/v2/account/": (200, load("account"))})
    await client.account("a/b", "c#d")
    assert session.calls[0][0].endswith("/account/a%2Fb/c%23d")


async def test_unknown_account_is_riot_id_not_found() -> None:
    client, _ = _client({"/account/": (404, {"errors": [{"code": 22}]})})
    with pytest.raises(RiotIdNotFound):
        await client.account("Nobody", "0000")


async def test_every_endpoint_path_and_query() -> None:
    client, session = _client(
        {
            "/mmr-history/": (200, load("mmr_history")),
            "/by-puuid/mmr/": (200, load("mmr")),
            "/by-puuid/matches/": (200, load("matches_competitive")),
            "/valorant/v4/match/": (200, load("match")),
        }
    )
    rank = await client.rank(REGION, MAIN_PUUID)
    history = await client.history(REGION, MAIN_PUUID)
    matches = await client.competitive_matches(REGION, MAIN_PUUID, 5)
    match = await client.match(REGION, MATCH_ID)
    assert rank.elo == 3277 and len(history.entries) == 5
    assert [m.match_id for m in matches] == [MATCH_ID, OLDER_MATCH_ID]
    assert match.match_id == MATCH_ID
    urls = [u for u, _ in session.calls]
    assert urls == [
        f"https://api.henrikdev.xyz/valorant/v3/by-puuid/mmr/eu/pc/{MAIN_PUUID}",
        f"https://api.henrikdev.xyz/valorant/v2/by-puuid/mmr-history/eu/pc/{MAIN_PUUID}",
        f"https://api.henrikdev.xyz/valorant/v4/by-puuid/matches/eu/pc/{MAIN_PUUID}"
        "?mode=competitive&size=5",
        f"https://api.henrikdev.xyz/valorant/v4/match/eu/{MATCH_ID}",
    ]


async def test_a_player_without_mmr_data_is_unranked_not_an_error() -> None:
    client, _ = _client({"/by-puuid/": (404, {"errors": [{"code": 25}]})})
    assert not (await client.rank(REGION, MAIN_PUUID)).ranked
    assert (await client.history(REGION, MAIN_PUUID)).entries == ()
    assert await client.competitive_matches(REGION, MAIN_PUUID, 5) == []


async def test_a_missing_match_is_unavailable() -> None:
    client, _ = _client({"/match/": (404, {})})
    with pytest.raises(ValorantUnavailable):
        await client.match(REGION, MATCH_ID)


@pytest.mark.parametrize("status", [400, 401, 403, 500, 502])
async def test_error_statuses_are_unavailable(status: int) -> None:
    client, _ = _client({"/account/": (status, {})})
    with pytest.raises(ValorantUnavailable):
        await client.account("a", "b")


async def test_timeouts_and_bad_json_are_unavailable() -> None:
    client, _ = _client({"/account/": asyncio.TimeoutError()})
    with pytest.raises(ValorantUnavailable):
        await client.account("a", "b")
    client, _ = _client({"/account/": (200, ValueError("not json"))})
    with pytest.raises(ValorantUnavailable):
        await client.account("a", "b")


async def test_a_missing_field_is_logged_and_unavailable(caplog: pytest.LogCaptureFixture) -> None:
    body = load("account")
    del body["data"]["puuid"]
    client, _ = _client({"/account/": (200, body)})
    with pytest.raises(ValorantUnavailable):
        await client.account("a", "b")
    assert any("data.puuid" in r.getMessage() for r in caplog.records)


async def test_a_wrong_shape_is_unavailable_not_a_crash() -> None:
    client, _ = _client({"/account/": (200, ["surprise"])})
    with pytest.raises(ValorantUnavailable):
        await client.account("a", "b")


async def test_a_429_backs_off_every_later_request_for_the_reset_period() -> None:
    clock = Clock()
    client, session = _client(
        {"/account/": (429, {}, {"X-RateLimit-Reset": "45"})}, clock
    )
    with pytest.raises(ValorantUnavailable):
        await client.account("a", "b")
    # A command won't wait 45 s: it gives up at once, without calling the API.
    with pytest.raises(ValorantUnavailable):
        await client.account("a", "b")
    assert len(session.calls) == 1
    # Background work waits the whole period out.
    await client.limiter.acquire(Priority.BACKGROUND)
    assert clock.t >= 1_000_000.0 + 45


async def test_an_exhausted_quota_header_pauses_the_next_request() -> None:
    clock = Clock()
    client, _ = _client(
        {"/account/": (200, load("account"), {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "20"})},
        clock,
    )
    await client.account("a", "b")
    await client.limiter.acquire(Priority.BACKGROUND)
    assert clock.t >= 1_000_000.0 + 20


async def test_the_session_is_closed_with_the_client() -> None:
    client, session = _client({})
    await client.close()
    assert session.closed


# The limiter

def _limiter(clock: Clock, **kwargs: Any) -> RateLimiter:
    return RateLimiter(clock=clock, sleep=clock.sleep, **kwargs)


async def test_the_limiter_starts_open_and_counts_nothing_locally() -> None:
    clock = Clock()
    limiter = _limiter(clock)
    for _ in range(100):
        await limiter.acquire(Priority.BACKGROUND)
    assert clock.slept == []


async def test_background_waits_for_the_reset_at_or_below_the_reserve() -> None:
    clock = Clock()
    limiter = _limiter(clock)
    limiter.note(RESERVE_UNITS + 1, 40)
    await limiter.acquire(Priority.BACKGROUND)
    assert clock.slept == []
    limiter.note(RESERVE_UNITS, 40)
    await limiter.acquire(Priority.BACKGROUND)
    assert clock.t == pytest.approx(1_000_000.0 + 40)


async def test_commands_use_the_reserve_and_wait_only_at_zero() -> None:
    clock = Clock()
    limiter = _limiter(clock)
    limiter.note(1, 40)
    await limiter.acquire(Priority.COMMAND)
    assert clock.slept == []
    limiter.note(0, 40)
    with pytest.raises(ValorantUnavailable):
        await limiter.acquire(Priority.COMMAND)


async def test_a_command_waits_when_the_reset_is_within_the_cap() -> None:
    clock = Clock()
    limiter = _limiter(clock)
    limiter.note(0, 2)
    await limiter.acquire(Priority.COMMAND)
    assert clock.t - 1_000_000.0 == pytest.approx(2.0)
    assert COMMAND_MAX_WAIT_S == 3.0


async def test_the_count_is_forgotten_after_the_reset() -> None:
    clock = Clock()
    limiter = _limiter(clock)
    limiter.note(0, 30)
    clock.t += 31
    await limiter.acquire(Priority.BACKGROUND)
    assert clock.slept == []


async def test_concurrent_callers_do_not_all_see_the_same_stale_count() -> None:
    clock = Clock()
    limiter = _limiter(clock)
    limiter.note(RESERVE_UNITS + 2, 30)
    for _ in range(2):
        await limiter.acquire(Priority.BACKGROUND)
    assert clock.slept == []
    await limiter.acquire(Priority.BACKGROUND)
    assert clock.t - 1_000_000.0 == pytest.approx(30.0)


async def test_commands_go_before_background_work_for_freed_units() -> None:
    clock = Clock()

    async def idle(_: float) -> None:
        # Time moves only when the test moves it, so both waiters are parked first.
        await asyncio.sleep(0)

    limiter = RateLimiter(clock=clock, sleep=idle)
    limiter.note(0, 1)
    order: list[str] = []

    async def take(name: str, priority: Priority) -> None:
        await limiter.acquire(priority)
        order.append(name)

    background = asyncio.create_task(take("background", Priority.BACKGROUND))
    await asyncio.sleep(0)
    command = asyncio.create_task(take("command", Priority.COMMAND))
    for _ in range(3):
        await asyncio.sleep(0)
    assert order == []
    clock.t += 1.0
    await asyncio.wait_for(asyncio.gather(command, background), 1)
    assert order == ["command", "background"]


async def test_a_429_backoff_blocks_background_and_fails_commands_fast() -> None:
    clock = Clock()
    limiter = _limiter(clock)
    limiter.back_off(30)
    with pytest.raises(ValorantUnavailable):
        await limiter.acquire(Priority.COMMAND)
    await limiter.acquire(Priority.BACKGROUND)
    assert clock.t - 1_000_000.0 >= 30
    limiter.back_off(2)
    before = clock.t
    await limiter.acquire(Priority.COMMAND)
    assert clock.t - before >= 2


async def test_back_off_is_capped() -> None:
    clock = Clock()
    limiter = _limiter(clock)
    limiter.back_off(10_000)
    await limiter.acquire(Priority.BACKGROUND)
    assert clock.t - 1_000_000.0 <= api.MAX_BACKOFF_S + 1
    assert puuid_of("Panda Tester") == MAIN_PUUID


async def test_response_headers_feed_the_limiter_whatever_their_case() -> None:
    clock = Clock()
    client, _ = _client(
        {"/account/": (200, load("account"), {"x-ratelimit-remaining": "8", "x-ratelimit-reset": "25"})},
        clock,
    )
    await client.account("a", "b")
    await client.limiter.acquire(Priority.BACKGROUND)
    assert clock.t == pytest.approx(1_000_000.0 + 25)


async def test_a_multi_unit_response_is_paced_by_what_the_header_says() -> None:
    # One request that cost 1 + 14 Riot requests leaves 6 units; the call count
    # (one) says nothing about that.
    clock = Clock()
    quota = FakeQuota(clock)
    client, _ = _client({"/account/": lambda text: quota.respond(text, load("account"), cost=15)}, clock)
    await client.account("a", "b")
    await client.account("a", "b")  # a command may still use the reserve
    assert clock.slept == []
    await client.limiter.acquire(Priority.BACKGROUND)
    assert clock.t >= 1_000_000.0 + 59


# 404s

def _not_found(code: Any) -> tuple[int, Any]:
    return 404, {"errors": [{"code": code, "message": "x", "status": 404}]}


async def test_only_error_code_22_is_riot_id_not_found() -> None:
    client, _ = _client({"/account/": _not_found(22)})
    with pytest.raises(RiotIdNotFound):
        await client.account("a", "b")


@pytest.mark.parametrize("body", [_not_found(23), _not_found(24), _not_found(26), _not_found(0),
                                  (404, {}), (404, ValueError("html")), (404, {"errors": []})])
async def test_any_other_404_on_an_account_lookup_is_unavailable(body: tuple[int, Any]) -> None:
    client, _ = _client({"/account/": body})
    with pytest.raises(ValorantUnavailable):
        await client.account("a", "b")


@pytest.mark.parametrize("code", [22, 23, 24, 26, None])
async def test_a_transient_404_is_not_an_unranked_player(code: Any) -> None:
    client, _ = _client({"/by-puuid/": _not_found(code)})
    with pytest.raises(ValorantUnavailable):
        await client.rank(REGION, MAIN_PUUID)
    with pytest.raises(ValorantUnavailable):
        await client.history(REGION, MAIN_PUUID)
    with pytest.raises(ValorantUnavailable):
        await client.stored_history(REGION, MAIN_PUUID, 5)
    with pytest.raises(ValorantUnavailable):
        await client.competitive_matches(REGION, MAIN_PUUID, 5)


async def test_a_missing_match_with_code_22_is_still_unavailable() -> None:
    client, _ = _client({"/match/": _not_found(22)})
    with pytest.raises(ValorantUnavailable):
        await client.match(REGION, MATCH_ID)


async def test_stored_history_path_and_parsing() -> None:
    # Recorded from the real API: unlike the live endpoint, `data` is a bare list.
    client, session = _client({"/stored-mmr-history/": (200, load("stored_mmr_history"))})
    history = await client.stored_history(REGION, MAIN_PUUID, 10)
    assert [(e.map_name, e.rr_change, e.tier_name) for e in history.entries] == [
        ("Lotus", 21, "Platinum 2"),
        (history.entries[1].map_name, history.entries[1].rr_change, history.entries[1].tier_name),
    ]
    assert len(history.entries) == 2 and (history.name, history.tag) == (None, None)
    assert session.calls[0][0] == (
        f"https://api.henrikdev.xyz/valorant/v2/by-puuid/stored-mmr-history/eu/pc/{MAIN_PUUID}?size=10"
    )


# Large bodies

async def test_a_large_body_is_parsed_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    body = load("account")
    body["padding"] = "x" * api.LARGE_BODY_BYTES
    threads: list[Any] = []
    real = asyncio.to_thread

    async def spy(func: Any, *args: Any) -> Any:
        threads.append(func)
        return await real(func, *args)

    monkeypatch.setattr(api.asyncio, "to_thread", spy)
    client, _ = _client({"/account/": (200, body)})
    assert (await client.account("a", "b")).puuid == MAIN_PUUID
    assert len(threads) == 1


async def test_a_small_body_is_parsed_inline(monkeypatch: pytest.MonkeyPatch) -> None:
    async def forbidden_call(*_: Any) -> Any:
        raise AssertionError("a small body must not use a thread")

    monkeypatch.setattr(api.asyncio, "to_thread", forbidden_call)
    client, _ = _client({"/account/": (200, load("account"))})
    await client.account("a", "b")


def test_party_id_is_parsed_and_a_missing_one_is_empty() -> None:
    raw = load("match")["data"]
    del raw["players"][1]["party_id"]
    players = parse_match(raw).players
    assert players[0].party_id == "4cf0b1b9-e298-4c28-b700-7314ec3075c8"
    assert players[1].party_id == ""
