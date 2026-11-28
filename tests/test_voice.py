"""Voice agent. Everything is simulated: WhatsApp, CoreAudio, WebSocket and OpenAI."""

import asyncio
import base64
import json
import subprocess

import pytest

from conftest import BRUNO_PHONE
from fake_whatsapp import FakeClock, FakeWhatsApp, make_ui
from wa import cli, mcp_server, voice
from wa import coreaudio as voice_coreaudio
from wa.db import ActionRefused, InvalidArgument, MissingDependency
from wa.voice import VoiceDeps, VoiceSession

SECRET = "sk-test-NOT-A-REAL-KEY"
CALLS = {"WA_ALLOW_CALLS": "1"}
PHONES = {BRUNO_PHONE: 2}
DEVICES = [
    {"index": 0, "name": "MacBook Pro Microphone", "max_input_channels": 1, "max_output_channels": 0},
    {"index": 1, "name": "MacBook Pro Speakers", "max_input_channels": 0, "max_output_channels": 2},
    {"index": 2, "name": "BlackHole 2ch", "max_input_channels": 2, "max_output_channels": 2},
    {"index": 3, "name": "BlackHole 16ch", "max_input_channels": 16, "max_output_channels": 16},
]


def ev(t, **kw):
    return json.dumps({"type": t, **kw})


HAPPY = [
    ev("session.updated"),
    ev("input_audio_buffer.speech_started"),
    ev("conversation.item.input_audio_transcription.completed", transcript="Hello?"),
    ev("response.output_audio.delta", delta=base64.b64encode(b"\x01\x00" * 240).decode()),
    ev("response.output_audio_transcript.done", transcript="Hi, this is Ana's assistant."),
    ev("response.audio.delta", delta=base64.b64encode(b"\x02\x00" * 240).decode()),  # old (beta) event name
    ev("response.function_call_arguments.done", name="end_call", call_id="c1",
       arguments=json.dumps({"summary": "Confirmed the meeting at 3pm.", "goal_met": True})),
]


class FakeWS:
    def __init__(self, events, hang=False):
        self.events = list(events)
        self.sent: list[dict] = []
        self.hang = hang
        self.url = None
        self.key = None

    async def send(self, msg):
        self.sent.append(json.loads(msg))

    async def close(self):
        self._closed = True

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for e in self.events:
            await asyncio.sleep(0)
            yield e
        if self.hang:
            while not getattr(self, "_closed", False):
                await asyncio.sleep(0.01)


class FakeBridge(voice.AudioBridge):
    def __init__(self, **kw):
        self.kw = kw
        self.played = b""
        self.cleared = 0
        self.stopped = False

    def start(self, on_input):
        on_input(b"\x05\x00" * 480)

    def play(self, pcm):
        self.played += pcm

    def clear(self):
        self.cleared += 1

    def pending_seconds(self):
        return 0.0

    def stop(self):
        self.stopped = True


class FakeCoreAudio:
    """CoreAudio default devices, in memory."""

    def __init__(self, default_in=10, default_out=11, fail_set=False):
        D = voice_coreaudio.Device  # noqa: N806
        self.list = [
            D(10, "BuiltInMicrophoneDevice", "Microfone (MacBook Pro)", "bltn", True, False),
            D(11, "BuiltInSpeakerDevice", "Alto-falantes (MacBook Pro)", "bltn", False, True),
            D(20, "BlackHole2ch_UID", "BlackHole 2ch", "virt", True, True),
            D(30, "BlackHole16ch_UID", "BlackHole 16ch", "virt", True, True),
        ]
        self.default = {"input": default_in, "output": default_out}
        self.history: list[tuple[str, int]] = []
        self.fail_set = fail_set

    def devices(self):
        return list(self.list)

    def get_default(self, kind):
        return self.default[kind]

    def set_default(self, kind, dev_id):
        if self.fail_set:
            raise voice_coreaudio.CoreAudioError("nope")
        self.history.append((kind, dev_id))
        self.default[kind] = dev_id


class StepClock:
    def __init__(self, step=0.0):
        self.t = 1000.0
        self.step = step

    def __call__(self):
        self.t += self.step
        return self.t


def deps_for(tmp_path, ws, ui=None, devices=DEVICES, key=SECRET, clock=None, bridges=None, audio=None):
    bridges = bridges if bridges is not None else []
    audio = audio if audio is not None else FakeCoreAudio()

    async def connect(url, k):
        ws.url, ws.key = url, k
        return ws

    def make_bridge(**kw):
        b = FakeBridge(**kw)
        bridges.append(b)
        return b

    return VoiceDeps(
        devices=lambda: devices,
        key=lambda env: key,
        list_models=lambda k: ["gpt-4o", "gpt-realtime", "gpt-realtime-mini"],
        make_bridge=make_bridge,
        make_route=lambda: voice.SystemAudioRoute(audio, tmp_path / "audio-route.json"),
        connect=connect,
        ui=ui,
        save_dir=tmp_path / "calls",
        clock=clock or StepClock(),
    )


# ------------------------------------------------------------ pieces


def test_instructions():
    txt = voice.build_instructions("Confirm tomorrow's meeting", 5, owner="Ana")
    assert "Ana's assistant" in txt
    assert "NEVER say you are Ana" in txt and "never imitate their voice" in txt
    neutral = voice.build_instructions("Confirm tomorrow's meeting", 5)
    assert "a virtual assistant" in neutral and "Ana" not in neutral
    assert "Confirm tomorrow's meeting" in txt and "will get back" in txt
    assert "end_call" in txt and "5 minute" in txt
    assert "Start speaking in English" in txt and "switch to their language" in txt
    upd = voice.session_update(txt)
    assert upd["session"]["tools"][0]["name"] == "end_call"
    assert upd["session"]["audio"]["input"]["format"] == {"type": "audio/pcm", "rate": 24000}
    assert "language" not in upd["session"]["audio"]["input"]["transcription"]


def test_instructions_with_fixed_language():
    txt = voice.build_instructions("Confirm the meeting", 5, language="pt-BR")
    assert "Speak only pt-BR" in txt and "Start speaking in English" not in txt
    upd = voice.session_update(txt, language="pt-BR")
    assert upd["session"]["audio"]["input"]["transcription"]["language"] == "pt"


def test_voice_language_from_env():
    assert voice.voice_language({"WA_VOICE_LANGUAGE": " pt-BR "}) == "pt-BR"
    assert voice.voice_language({}) is None


def test_owner_name_from_env():
    assert voice.owner_name({"WA_OWNER_NAME": "  Ana  "}) == "Ana"
    assert voice.owner_name({"WA_OWNER_NAME": ""}) is None
    assert voice.owner_name({}) is None


def test_choose_model():
    lm = lambda k: ["gpt-realtime", "gpt-4o"]  # noqa: E731
    assert voice.choose_model({"WA_REALTIME_MODEL": "x-model"}, SECRET, lm)["model"] == "x-model"
    assert voice.choose_model({}, SECRET, lm) == {"model": "gpt-realtime", "source": "/v1/models"}
    other = voice.choose_model({}, SECRET, lambda k: ["gpt-4o-realtime-preview-2025-06-03", "gpt-realtime-2026-01-01", "gpt-realtime-mini"])
    assert other["model"] == "gpt-realtime-2026-01-01"
    assert voice.choose_model({}, None, lm)["model"] == "gpt-realtime"

    def boom(k):
        raise OSError("rede")

    assert voice.choose_model({}, SECRET, boom)["model"] == "gpt-realtime"


def test_get_api_key_sources():
    assert voice.get_api_key({"OPENAI_API_KEY": SECRET}) == SECRET
    calls = []

    def runner(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=SECRET + "\n", stderr="")

    assert voice.get_api_key({}, runner) == SECRET
    assert calls[0] == ["security", "find-generic-password", "-s", "wa-mac-openai", "-w"]
    none = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 44, stdout="", stderr="not found")  # noqa: E731
    assert voice.get_api_key({}, none) is None


def test_check_blackhole():
    assert voice.check_blackhole(DEVICES) == {"input": 2, "output": 3}
    with pytest.raises(MissingDependency) as exc:
        voice.check_blackhole(DEVICES[:3])
    assert "scripts/build-wa-cables.sh" in exc.value.message
    assert exc.value.details["missing"] == ["BlackHole 16ch"]


def test_resample():
    import numpy as np

    pcm = (np.sin(np.arange(4800) / 10) * 10000).astype("<i2").tobytes()
    out = voice.resample_pcm16(pcm, 48000, 24000)
    assert len(out) == len(pcm) // 2
    assert voice.resample_pcm16(pcm, 24000, 24000) == pcm
    assert voice.to_mono_pcm16(np.zeros((10, 2), dtype=np.float32), 2) == b"\x00\x00" * 10


# ------------------------------------------------------------ session


def test_session_happy_path():
    ws = FakeWS(HAPPY)
    bridge = FakeBridge()

    async def connect(url, key):
        ws.url, ws.key = url, key
        return ws

    s = VoiceSession("Confirm the meeting", 5, "gpt-realtime", SECRET, bridge, connect=connect, clock=StepClock())
    res = asyncio.run(s.run())
    assert ws.url.endswith("model=gpt-realtime") and ws.key == SECRET
    assert ws.sent[0]["type"] == "session.update"
    assert any(m["type"] == "input_audio_buffer.append" for m in ws.sent)
    out = [m for m in ws.sent if m["type"] == "conversation.item.create"]
    assert out[-1]["item"] == {"type": "function_call_output", "call_id": "c1", "output": "ok"}
    assert bridge.played == b"\x01\x00" * 240 + b"\x02\x00" * 240 and bridge.cleared == 1 and bridge.stopped
    assert res["ended_by"] == "agent"
    assert res["outcome"] == {"summary": "Confirmed the meeting at 3pm.", "goal_met": True}
    assert [t["role"] for t in res["transcript"]] == ["person", "assistant"]


def test_session_max_minutes():
    ws = FakeWS([ev("session.updated")], hang=True)
    bridge = FakeBridge()

    async def connect(url, key):
        return ws

    s = VoiceSession("x", 1, "m", SECRET, bridge, connect=connect, clock=StepClock(step=5))
    res = asyncio.run(s.run())
    assert res["ended_by"] == "max_minutes"
    wrap = [m for m in ws.sent if m["type"] == "conversation.item.create" and m["item"].get("role") == "system"]
    assert wrap and "say goodbye" in wrap[0]["item"]["content"][0]["text"]
    assert any(m["type"] == "response.create" for m in ws.sent)


def test_session_closed_by_server():
    ws = FakeWS([ev("error", error={"message": "failed"})])

    async def connect(url, key):
        return ws

    res = asyncio.run(VoiceSession("x", 1, "m", SECRET, FakeBridge(), connect=connect, clock=StepClock()).run())
    assert res["ended_by"] == "connection_closed" and res["errors"] == ["failed"]


# ------------------------------------------------------------ orchestration


def test_voice_call_plan_and_locks(wa, tmp_path):
    ws = FakeWS(HAPPY)
    d = deps_for(tmp_path, ws)
    out = voice.voice_call(wa, "bruno", "Confirmar", env=CALLS, deps=d)
    assert out["mode"] == "plan" and ws.sent == []
    with pytest.raises(ActionRefused):
        voice.voice_call(wa, "bruno", "Confirmar", confirm=True, env={}, deps=d)
    with pytest.raises(InvalidArgument):
        voice.voice_call(wa, "bruno", "", env=CALLS, deps=d)
    with pytest.raises(InvalidArgument):
        voice.voice_call(wa, "bruno", "x", max_minutes=120, env=CALLS, deps=d)


def test_voice_call_requires_blackhole_and_key_before_calling(wa, data_dir, tmp_path):
    fake = FakeWhatsApp(data_dir / "ChatStorage.sqlite", PHONES)
    ui = make_ui(fake, FakeClock())
    with pytest.raises(MissingDependency):
        voice.voice_call(wa, "bruno", "x", confirm=True, env=CALLS, deps=deps_for(tmp_path, FakeWS([]), ui=ui, devices=DEVICES[:2]))
    with pytest.raises(MissingDependency) as exc:
        voice.voice_call(wa, "bruno", "x", confirm=True, env=CALLS, deps=deps_for(tmp_path, FakeWS([]), ui=ui, key=None))
    assert "wa-mac-openai" in exc.value.message
    assert fake.calls == []


def test_voice_call_full_flow(wa, data_dir, tmp_path):
    fake = FakeWhatsApp(data_dir / "ChatStorage.sqlite", PHONES)
    ui = make_ui(fake, FakeClock())
    ws = FakeWS(HAPPY)
    bridges = []
    out = voice.voice_call(wa, "bruno", "Confirm the meeting", 2, monitor=True, confirm=True, env=CALLS,
                           deps=deps_for(tmp_path, ws, ui=ui, bridges=bridges))
    assert out["called"] is True and out["ended_by"] == "agent"
    assert out["summary"] == "Confirmed the meeting at 3pm."
    assert fake.clicked == ["Ligação de voz", "BlackHole 16ch", "BlackHole 2ch", "Encerrar ligação"]
    assert fake.mic == "BlackHole 16ch" and fake.out == "BlackHole 2ch" and not fake.in_call
    assert bridges[0].kw == {"input_device": 2, "output_device": 3, "monitor": True}
    assert out["hangup"]["done"] is True
    saved = json.loads(open(out["record_path"]).read())
    assert saved["goal"] == "Confirm the meeting" and len(saved["transcript"]) == 2
    assert SECRET not in open(out["record_path"]).read()
    assert SECRET not in json.dumps(out)


def test_voice_call_session_error_still_hangs_up(wa, data_dir, tmp_path):
    fake = FakeWhatsApp(data_dir / "ChatStorage.sqlite", PHONES)
    ui = make_ui(fake, FakeClock())
    d = deps_for(tmp_path, FakeWS([]), ui=ui)

    async def broken(url, key):
        raise OSError("no network")

    d.connect = broken
    out = voice.voice_call(wa, "bruno", "x", confirm=True, env=CALLS, deps=d)
    assert out["error"]["error"] == "voice_session_failed"
    assert fake.clicked[-1] == "Encerrar ligação" and not fake.in_call


def test_voice_call_not_started(wa, data_dir, tmp_path):
    fake = FakeWhatsApp(data_dir / "ChatStorage.sqlite", PHONES, front="Terminal")
    ui = make_ui(fake, FakeClock())
    ws = FakeWS(HAPPY)
    out = voice.voice_call(wa, "bruno", "x", confirm=True, env=CALLS, deps=deps_for(tmp_path, ws, ui=ui))
    assert out["called"] is False and out["ended_by"] == "call_not_started"
    assert fake.clicked == [] and ws.sent == []


def test_voice_test_mode(tmp_path):
    ws = FakeWS(HAPPY)
    bridges = []
    out = voice.voice_test("Practice", 1, env={}, deps=deps_for(tmp_path, ws, bridges=bridges))
    assert out["mode"] == "test" and out["ended_by"] == "agent"
    assert bridges[0].kw == {"input_device": None, "output_device": None, "monitor": False}


# ------------------------------------------------------------ CLI and MCP


def test_cli_and_mcp_voice(data_dir, tmp_path, capsys, monkeypatch):
    fake = FakeWhatsApp(data_dir / "ChatStorage.sqlite", PHONES)
    ui = make_ui(fake, FakeClock())
    monkeypatch.setattr(cli, "_voice_deps", lambda: deps_for(tmp_path, FakeWS(HAPPY), ui=ui))
    monkeypatch.setattr(mcp_server, "_voice_deps", lambda: deps_for(tmp_path, FakeWS(HAPPY), ui=ui))
    rc = cli.run(["voice-call", "--to", "bruno", "--goal", "x"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["mode"] == "plan"
    rc = cli.run(["voice-call", "--to", "bruno", "--goal", "x", "--confirm"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 1 and out["error"] == "action_refused"
    assert asyncio.run(mcp_server.wa_voice_call("bruno", "x", confirm=True))["error"] == "action_refused"
    monkeypatch.setenv("WA_ALLOW_CALLS", "1")
    res = asyncio.run(mcp_server.wa_voice_call("bruno", "x", max_minutes=1, confirm=True))  # inside a running loop
    assert res["called"] is True and res["summary"]
    assert fake.clicked[0] == "Ligação de voz"


# ------------------------------------------------------------ macOS default devices

# What the real app showed with the macOS defaults on BlackHole: it skips `virt` devices
# and its "system setting" resolves to a device it lists.
IGNORED_MIC = ["Usar a configuração do sistema (Microfone (MacBook Pro))", "Microfone (MacBook Pro)"]
IGNORED_OUT = ["Usar a configuração do sistema (Alto-falantes (MacBook Pro))", "Alto-falantes (MacBook Pro)"]
# If WhatsApp followed the macOS default, the system item would name the cable.
SYSTEM_MIC = "Usar a configuração do sistema (BlackHole 16ch)"
SYSTEM_OUT = "Usar a configuração do sistema (BlackHole 2ch)"
HIDDEN_MIC = [SYSTEM_MIC, "Microfone (MacBook Pro)"]
HIDDEN_OUT = [SYSTEM_OUT, "Alto-falantes (MacBook Pro)"]


def test_route_switch_and_restore(tmp_path):
    audio = FakeCoreAudio()
    route = voice.SystemAudioRoute(audio, tmp_path / "route.json")
    changes = route.switch(voice.DEV_OUT, voice.DEV_IN)
    assert changes == {"input": {"from": "Microfone (MacBook Pro)", "to": "BlackHole 16ch"},
                       "output": {"from": "Alto-falantes (MacBook Pro)", "to": "BlackHole 2ch"}}
    assert audio.default == {"input": 30, "output": 20}
    saved = json.loads((tmp_path / "route.json").read_text())
    assert saved["input"]["uid"] == "BuiltInMicrophoneDevice" and saved["output"]["set_uid"] == "BlackHole2ch_UID"
    assert route.restore() == {"input": {"restored": True, "to": "Microfone (MacBook Pro)"},
                               "output": {"restored": True, "to": "Alto-falantes (MacBook Pro)"}}
    assert audio.default == {"input": 10, "output": 11}
    assert not (tmp_path / "route.json").exists()
    assert route.restore() == {}  # idempotent


def test_route_already_on_blackhole_changes_nothing(tmp_path):
    audio = FakeCoreAudio(default_in=30, default_out=20)
    route = voice.SystemAudioRoute(audio, tmp_path / "route.json")
    route.switch(voice.DEV_OUT, voice.DEV_IN)
    assert audio.history == [] and route.restore() == {} and audio.default == {"input": 30, "output": 20}


def test_route_keeps_a_device_picked_during_the_call(tmp_path):
    audio = FakeCoreAudio()
    route = voice.SystemAudioRoute(audio, tmp_path / "route.json")
    route.switch(voice.DEV_OUT, voice.DEV_IN)
    audio.default["output"] = 11  # the person picked the speakers again by hand
    audio.default["input"] = 20
    out = route.restore()
    assert out["input"] == {"restored": False, "reason": "changed_meanwhile", "current": "BlackHole 2ch"}
    assert out["output"]["restored"] is False and audio.default == {"input": 20, "output": 11}


def test_route_restore_errors_do_not_raise(tmp_path):
    audio = FakeCoreAudio()
    route = voice.SystemAudioRoute(audio, tmp_path / "route.json")
    route.switch(voice.DEV_OUT, voice.DEV_IN)
    audio.fail_set = True
    out = route.restore()
    assert out["input"]["restored"] is False and "CoreAudioError" in out["input"]["reason"]


def test_route_missing_device(tmp_path):
    audio = FakeCoreAudio()
    audio.list = audio.list[:3]  # no BlackHole 16ch
    with pytest.raises(MissingDependency):
        voice.SystemAudioRoute(audio, tmp_path / "route.json").switch(voice.DEV_OUT, voice.DEV_IN)
    assert audio.history == []


def test_route_recovers_after_a_crash(tmp_path):
    audio = FakeCoreAudio()
    voice.SystemAudioRoute(audio, tmp_path / "route.json").switch(voice.DEV_OUT, voice.DEV_IN)  # process "dies" here
    assert audio.default == {"input": 30, "output": 20}
    again = voice.SystemAudioRoute(audio, tmp_path / "route.json")
    assert again.recover()["input"] == {"restored": True, "to": "Microfone (MacBook Pro)"}
    assert audio.default == {"input": 10, "output": 11} and not (tmp_path / "route.json").exists()
    assert again.recover() is None


def test_voice_call_hidden_blackhole_uses_system_setting(wa, data_dir, tmp_path):
    fake = FakeWhatsApp(data_dir / "ChatStorage.sqlite", PHONES, devices_mic=HIDDEN_MIC, devices_out=HIDDEN_OUT)
    ui = make_ui(fake, FakeClock())
    audio = FakeCoreAudio()
    seen = {}
    d = deps_for(tmp_path, FakeWS(HAPPY), ui=ui, audio=audio)
    inner = d.make_bridge

    def make_bridge(**kw):
        seen["defaults_during_call"] = dict(audio.default)
        seen["in_call"] = fake.in_call
        return inner(**kw)

    d.make_bridge = make_bridge
    out = voice.voice_call(wa, "bruno", "Confirm", confirm=True, env=CALLS, deps=d)
    assert out["ended_by"] == "agent" and out["called"] is True
    assert fake.clicked == ["Ligação de voz", SYSTEM_MIC, SYSTEM_OUT, "Encerrar ligação"]
    assert out["devices"] == {"microphone": SYSTEM_MIC, "speaker": SYSTEM_OUT}
    assert seen == {"defaults_during_call": {"input": 30, "output": 20}, "in_call": True}
    # switched before the call, back afterwards
    assert audio.history == [("input", 30), ("output", 20), ("input", 10), ("output", 11)]
    assert audio.default == {"input": 10, "output": 11}
    assert out["system_audio"]["input"] == {"from": "Microfone (MacBook Pro)", "to": "BlackHole 16ch"}
    assert out["audio_restored"]["output"] == {"restored": True, "to": "Alto-falantes (MacBook Pro)"}
    saved = json.loads(open(out["record_path"]).read())
    assert saved["audio_restored"]["input"]["restored"] is True


def test_voice_call_direct_menu_pick_still_restores(wa, data_dir, tmp_path):
    fake = FakeWhatsApp(data_dir / "ChatStorage.sqlite", PHONES)  # BlackHole listed in the menu
    ui = make_ui(fake, FakeClock())
    audio = FakeCoreAudio()
    out = voice.voice_call(wa, "bruno", "Confirm", confirm=True, env=CALLS, deps=deps_for(tmp_path, FakeWS(HAPPY), ui=ui, audio=audio))
    assert out["devices"] == {"microphone": "BlackHole 16ch", "speaker": "BlackHole 2ch"}
    assert audio.default == {"input": 10, "output": 11}


def test_voice_call_restores_on_session_error_and_ctrl_c(wa, data_dir, tmp_path):
    for exc in (OSError("no network"), KeyboardInterrupt()):
        fake = FakeWhatsApp(data_dir / "ChatStorage.sqlite", PHONES, devices_mic=HIDDEN_MIC, devices_out=HIDDEN_OUT)
        ui = make_ui(fake, FakeClock())
        audio = FakeCoreAudio()
        d = deps_for(tmp_path, FakeWS([]), ui=ui, audio=audio)

        async def broken(url, key, exc=exc):
            raise exc

        d.connect = broken
        out = voice.voice_call(wa, "bruno", "x", confirm=True, env=CALLS, deps=d)
        assert out["ended_by"] == ("error" if isinstance(exc, OSError) else "interrupted")
        assert fake.clicked[-1] == "Encerrar ligação" and not fake.in_call
        assert audio.default == {"input": 10, "output": 11}
        assert not (tmp_path / "audio-route.json").exists()


def test_voice_call_restores_when_call_does_not_start(wa, data_dir, tmp_path):
    fake = FakeWhatsApp(data_dir / "ChatStorage.sqlite", PHONES, front="Terminal")
    audio = FakeCoreAudio()
    out = voice.voice_call(wa, "bruno", "x", confirm=True, env=CALLS,
                           deps=deps_for(tmp_path, FakeWS(HAPPY), ui=make_ui(fake, FakeClock()), audio=audio))
    assert out["ended_by"] == "call_not_started"
    assert audio.default == {"input": 10, "output": 11}


def test_voice_call_without_system_item_reports_devices(wa, data_dir, tmp_path):
    fake = FakeWhatsApp(data_dir / "ChatStorage.sqlite", PHONES, devices_mic=["Microfone (MacBook Pro)"],
                        devices_out=HIDDEN_OUT)
    audio = FakeCoreAudio()
    out = voice.voice_call(wa, "bruno", "x", confirm=True, env=CALLS,
                           deps=deps_for(tmp_path, FakeWS(HAPPY), ui=make_ui(fake, FakeClock()), audio=audio))
    assert out["error"]["error"] == "action_failed" and out["error"]["devices"] == ["Microfone (MacBook Pro)"]
    assert fake.clicked[-1] == "Encerrar ligação" and audio.default == {"input": 10, "output": 11}


def test_voice_call_monitor_goes_to_previous_speaker(wa, data_dir, tmp_path):
    fake = FakeWhatsApp(data_dir / "ChatStorage.sqlite", PHONES, devices_mic=HIDDEN_MIC, devices_out=HIDDEN_OUT)
    devices = DEVICES + [{"index": 4, "name": "Alto-falantes (MacBook Pro)", "max_input_channels": 0, "max_output_channels": 2}]
    bridges = []
    voice.voice_call(wa, "bruno", "x", monitor=True, confirm=True, env=CALLS,
                     deps=deps_for(tmp_path, FakeWS(HAPPY), ui=make_ui(fake, FakeClock()), devices=devices, bridges=bridges))
    assert bridges[0].kw == {"input_device": 2, "output_device": 3, "monitor": True, "monitor_device": 4}


def test_recovers_leftover_route_before_calling(wa, data_dir, tmp_path):
    audio = FakeCoreAudio()
    voice.SystemAudioRoute(audio, tmp_path / "audio-route.json").switch(voice.DEV_OUT, voice.DEV_IN)
    fake = FakeWhatsApp(data_dir / "ChatStorage.sqlite", PHONES, devices_mic=HIDDEN_MIC, devices_out=HIDDEN_OUT)
    out = voice.voice_call(wa, "bruno", "x", confirm=True, env=CALLS,
                           deps=deps_for(tmp_path, FakeWS(HAPPY), ui=make_ui(fake, FakeClock()), audio=audio))
    assert out["recovered_audio_route"]["input"]["restored"] is True
    assert out["system_audio"]["input"]["from"] == "Microfone (MacBook Pro)"
    assert audio.default == {"input": 10, "output": 11}


@pytest.mark.skipif(__import__("sys").platform != "darwin", reason="CoreAudio exists only on macOS")
def test_coreaudio_reads_defaults_without_changing_them():
    ca = voice_coreaudio.CoreAudio()
    devs = ca.devices()
    ids = {d.id for d in devs}
    for kind in ("input", "output"):
        cur = ca.get_default(kind)
        assert cur in ids or not devs


def test_voice_call_hangs_up_when_whatsapp_ignores_the_cables(wa, data_dir, tmp_path):
    fake = FakeWhatsApp(data_dir / "ChatStorage.sqlite", PHONES, devices_mic=IGNORED_MIC, devices_out=IGNORED_OUT)
    audio = FakeCoreAudio()
    ws = FakeWS(HAPPY)
    out = voice.voice_call(wa, "bruno", "x", confirm=True, env=CALLS,
                           deps=deps_for(tmp_path, ws, ui=make_ui(fake, FakeClock()), audio=audio))
    assert out["error"]["error"] == "action_failed"
    assert out["error"]["reason"] == "whatsapp_ignores_virtual_devices"
    assert "Microfone (MacBook Pro)" in out["error"]["message"]
    assert ws.sent == []  # the Realtime session never started
    assert fake.clicked[-1] == "Encerrar ligação" and not fake.in_call
    assert audio.default == {"input": 10, "output": 11}


def test_route_check_can_be_skipped(wa, data_dir, tmp_path):
    fake = FakeWhatsApp(data_dir / "ChatStorage.sqlite", PHONES, devices_mic=IGNORED_MIC, devices_out=IGNORED_OUT)
    out = voice.voice_call(wa, "bruno", "x", confirm=True, env={**CALLS, "WA_VOICE_SKIP_ROUTE_CHECK": "1"},
                           deps=deps_for(tmp_path, FakeWS(HAPPY), ui=make_ui(fake, FakeClock())))
    assert out["ended_by"] == "agent" and "error" not in out


def test_check_call_route():
    voice.check_call_route({"microphone": "BlackHole 16ch", "speaker": SYSTEM_OUT}, "BlackHole 2ch", "BlackHole 16ch")
    with pytest.raises(voice.ActionFailed) as exc:
        voice.check_call_route({"microphone": IGNORED_MIC[0], "speaker": "BlackHole 2ch"}, "BlackHole 2ch", "BlackHole 16ch")
    assert list(exc.value.details["devices"]) == ["microphone", "speaker"] and "speaker =" not in exc.value.message


def test_cable_names_from_env(wa, data_dir, tmp_path):
    assert voice.cable_names({}) == ("BlackHole 2ch", "BlackHole 16ch")
    env = {"WA_VOICE_CABLE_IN": "WA Listen", "WA_VOICE_CABLE_OUT": "WA Speak"}
    assert voice.cable_names(env) == ("WA Listen", "WA Speak")
    plan = voice.voice_call(wa, "bruno", "x", env=env, deps=deps_for(tmp_path, FakeWS([])))
    assert any("Microphone = WA Speak, Speaker = WA Listen" in step for step in plan["plan"])


def test_session_ends_when_the_call_drops(monkeypatch):
    monkeypatch.setattr(voice, "CALL_POLL_SECONDS", 0.01)
    ws = FakeWS([ev("session.updated")], hang=True)
    checks = []

    def alive():
        checks.append(1)
        return len(checks) < 3  # up, up, then gone

    async def connect(url, key):
        return ws

    res = asyncio.run(VoiceSession("x", 3, "m", SECRET, FakeBridge(), connect=connect, clock=StepClock(),
                                   call_alive=alive).run())
    assert res["ended_by"] == "call_ended" and len(checks) == 4  # two misses in a row


def test_session_call_check_errors_do_not_end_the_call(monkeypatch):
    monkeypatch.setattr(voice, "CALL_POLL_SECONDS", 0.01)
    ws = FakeWS([ev("session.updated")] * 3 + [ev("response.function_call_arguments.done", name="end_call",
                                                  call_id="c", arguments="{}")])

    def boom():
        raise OSError("osascript")

    async def connect(url, key):
        await asyncio.sleep(0.05)
        return ws

    res = asyncio.run(VoiceSession("x", 3, "m", SECRET, FakeBridge(), connect=connect, clock=StepClock(),
                                   call_alive=boom).run())
    assert res["ended_by"] == "agent"


def test_session_diagnostics():
    import numpy as np

    loud = (np.sin(np.arange(24000) / 5) * 8000).astype("<i2").tobytes()

    class LevelBridge(FakeBridge):
        def start(self, on_input):
            on_input(loud)
            on_input(b"\x00\x00" * 480)

        def describe(self):
            return {"input_rate": 48000, "input_channels": 2}

    events = [
        ev("session.updated", session={"audio": {"input": {"turn_detection": {"type": "server_vad"},
                                                          "transcription": {"model": "gpt-4o-mini-transcribe"}}}}),
        ev("input_audio_buffer.speech_started"),
        ev("input_audio_buffer.speech_stopped"),
        ev("conversation.item.input_audio_transcription.failed", error={"message": "audio unreadable"}),
    ]
    ws = FakeWS(events)

    async def connect(url, key):
        return ws

    res = asyncio.run(VoiceSession("x", 1, "m", SECRET, LevelBridge(), connect=connect, clock=StepClock()).run())
    d = res["diagnostics"]
    assert -16 < d["input_rms_dbfs"][0] < -10 and d["input_peak_dbfs"][0] > -13
    assert d["seconds_above_minus50_dbfs"] == 1 and d["input_seconds"] == 1.0
    assert [v["event"] for v in d["vad"]] == ["speech_started", "speech_stopped"]
    assert d["events"]["input_audio_buffer.speech_started"] == 1
    assert d["session"]["turn_detection"] == {"type": "server_vad"}
    assert d["audio"] == {"input_rate": 48000, "input_channels": 2}
    assert res["errors"] == ["input transcription: audio unreadable"]


def test_input_meter_marks_seconds_without_audio():
    m = voice.InputMeter()
    m.add(0.2, b"\x00\x00" * 10)
    m.add(2.5, (b"\x00\x40") * 10)
    out = m.summary()
    assert out["input_rms_dbfs"] == [voice.SILENCE_DBFS, None, -6.0]
    assert voice.InputMeter().summary()["input_rms_dbfs"] == []


def test_to_mono_int16_stereo_is_averaged():
    import numpy as np

    frames = np.array([[1000, 3000], [-2000, -2000]], dtype=np.int16)
    assert np.frombuffer(voice.to_mono_pcm16(frames, 2), dtype="<i2").tolist() == [2000, -2000]


def test_voice_call_result_summarizes_input_audio(wa, data_dir, tmp_path):
    fake = FakeWhatsApp(data_dir / "ChatStorage.sqlite", PHONES)
    out = voice.voice_call(wa, "bruno", "x", confirm=True, env=CALLS,
                           deps=deps_for(tmp_path, FakeWS(HAPPY), ui=make_ui(fake, FakeClock())))
    assert out["input_audio"]["speech_started"] == 1 and out["input_audio"]["seconds"] == 0.0
    saved = json.loads(open(out["record_path"]).read())
    assert "input_rms_dbfs" in saved["diagnostics"]


WA_DEVICES = DEVICES + [
    {"index": 5, "name": "WA-Listen 2ch", "max_input_channels": 2, "max_output_channels": 2},
    {"index": 6, "name": "WA-Speak 2ch", "max_input_channels": 2, "max_output_channels": 2},
]


def test_wa_cables_are_preferred_and_picked_in_the_menu(wa, data_dir, tmp_path):
    assert voice.cable_names({}, WA_DEVICES) == ("WA-Listen", "WA-Speak")
    assert voice.cable_names({"WA_VOICE_CABLE_IN": "BlackHole 2ch", "WA_VOICE_CABLE_OUT": "BlackHole 16ch"},
                             WA_DEVICES) == ("BlackHole 2ch", "BlackHole 16ch")
    fake = FakeWhatsApp(data_dir / "ChatStorage.sqlite", PHONES,
                        devices_mic=IGNORED_MIC + ["WA-Speak 2ch"], devices_out=IGNORED_OUT + ["WA-Listen 2ch"])
    audio = FakeCoreAudio()
    bridges = []
    out = voice.voice_call(wa, "bruno", "x", confirm=True, env=CALLS,
                           deps=deps_for(tmp_path, FakeWS(HAPPY), ui=make_ui(fake, FakeClock()), devices=WA_DEVICES,
                                         audio=audio, bridges=bridges))
    assert out["ended_by"] == "agent"
    assert out["devices"] == {"microphone": "WA-Speak 2ch", "speaker": "WA-Listen 2ch"}
    assert bridges[0].kw["input_device"] == 5 and bridges[0].kw["output_device"] == 6
    assert audio.history == [] and "system_audio" not in out  # macOS defaults untouched
    plan = voice.voice_call(wa, "bruno", "x", env=CALLS, deps=deps_for(tmp_path, FakeWS([]), devices=WA_DEVICES))
    assert not any("macOS default" in step for step in plan["plan"])


def test_cables_script_is_valid_bash():
    import pathlib

    script = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "build-wa-cables.sh"
    assert subprocess.run(["bash", "-n", str(script)]).returncode == 0
    text = script.read_text()
    assert "kAudioDeviceTransportTypePCI" in text and "WA-Listen" in text and "WA-Speak" in text


@pytest.mark.parametrize("signame", ["SIGTERM", "SIGHUP"])
def test_voice_call_restores_on_sigterm_and_sighup(wa, data_dir, tmp_path, signame):
    import os
    import signal

    sig = getattr(signal, signame)
    before = signal.getsignal(sig)
    fake = FakeWhatsApp(data_dir / "ChatStorage.sqlite", PHONES, devices_mic=HIDDEN_MIC, devices_out=HIDDEN_OUT)
    audio = FakeCoreAudio()
    d = deps_for(tmp_path, FakeWS([]), ui=make_ui(fake, FakeClock()), audio=audio)

    async def killed(url, key):
        os.kill(os.getpid(), sig)  # e.g. the bot or the terminal ends the process
        await asyncio.sleep(1)
        raise AssertionError("the signal should have interrupted the session")

    d.connect = killed
    out = voice.voice_call(wa, "bruno", "x", confirm=True, env=CALLS, deps=d)
    assert out["ended_by"] == "interrupted"
    saved = json.loads(open(out["record_path"]).read())
    assert saved["signal"] == signame
    assert fake.clicked[-1] == "Encerrar ligação" and not fake.in_call
    assert audio.default == {"input": 10, "output": 11}
    assert signal.getsignal(sig) == before  # handler put back
    assert voice._ACTIVE_CALL == {}


def test_abort_active_call_hangs_up_and_restores(data_dir, tmp_path):
    fake = FakeWhatsApp(data_dir / "ChatStorage.sqlite", PHONES)
    fake.in_call = True
    audio = FakeCoreAudio()
    route = voice.SystemAudioRoute(audio, tmp_path / "route.json")
    route.switch(voice.DEV_OUT, voice.DEV_IN)
    voice._ACTIVE_CALL.update(ui=make_ui(fake, FakeClock()), env=CALLS, route=route, call={"started": True})
    try:
        out = voice.abort_active_call(make_route=None)
    finally:
        voice._ACTIVE_CALL.clear()
    assert out["hangup"]["done"] is True and not fake.in_call
    assert out["audio_restored"]["input"]["restored"] is True and audio.default == {"input": 10, "output": 11}


def test_abort_without_a_call_recovers_the_state_file(tmp_path):
    audio = FakeCoreAudio()
    voice.SystemAudioRoute(audio, tmp_path / "route.json").switch(voice.DEV_OUT, voice.DEV_IN)
    out = voice.abort_active_call(make_route=lambda: voice.SystemAudioRoute(audio, tmp_path / "route.json"))
    assert "hangup" not in out and audio.default == {"input": 10, "output": 11}
