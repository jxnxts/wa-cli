"""Reacting to a message and marking a chat as read, through the companion only.

What GoWA does (read in its source, branch wa-companion):

- `POST /message/<id>/reaction {"phone", "emoji"}` (an empty emoji removes the reaction). The
  key of the reaction says who wrote the message, and GoWA takes that from its **own** database.
  When the message is not there it assumes the owner wrote it and still answers 200, so a
  reaction to a received message would go out with the wrong key and vanish. That is why
  react() first asks GoWA for the message and refuses when GoWA does not have it.
- `POST /message/<id>/read {"phone"}` sends one read receipt. In a group GoWA needs the message
  in its database (it names the author in the receipt) and fails without it.
- `POST /chat/<jid>/read {"read": true}` marks the whole chat as read on the owner's own devices
  (app state). It sends no receipt. mark_read() uses both routes.

Guards: a reaction notifies the other person, so it counts as a send (WA_ALLOW_SEND and the
companion's rate limit). Marking as read needs WA_ALLOW_ACTIONS.
"""

from __future__ import annotations

import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Mapping
from urllib.parse import quote

from . import companion as comp
from .actions import actions_allowed
from .core import SESSION_KINDS, WhatsApp, apple_to_iso, phone_digits
from .db import APPLE_EPOCH_OFFSET, ActionRefused, InvalidArgument, NotFoundError, SendRefused, WAError
from .send import send_allowed

ClientFactory = Callable[[], comp.GowaClient]

VERIFY_TIMEOUT = 5.0
VERIFY_POLL = 0.5
# GoWA takes one message per request, and each one is a receipt on the wire.
MAX_READ_RECEIPTS = 50
LOOKUP_LIMIT = 100  # GoWA's maximum page
LOOKUP_SLACK = 2  # seconds around the message's date

UNREACTABLE_TYPES = {6: "a system notice", 14: "a deleted message"}


class MessageNotInCompanion(WAError):
    code = "message_not_in_companion"


# ------------------------------------------------------------ one emoji

# Code points with the Unicode property Emoji, without ASCII (keycaps), regional indicators
# (flags) and skin tones, which only count inside a sequence. Source: emoji-data.txt.
_EMOJI_TABLE = """
A9 AE 203C 2049 2122 2139 2194-2199 21A9-21AA 231A-231B 2328 23CF 23E9-23F3 23F8-23FA 24C2 25AA-25AB 25B6 25C0
25FB-25FE 2600-2604 260E 2611 2614-2615 2618 261D 2620 2622-2623 2626 262A 262E-262F 2638-263A 2640 2642 2648-2653
265F-2660 2663 2665-2666 2668 267B 267E-267F 2692-2697 2699 269B-269C 26A0-26A1 26A7 26AA-26AB 26B0-26B1 26BD-26BE
26C4-26C5 26C8 26CE-26CF 26D1 26D3-26D4 26E9-26EA 26F0-26F5 26F7-26FA 26FD 2702 2705 2708-270D 270F 2712 2714 2716
271D 2721 2728 2733-2734 2744 2747 274C 274E 2753-2755 2757 2763-2764 2795-2797 27A1 27B0 27BF 2934-2935 2B05-2B07
2B1B-2B1C 2B50 2B55 3030 303D 3297 3299 1F004 1F0CF 1F170-1F171 1F17E-1F17F 1F18E 1F191-1F19A 1F201-1F202 1F21A
1F22F 1F232-1F23A 1F250-1F251 1F300-1F321 1F324-1F393 1F396-1F397 1F399-1F39B 1F39E-1F3F0 1F3F3-1F3F5 1F3F7-1F3FA
1F400-1F4FD 1F4FF-1F53D 1F549-1F54E 1F550-1F567 1F56F-1F570 1F573-1F57A 1F587 1F58A-1F58D 1F590 1F595-1F596
1F5A4-1F5A5 1F5A8 1F5B1-1F5B2 1F5BC 1F5C2-1F5C4 1F5D1-1F5D3 1F5DC-1F5DE 1F5E1 1F5E3 1F5E8 1F5EF 1F5F3 1F5FA-1F64F
1F680-1F6C5 1F6CB-1F6D2 1F6D5-1F6D9 1F6DC-1F6E5 1F6E9 1F6EB-1F6EC 1F6F0 1F6F3-1F6FC 1F7E0-1F7EB 1F7F0 1F90C-1F93A
1F93C-1F945 1F947-1F9FF 1FA70-1FAFF
"""


def _emoji_regex():
    parts = []
    for item in _EMOJI_TABLE.split():
        first, _, last = item.partition("-")
        parts.append(f"\\U{int(first, 16):08X}" + (f"-\\U{int(last, 16):08X}" if last else ""))
    one = f"[{''.join(parts)}](?:\\uFE0F?[\\U0001F3FB-\\U0001F3FF]|\\uFE0F)?"
    return re.compile(
        "(?:[\\U0001F1E6-\\U0001F1FF]{2}"  # flag
        "|[0-9#*]\\uFE0F?\\u20E3"  # keycap
        "|\\U0001F3F4[\\U000E0020-\\U000E007E]+\\U000E007F"  # subdivision flag
        f"|{one}(?:\\u200D{one})*)"
    )


_EMOJI = _emoji_regex()


def validate_emoji(value: str | None) -> str:
    emoji = (value or "").strip()
    if not _EMOJI.fullmatch(emoji):
        raise InvalidArgument("give exactly one emoji, for example 👍 (no text, and not two emojis)")
    return emoji


def _same_emoji(a: str | None, b: str | None) -> bool:
    return (a or "").replace("\ufe0f", "") == (b or "").replace("\ufe0f", "")


# ------------------------------------------------------------ the chat


def _refuse_channel(to: str) -> None:
    if (to or "").strip().endswith("@newsletter"):
        raise InvalidArgument(
            "channels (@newsletter) are not supported here: they need their own reaction and read calls, "
            "which these GoWA routes do not make. Nothing was done.")


def _target_chat(wa: WhatsApp, to: str) -> tuple[dict, dict]:
    """(target, chat): the recipient, resolved like in a send, and its existing chat on this Mac."""
    _refuse_channel(to)
    target = comp.resolve_target(wa, to)
    rows = wa.chats_by_jids(target["candidates"])
    if not rows:
        raise NotFoundError(f"no chat with {to} on this Mac")
    if len(rows) > 1:
        # A chat that only shares the contact's name (see resolve_target) never wins over one of the number.
        known = {target["jid"], *(wa.jids_for_phone(phone_digits(target["phone"])) if target.get("phone") else ())}
        rows = [r for r in rows if r["ZCONTACTJID"] in known] or rows
    row = next((r for r in rows if r["ZUNREADCOUNT"]), rows[0])
    chat = {"pk": row["Z_PK"], "jid": row["ZCONTACTJID"], "unread": int(row["ZUNREADCOUNT"] or 0),
            "kind": SESSION_KINDS.get(row["ZSESSIONTYPE"])}
    return target, chat


def _shown_target(target: dict, jid: str) -> dict:
    return {k: v for k, v in {**target, "jid": jid}.items() if k != "candidates"}


def _connected(client_factory: ClientFactory) -> comp.GowaClient:
    client = client_factory()
    if not comp.is_connected(client):
        raise comp.CompanionUnavailable(
            "This only works through the companion, and it is not connected (`wa companion status`). Nothing was done.")
    return client


def _poll(check: Callable[[], bool], sleep: Callable[[float], None], clock: Callable[[], float]) -> bool:
    deadline = clock() + VERIFY_TIMEOUT
    while True:
        try:
            if check():
                return True
        except WAError:
            pass
        if clock() >= deadline:
            return False
        sleep(VERIFY_POLL)


# ------------------------------------------------------------ react


def _companion_copy(client: comp.GowaClient, wa: WhatsApp, row) -> tuple[str, dict] | None:
    """(chat jid, message) under which GoWA stores this message, or None.

    GoWA files a one-to-one chat under the phone number when it knows it and under the @lid
    otherwise, and this route does not convert, so every form is tried. It compares dates as text
    with their offset: ask in local time (how GoWA writes them) and then in UTC.
    """
    chat = row["chatjid"]
    digits = wa.phone_for_jid(chat)
    forms = [*wa.jids_for_phone(digits), chat] if digits else [chat]
    forms = sorted(dict.fromkeys(forms), key=lambda j: j.endswith("@lid"))
    at = float(row["d"]) + APPLE_EPOCH_OFFSET
    local = datetime.fromtimestamp(at).astimezone().utcoffset()
    offsets = [local] if not local else [local, None]
    for form in forms:
        for offset in offsets:
            res = client.results("GET", f"/chat/{quote(form, safe='@.')}/messages", query={
                "start_time": _rfc3339(at - LOOKUP_SLACK, offset), "end_time": _rfc3339(at + LOOKUP_SLACK, offset),
                "limit": LOOKUP_LIMIT}) or {}
            for item in res.get("data") or []:
                if item.get("id") == row["stanza"]:
                    return form, {"sender": item.get("sender_jid") or "", "from_me": bool(item.get("is_from_me"))}
    return None


def _rfc3339(ts: float, offset) -> str:
    return datetime.fromtimestamp(ts, tz=timezone(offset or timedelta(0))).isoformat(timespec="seconds")


def _reaction_address(client: comp.GowaClient, wa: WhatsApp, row) -> str:
    """The `phone` that makes GoWA build the right key, or MessageNotInCompanion."""
    if row["me"]:
        # Not in GoWA's database, or there as the owner's: "from me" either way, which is right.
        return row["chatjid"]
    found = _companion_copy(client, wa, row)
    if found is None:
        raise MessageNotInCompanion(
            "The companion does not have this message (it only has what arrived after pairing, plus some recent "
            "history). GoWA would treat it as written by you and the reaction would be lost without an error. "
            "Nothing was sent: react on the phone or in WhatsApp on the Mac.")
    form, copy = found
    if copy["from_me"] or not copy["sender"] or copy["sender"].endswith("@g.us"):
        raise MessageNotInCompanion(
            "The companion's copy of this message does not say who wrote it, so the reaction could be lost without "
            "an error. Nothing was sent.")
    return form


def react(
    wa: WhatsApp,
    to: str,
    message: str | int,
    emoji: str | None = None,
    remove: bool = False,
    confirm: bool = False,
    env: Mapping[str, str] | None = None,
    client_factory: ClientFactory | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
) -> dict:
    env = os.environ if env is None else env
    client_factory = client_factory or (lambda: comp.default_client(env))
    if remove and emoji:
        raise InvalidArgument("use an emoji or remove, not both")
    emoji = "" if remove else validate_emoji(emoji)
    target, _chat = _target_chat(wa, to)
    row = wa.find_message(message)
    if row["chatjid"] not in target["candidates"]:
        raise InvalidArgument(f"message {message} is not from the chat with {to}. Nothing was done.")
    if row["mtype"] in UNREACTABLE_TYPES or not row["stanza"]:
        raise InvalidArgument(f"cannot react to {UNREACTABLE_TYPES.get(row['mtype'], 'a message without a WhatsApp id')}")

    before = wa.own_reaction(row["pk"])
    out: dict = {
        "done": False, "mode": "plan", "op": "unreact" if remove else "react", "via": "companion",
        "to": _shown_target(target, row["chatjid"]),
        "message": {"id": row["pk"], "whatsapp_id": row["stanza"], "from_me": bool(row["me"]),
                    "date": apple_to_iso(row["d"])},
        "emoji": emoji or None,
        "current_reaction": before["emoji"] if before else None,
        "allowed_by_env": send_allowed(env),
    }
    if not confirm:
        client = client_factory()
        if not comp.is_connected(client):
            out["via_note"] = "the companion is not connected right now; reacting will fail"
        else:
            try:
                _reaction_address(client, wa, row)
                out["companion_ready"] = True
            except MessageNotInCompanion as exc:
                out.update(companion_ready=False, via_note=exc.message)
        out["rate"] = comp.check_rate(env, clock())
        out["hint"] = ("Nothing was sent, and the other person is notified of a reaction. To run it: confirm=true "
                       "(CLI: --confirm) with WA_ALLOW_SEND=1.")
        return out
    if not send_allowed(env):
        raise SendRefused("Reaction refused: set WA_ALLOW_SEND=1 in the process environment.", plan=out)

    client = _connected(client_factory)
    address = _reaction_address(client, wa, row)
    stamp = clock()
    usage = comp.reserve_send(env, stamp)
    try:
        res = client.results("POST", f"/message/{quote(row['stanza'], safe='')}/reaction",
                             body={"phone": address, "emoji": emoji}, timeout=60) or {}
    except comp.CompanionUnavailable as exc:
        raise comp.CompanionUnavailable(
            "GoWA did not answer. The reaction MAY have gone out: check the phone before retrying.",
            possibly_sent=True, **exc.details) from None
    except WAError as exc:
        if exc.details.get("http_status") == 504:  # GoWA gave up waiting for WhatsApp: it may have gone out
            exc.details["possibly_sent"] = True
        else:
            comp.release_send(env, stamp)
        raise
    out.update(done=True, mode="executed", rate=usage,
               confirmation={"message_id": res.get("message_id"), "by": "gowa", "jid": address})

    def seen() -> bool:
        now = wa.own_reaction(row["pk"])
        return now != before and _same_emoji(now["emoji"] if now else "", emoji)

    out["verified"] = _poll(seen, sleep, clock)
    if not out["verified"]:
        out["reason"] = "not_seen_in_db"
        out["note"] = (f"GoWA accepted it, but WhatsApp on this Mac did not show the change within "
                       f"{int(VERIFY_TIMEOUT)} s. Check the phone and do not repeat it blindly.")
        if address.endswith("@lid"):
            out["note"] += (" The companion has this chat only under its @lid: if it has since learned the phone "
                            "number, the reaction may be lost.")
    return out


# ------------------------------------------------------------ mark as read


def mark_read(
    wa: WhatsApp,
    to: str,
    confirm: bool = False,
    env: Mapping[str, str] | None = None,
    client_factory: ClientFactory | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
) -> dict:
    env = os.environ if env is None else env
    client_factory = client_factory or (lambda: comp.default_client(env))
    target, chat = _target_chat(wa, to)
    jid, unread = chat["jid"], chat["unread"]
    # A negative counter is a chat marked as unread by hand: no message to acknowledge.
    messages = wa.last_received(chat["pk"], unread) if unread > 0 else []
    receipts = messages[:MAX_READ_RECEIPTS]
    out: dict = {
        "done": False, "mode": "plan", "op": "mark_read", "via": "companion",
        "to": _shown_target(target, jid),
        "unread": max(unread, 0), "marked_unread": unread < 0, "receipts_planned": len(receipts),
        "allowed_by_env": actions_allowed(env),
    }
    if confirm and not actions_allowed(env):
        raise ActionRefused("Action refused: set WA_ALLOW_ACTIONS=1 in the process environment.", plan=out)
    if unread == 0:
        out.update(done=confirm, already=True, note="This chat has no unread messages: nothing to do.")
        if confirm:
            out.update(mode="executed", verified=True)
        return out
    if not confirm:
        out["hint"] = ("Nothing was done. It sends read receipts to the people who wrote (if the account has them on) "
                       "and marks the whole chat as read. To run it: confirm=true (CLI: --confirm) with "
                       "WA_ALLOW_ACTIONS=1.")
        return out

    client = _connected(client_factory)
    sent = missing = 0
    try:
        for m in reversed(receipts):  # oldest first
            try:
                client.results("POST", f"/message/{quote(m['stanza'], safe='')}/read", body={"phone": jid})
                sent += 1
            except comp.CompanionFailed as exc:
                if "not found for current device" not in exc.message:
                    raise
                missing += 1  # a group message GoWA does not have: the chat mark below still covers it
        res = client.results("POST", f"/chat/{quote(jid, safe='@.')}/read", body={"read": True}) or {}
    except (comp.CompanionFailed, comp.CompanionUnavailable) as exc:
        exc.details.update(receipts_sent=sent, chat_marked=False)
        if isinstance(exc, comp.CompanionUnavailable):
            exc.details["possibly_done"] = True
        raise
    out.update(done=True, mode="executed",
               receipts={"sent": sent, "not_in_companion": missing, "not_sent": max(unread, 0) - sent - missing},
               confirmation={"by": "gowa_app_state", "jid": jid, "gowa": res})

    def seen() -> bool:
        state = wa.chat_state([jid], with_hidden=True)
        return bool(state) and state["unread"] == 0

    out["verified"] = _poll(seen, sleep, clock)
    if not out["verified"]:
        out["reason"] = "not_seen_in_db"
        out["note"] = (f"GoWA accepted it, but the unread counter on this Mac did not reach zero within "
                       f"{int(VERIFY_TIMEOUT)} s. Check the phone before retrying.")
    return out


__all__ = ["react", "mark_read", "validate_emoji", "MessageNotInCompanion"]
