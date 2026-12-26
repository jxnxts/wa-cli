"""wa react and wa mark-read against a fake GoWA and synthetic databases. Nothing real is used."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from conftest import ANA_JID, APPLE, BRUNO_LID, BRUNO_PHONE, DANI_JID, GROUP_JID
from fake_gowa import SECRET, FakeGowa
from fake_whatsapp import FakeClock
from wa import cli, companion as comp, mcp_server, message_actions as ma
from wa.core import WhatsApp, own_reaction_from_receipt
from wa.db import ActionRefused, InvalidArgument, NotFoundError, SendRefused

ALLOW = {"WA_ALLOW_SEND": "1", "WA_ALLOW_ACTIONS": "1"}
CHANNEL = "120363000000000099@newsletter"
BRUNO_PN = f"{BRUNO_PHONE}@s.whatsapp.net"


@pytest.fixture
def gowa():
    with FakeGowa() as g:
        yield g


@pytest.fixture
def client(gowa):
    return comp.GowaClient(gowa.url, SECRET)


@pytest.fixture
def env(tmp_path):
    return {"WA_MAC_HOME": str(tmp_path / "home"), **ALLOW}


def _sql(data_dir, *statements):
    c = sqlite3.connect(data_dir / "ChatStorage.sqlite")
    for sql, params in statements:
        c.execute(sql, params)
    c.commit()
    c.close()


def _store(gowa, data_dir, pk, chat, sender, from_me=False):
    """GoWA has the message `pk` of the synthetic database, filed under `chat`."""
    c = sqlite3.connect(data_dir / "ChatStorage.sqlite")
    date = c.execute("SELECT ZMESSAGEDATE FROM ZWAMESSAGE WHERE Z_PK = ?", (pk,)).fetchone()[0]
    c.close()
    at = datetime.fromtimestamp(int(date + APPLE), tz=timezone.utc).isoformat()
    gowa.stored[(chat, f"STANZA{pk}")] = {"sender_jid": sender, "is_from_me": from_me, "timestamp": at}


def _field(number, value):
    def varint(n):
        out = b""
        while n > 0x7F:
            out += bytes([n & 0x7F | 0x80])
            n >>= 7
        return out + bytes([n])

    if isinstance(value, int):
        return varint(number << 3) + varint(value)
    return varint(number << 3 | 2) + varint(len(value)) + value


def receipt_info(*reactions):
    """ZRECEIPTINFO with (jid or None for the owner, emoji, time) entries."""
    body = b""
    for jid, emoji, at in reactions:
        one = _field(1, b"3EB0REACTION")
        one += _field(2, jid.encode()) if jid else b""
        one += _field(3, emoji.encode()) if emoji else b""
        body += _field(1, one + _field(4, at))
    return _field(2, b"\x0a\x00") + _field(4, 1) + _field(7, body)


def _set_reactions(data_dir, pk, *reactions):
    _sql(data_dir, ("DELETE FROM ZWAMESSAGEINFO WHERE ZMESSAGE = ?", (pk,)),
         ("INSERT INTO ZWAMESSAGEINFO (ZMESSAGE, ZRECEIPTINFO) VALUES (?, ?)", (pk, receipt_info(*reactions))))


def _react(wa, client, env, *a, **kw):
    clock = FakeClock()
    return ma.react(wa, *a, env=env, client_factory=lambda: client, sleep=clock.sleep, clock=clock, **kw)


def _mark(wa, client, env, *a, **kw):
    clock = FakeClock()
    return ma.mark_read(wa, *a, env=env, client_factory=lambda: client, sleep=clock.sleep, clock=clock, **kw)


# ------------------------------------------------------------ emoji and stored reactions


@pytest.mark.parametrize("emoji", ["👍", "❤️", "❤", "👍🏽", "👨‍👩‍👧", "🇧🇷", "1️⃣", "🏴󠁧󠁢󠁥󠁮󠁧󠁿", "☝🏻", "❤️‍🔥", "🏳️‍🌈", " 😂 "])
def test_one_emoji_is_accepted(emoji):
    assert ma.validate_emoji(emoji) == emoji.strip()


@pytest.mark.parametrize("bad", ["", None, "  ", "ok", "👍👍", "👍 ok", "1", "#", ":)", "🇧", "🇧🇷🇧🇷", "\u200d", "\ufe0f", "é"])
def test_anything_else_is_refused(bad):
    with pytest.raises(InvalidArgument):
        ma.validate_emoji(bad)


def test_own_reaction_is_the_one_without_a_jid():
    assert own_reaction_from_receipt(receipt_info((ANA_JID, "😂", 5), (None, "👍", 7))) == {"emoji": "👍", "at": 7}
    assert own_reaction_from_receipt(receipt_info((None, "", 9))) == {"emoji": "", "at": 9}  # removed
    for blob in (None, b"", receipt_info((ANA_JID, "😂", 5)), b"\xff\xff\xff", b"\x3a\x7f\x01", b"\x0b"):
        assert own_reaction_from_receipt(blob) is None


# ------------------------------------------------------------ react


def test_react_plan_sends_nothing(wa, data_dir, client, gowa, env):
    _store(gowa, data_dir, 102, ANA_JID, ANA_JID)
    out = _react(wa, client, env, ANA_JID, 102, "👍")
    assert out["mode"] == "plan" and out["done"] is False and out["companion_ready"] is True
    assert out["message"]["whatsapp_id"] == "STANZA102" and out["rate"]["last_day"] == 0
    assert gowa.posts() == [] and "not for wa" not in json.dumps(out)


@pytest.mark.parametrize("ref", [102, "102", "STANZA102"])
def test_react_by_either_id_and_verified_in_the_database(wa, data_dir, client, gowa, env, ref):
    _store(gowa, data_dir, 102, ANA_JID, ANA_JID)
    gowa.on_post = lambda path, body: _set_reactions(data_dir, 102, (ANA_JID, "😂", 1), (None, "👍", 2))
    out = _react(wa, client, env, "+55 61 91111-2222", ref, "👍", confirm=True)
    assert out["done"] is True and out["verified"] is True and out["rate"]["last_day"] == 1
    post = gowa.posts("/message/")
    assert [(p["path"], p["body"]) for p in post] == [
        ("/message/STANZA102/reaction", {"phone": ANA_JID, "emoji": "👍"})]
    assert gowa.reactions == [{"id": "STANZA102", "emoji": "👍", "from_me": False}]


def test_react_refuses_when_gowa_does_not_have_a_received_message(wa, client, gowa, env):
    plan = _react(wa, client, env, ANA_JID, 102, "👍")
    assert plan["companion_ready"] is False and "lost" in plan["via_note"]
    with pytest.raises(ma.MessageNotInCompanion) as exc:
        _react(wa, client, env, ANA_JID, 102, "👍", confirm=True)
    assert exc.value.to_dict()["error"] == "message_not_in_companion"
    assert gowa.posts() == [] and comp.check_rate(env, FakeClock()())["last_day"] == 0


def test_react_refuses_a_copy_with_the_wrong_author(wa, data_dir, client, gowa, env):
    for sender, me in (("", False), (GROUP_JID, False), (DANI_JID, True)):
        _store(gowa, data_dir, 300, GROUP_JID, sender, me)
        with pytest.raises(ma.MessageNotInCompanion):
            _react(wa, client, env, GROUP_JID, 300, "👍", confirm=True)
    assert gowa.posts() == []


def test_react_to_my_own_message_needs_no_copy(wa, client, gowa, env):
    assert _react(wa, client, env, ANA_JID, 101, "👍", confirm=True)["done"] is True
    assert gowa.reactions[0]["from_me"] is True


def test_react_uses_the_form_under_which_gowa_keeps_the_chat(wa, data_dir, client, gowa, env):
    """The Desktop chat is an @lid; GoWA files it under the number once it knows it."""
    _store(gowa, data_dir, 200, BRUNO_PN, BRUNO_PN)
    _react(wa, client, env, "bruno", 200, "👍", confirm=True)
    assert gowa.posts("/message/")[0]["body"]["phone"] == BRUNO_PN and gowa.reactions[0]["from_me"] is False
    gowa.stored.clear()
    _store(gowa, data_dir, 200, BRUNO_LID, BRUNO_LID)
    out = _react(wa, client, env, "bruno", 200, "👍", confirm=True)
    assert gowa.posts("/message/")[1]["body"]["phone"] == BRUNO_LID
    assert out["verified"] is False and "@lid" in out["note"]


def test_the_copy_is_looked_up_in_local_time_then_utc(wa, data_dir, client, gowa, monkeypatch):
    offsets = []
    monkeypatch.setattr(client, "results", lambda m, p, query: offsets.append(
        datetime.fromisoformat(query["start_time"]).utcoffset()) or {"data": None})
    row = wa.find_message(102)
    assert ma._companion_copy(client, wa, row) is None
    local = datetime.fromtimestamp(row["d"] + APPLE).astimezone().utcoffset()
    assert offsets[0] == local and offsets[-1] == timedelta(0)


def test_react_in_a_group_and_remove(wa, data_dir, client, gowa, env):
    _store(gowa, data_dir, 300, GROUP_JID, DANI_JID)
    _set_reactions(data_dir, 300, (None, "❤️", 1))
    gowa.on_post = lambda path, body: _set_reactions(data_dir, 300, (None, "", 2))
    out = _react(wa, client, env, GROUP_JID, 300, remove=True, confirm=True)
    assert out["current_reaction"] == "❤️" and out["op"] == "unreact" and out["verified"] is True
    assert gowa.posts("/message/")[0]["body"] == {"phone": GROUP_JID, "emoji": ""}


def test_react_not_verified_is_not_repeated(wa, data_dir, client, gowa, env):
    _store(gowa, data_dir, 102, ANA_JID, ANA_JID)
    _set_reactions(data_dir, 102, (None, "👍", 1))  # the same one was already there: it proves nothing
    out = _react(wa, client, env, ANA_JID, 102, "👍", confirm=True)
    assert out["done"] is True and out["verified"] is False and out["reason"] == "not_seen_in_db"
    assert len(gowa.posts("/message/")) == 1


def test_react_refuses_other_chats_channels_and_bad_messages(wa, client, gowa, env):
    with pytest.raises(InvalidArgument, match="not from the chat"):
        _react(wa, client, env, ANA_JID, 200, "👍", confirm=True)
    with pytest.raises(InvalidArgument, match="not from the chat"):
        _react(wa, client, env, GROUP_JID, "STANZA102", "👍", confirm=True)
    with pytest.raises(InvalidArgument, match="channels"):
        _react(wa, client, env, CHANNEL, 102, "👍", confirm=True)
    with pytest.raises(InvalidArgument, match="system notice"):
        _react(wa, client, env, GROUP_JID, 301, "👍", confirm=True)
    with pytest.raises(NotFoundError):
        _react(wa, client, env, ANA_JID, "3EB0UNKNOWN", "👍", confirm=True)
    with pytest.raises(NotFoundError):  # a hidden chat stays hidden
        _react(wa, client, env, ANA_JID, 400, "👍", confirm=True)
    for bad in ({"emoji": "ok"}, {}, {"emoji": "👍", "remove": True}):
        with pytest.raises(InvalidArgument):
            _react(wa, client, env, ANA_JID, 102, confirm=True, **bad)
    assert gowa.calls == []


def test_react_is_guarded_and_limited_like_a_send(wa, data_dir, client, gowa, env):
    _store(gowa, data_dir, 102, ANA_JID, ANA_JID)
    with pytest.raises(SendRefused):
        _react(wa, client, {**env, "WA_ALLOW_SEND": "0"}, ANA_JID, 102, "👍", confirm=True)
    assert gowa.calls == []
    one = {**env, "WA_COMPANION_MAX_PER_MINUTE": "1"}
    clock = FakeClock()
    comp.send(client, wa, ANA_JID, "hi", env=one, clock=clock)  # a text and a reaction share the limit
    with pytest.raises(comp.RateLimited):
        ma.react(wa, ANA_JID, 102, "👍", confirm=True, env=one, client_factory=lambda: client, clock=clock)
    assert gowa.posts("/message/") == []


def test_react_failures_and_the_limit(wa, client, gowa, env):
    path = "/message/STANZA101/reaction"
    gowa.fail[path] = (500, {"code": "INTERNAL", "message": "boom"})
    with pytest.raises(comp.CompanionFailed):
        _react(wa, client, env, ANA_JID, 101, "👍", confirm=True)
    assert comp.check_rate(env, FakeClock()())["last_day"] == 0  # refused: does not count
    gowa.fail[path] = (504, {"code": "GATEWAY_TIMEOUT", "message": "timed out"})
    with pytest.raises(comp.CompanionFailed) as exc:
        _react(wa, client, env, ANA_JID, 101, "👍", confirm=True)
    assert exc.value.details["possibly_sent"] is True
    assert comp.check_rate(env, FakeClock()())["last_day"] == 1


def test_both_need_the_companion(wa, client, gowa, env):
    gowa.connected = False
    assert "not connected" in _react(wa, client, env, ANA_JID, 102, "👍")["via_note"]
    for call in (lambda: _react(wa, client, env, ANA_JID, 102, "👍", confirm=True),
                 lambda: _mark(wa, client, env, ANA_JID, confirm=True)):
        with pytest.raises(comp.CompanionUnavailable):
            call()
    assert gowa.posts() == []


# ------------------------------------------------------------ mark as read


def test_mark_read_plan_counts_and_stays_offline(wa, client, gowa, env):
    out = _mark(wa, client, env, ANA_JID)
    assert out["mode"] == "plan" and out["unread"] == 2 and out["receipts_planned"] == 2
    assert gowa.calls == []


def test_mark_read_one_receipt_per_message_then_the_chat(wa, data_dir, client, gowa, env):
    def on_post(path, body):
        if path.startswith("/chat/"):
            _sql(data_dir, ("UPDATE ZWACHATSESSION SET ZUNREADCOUNT = 0 WHERE Z_PK = 1", ()))

    gowa.on_post = on_post
    out = _mark(wa, client, env, ANA_JID, confirm=True)
    assert out["done"] is True and out["verified"] is True
    assert out["receipts"] == {"sent": 2, "not_in_companion": 0, "not_sent": 0}
    assert [(p["path"], p["body"]) for p in gowa.posts()] == [
        ("/message/STANZA103/read", {"phone": ANA_JID}),
        ("/message/STANZA104/read", {"phone": ANA_JID}),
        (f"/chat/{ANA_JID}/read", {"read": True})]


def test_mark_read_group_reports_messages_gowa_does_not_have(wa, data_dir, client, gowa, env):
    _store(gowa, data_dir, 302, GROUP_JID, DANI_JID)
    out = _mark(wa, client, env, GROUP_JID, confirm=True)
    # 5 unread, but only two received messages in the database (a system notice and my own do not count).
    assert out["receipts"] == {"sent": 1, "not_in_companion": 1, "not_sent": 3}
    assert gowa.posts()[-1]["path"] == f"/chat/{GROUP_JID}/read"
    assert out["verified"] is False and out["reason"] == "not_seen_in_db"
    assert len(gowa.posts("/chat/")) == 1


def test_mark_read_already_read_does_not_touch_the_network(wa, client, gowa, env):
    assert _mark(wa, client, env, "bruno")["already"] is True
    out = _mark(wa, client, env, "bruno", confirm=True)
    assert out["already"] is True and out["done"] is True and gowa.calls == []


def test_mark_read_chat_marked_unread_by_hand(wa, data_dir, client, gowa, env):
    _sql(data_dir, ("UPDATE ZWACHATSESSION SET ZUNREADCOUNT = -1 WHERE Z_PK = 2", ()))
    out = _mark(wa, client, env, BRUNO_LID, confirm=True)
    assert out["marked_unread"] is True and out["unread"] == 0 and out["receipts"]["not_sent"] == 0
    assert [p["path"] for p in gowa.posts()] == [f"/chat/{BRUNO_LID}/read"]


def test_mark_read_caps_the_receipts(wa, client, gowa, env, monkeypatch):
    monkeypatch.setattr(ma, "MAX_READ_RECEIPTS", 1)
    out = _mark(wa, client, env, ANA_JID, confirm=True)
    assert out["receipts"] == {"sent": 1, "not_in_companion": 0, "not_sent": 1}
    assert gowa.posts()[0]["path"] == "/message/STANZA104/read"  # the newest


def test_mark_read_gate_channel_and_failure(wa, client, gowa, env):
    with pytest.raises(ActionRefused):
        _mark(wa, client, {**env, "WA_ALLOW_ACTIONS": "0"}, ANA_JID, confirm=True)
    with pytest.raises(InvalidArgument, match="channels"):
        _mark(wa, client, env, CHANNEL, confirm=True)
    assert gowa.calls == []
    gowa.fail["/message/STANZA104/read"] = (500, {"code": "INTERNAL", "message": "boom"})
    with pytest.raises(comp.CompanionFailed) as exc:
        _mark(wa, client, env, ANA_JID, confirm=True)
    assert exc.value.details["receipts_sent"] == 1 and exc.value.details["chat_marked"] is False
    assert gowa.posts("/chat/") == []


# ------------------------------------------------------------ CLI and MCP


def test_cli_and_mcp(data_dir, client, gowa, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_companion_factory", lambda: client)
    monkeypatch.setattr(mcp_server, "_companion_factory", lambda: client)
    monkeypatch.setattr(ma, "VERIFY_TIMEOUT", 0.0)
    _store(gowa, data_dir, 102, ANA_JID, ANA_JID)

    def run(*argv):
        code = cli.run(list(argv))
        return code, json.loads(capsys.readouterr().out)

    code, out = run("react", "--to", ANA_JID, "--message", "102", "--emoji", "👍")
    assert code == 0 and out["mode"] == "plan"
    code, out = run("react", "--to", ANA_JID, "--message", "102", "--emoji", "👍", "--confirm")
    assert code == 1 and out["error"] == "send_refused"
    code, out = run("mark-read", "--to", ANA_JID, "--confirm")
    assert code == 1 and out["error"] == "action_refused"
    with pytest.raises(SystemExit):  # one of --emoji and --remove
        cli.run(["react", "--to", ANA_JID, "--message", "102"])
    assert mcp_server.wa_react(ANA_JID, 102, "👍", confirm=True)["error"] == "send_refused"
    assert mcp_server.wa_mark_read(ANA_JID, confirm=True)["error"] == "action_refused"
    assert gowa.posts() == []

    monkeypatch.setenv("WA_ALLOW_SEND", "1")
    monkeypatch.setenv("WA_ALLOW_ACTIONS", "1")
    code, out = run("react", "--to", ANA_JID, "--message", "STANZA102", "--remove", "--confirm")
    assert code == 0 and out["done"] is True and out["verified"] is False
    code, out = run("mark-read", "--to", ANA_JID, "--confirm")
    assert code == 0 and out["done"] is True
    assert mcp_server.wa_react(ANA_JID, "STANZA102", "👍", confirm=True)["done"] is True
    assert mcp_server.wa_mark_read(ANA_JID)["mode"] == "plan"

    tools = {t.name: t for t in asyncio.run(mcp_server.mcp.list_tools())}
    for name in ("wa_react", "wa_mark_read"):
        assert "confirm=true" in tools[name].description and tools[name].annotations.readOnlyHint is False
        assert tools[name].inputSchema["properties"]["confirm"]["default"] is False


def test_hidden_chats_stay_hidden(data_dir, client, env):
    with WhatsApp() as w, pytest.raises(NotFoundError):
        _mark(w, client, env, "5561900000001@s.whatsapp.net")
