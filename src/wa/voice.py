"""Voice agent: an audio bridge between a WhatsApp call and the OpenAI Realtime API.

Audio (two loopback cables, built by scripts/build-wa-cables.sh):
- WhatsApp > Speaker    = WA-Listen 2ch -> the agent listens here (input);
- WhatsApp > Microphone = WA-Speak 2ch  -> the agent speaks here (output).

They are BlackHole built with the PCI transport type, because WhatsApp Desktop skips
CoreAudio devices whose transport type is `virt` (BlackHole itself) or `grup`
(aggregate), and its "Use system setting" only follows a default it lists. With plain
BlackHole the agent still switches the macOS defaults for the call, checks the menu
label and hangs up at once when WhatsApp is not using the cables. The session records
the input level per second, the voice-detection events and stops when the call drops.

The agent introduces itself as the assistant of whoever uses `wa` (name in
WA_OWNER_NAME; without it, as "a virtual assistant"), follows the goal, has the
`end_call` tool and respects the time limit. The spoken language comes from
WA_VOICE_LANGUAGE (e.g. `pt-BR`); by default it starts in English and switches to
the other person's language. The transcript goes to
~/.local/share/wa-mac/calls/<date>.json (outside the repository).

The OpenAI key comes from the Keychain (service "wa-mac-openai") or OPENAI_API_KEY
and is never logged or stored.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import signal
import subprocess
import threading
import time
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping

from .db import ActionFailed, ActionRefused, InvalidArgument, MissingDependency, WAError

KEYCHAIN_SERVICE = "wa-mac-openai"
DEFAULT_MODEL = "gpt-realtime"
DEFAULT_VOICE = "marin"
REALTIME_URL = "wss://api.openai.com/v1/realtime?model={model}"
MODELS_URL = "https://api.openai.com/v1/models"
API_RATE = 24_000  # PCM16 mono 24 kHz
DEV_IN = "BlackHole 2ch"  # WhatsApp output -> agent
DEV_OUT = "BlackHole 16ch"  # agent -> WhatsApp microphone
BREW_CMD = "brew install --cask blackhole-2ch blackhole-16ch"
# Cables built by scripts/build-wa-cables.sh (BlackHole with the PCI transport type),
# which WhatsApp lists in its Call menu. Preferred over BlackHole when installed.
WA_CABLE_IN = "WA-Listen"
WA_CABLE_OUT = "WA-Speak"
CABLES_SCRIPT = "scripts/build-wa-cables.sh"
MAX_MINUTES_LIMIT = 30
WRAP_UP_SECONDS = 20  # before the end, ask the agent to say goodbye
HARD_STOP_GRACE = 15
DRAIN_TIMEOUT = 6.0
MAX_GOAL_CHARS = 1000
CALL_POLL_SECONDS = 3.0  # how often the session checks that the WhatsApp call is still up
SILENCE_DBFS = -100.0  # level reported for digital silence


def owner_name(env: Mapping[str, str] | None = None) -> str | None:
    """Name of the person the agent represents (WA_OWNER_NAME); None when unset."""
    env = os.environ if env is None else env
    name = (env.get("WA_OWNER_NAME") or "").strip()
    return name or None


def voice_language(env: Mapping[str, str] | None = None) -> str | None:
    """Language the agent must speak (WA_VOICE_LANGUAGE, e.g. `pt-BR`); None = follow the other person."""
    env = os.environ if env is None else env
    lang = (env.get("WA_VOICE_LANGUAGE") or "").strip()
    return lang or None


def cable_names(env: Mapping[str, str] | None = None, devices: list[dict] | None = None) -> tuple[str, str]:
    """(cable WhatsApp plays into, cable the agent speaks into). WA_VOICE_CABLE_IN and
    WA_VOICE_CABLE_OUT win; then the WA-Listen/WA-Speak cables when installed; then BlackHole."""
    env = os.environ if env is None else env
    forced_in = (env.get("WA_VOICE_CABLE_IN") or "").strip()
    forced_out = (env.get("WA_VOICE_CABLE_OUT") or "").strip()
    if forced_in or forced_out:
        return forced_in or DEV_IN, forced_out or DEV_OUT
    if devices and find_device(devices, WA_CABLE_IN, "input") is not None \
            and find_device(devices, WA_CABLE_OUT, "output") is not None:
        return WA_CABLE_IN, WA_CABLE_OUT
    return DEV_IN, DEV_OUT


def calls_dir() -> Path:
    base = os.environ.get("WA_CALLS_DIR")
    return Path(base).expanduser() if base else Path.home() / ".local" / "share" / "wa-mac" / "calls"


# ------------------------------------------------------------ key and model


def get_api_key(env: Mapping[str, str] | None = None, runner=subprocess.run) -> str | None:
    env = os.environ if env is None else env
    key = env.get("OPENAI_API_KEY")
    if key:
        return key.strip()
    try:
        proc = runner(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode == 0 and (proc.stdout or "").strip():
        return proc.stdout.strip()
    return None


def missing_key_error() -> MissingDependency:
    return MissingDependency(
        "OpenAI key not found. Store it in the Keychain with: "
        f'security add-generic-password -s {KEYCHAIN_SERVICE} -a "$USER" -w '
        "(the command prompts for the key), or set OPENAI_API_KEY in the environment."
    )


def _http_models(key: str) -> list[str]:
    req = urllib.request.Request(MODELS_URL, headers={"Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 (fixed https URL)
        data = json.load(resp)
    return [m.get("id", "") for m in data.get("data", [])]


def choose_model(env: Mapping[str, str], key: str | None, list_models: Callable[[str], list[str]] = _http_models) -> dict:
    """WA_REALTIME_MODEL wins. Otherwise the default, confirmed against /v1/models when there is a key."""
    forced = env.get("WA_REALTIME_MODEL")
    if forced:
        return {"model": forced, "source": "WA_REALTIME_MODEL"}
    if not key:
        return {"model": DEFAULT_MODEL, "source": "default (no key to confirm it)"}
    try:
        ids = list_models(key)
    except Exception as exc:  # network/HTTP: keep the default
        return {"model": DEFAULT_MODEL, "source": f"default (not confirmed: {type(exc).__name__})"}
    if DEFAULT_MODEL in ids:
        return {"model": DEFAULT_MODEL, "source": "/v1/models"}
    realtime = sorted(i for i in ids if "realtime" in i and "mini" not in i)
    realtime = realtime or sorted(i for i in ids if "realtime" in i)
    if realtime:
        stable = [i for i in realtime if "preview" not in i]
        return {"model": (stable or realtime)[-1], "source": "/v1/models (default unavailable)"}
    return {"model": DEFAULT_MODEL, "source": "default (no realtime model listed)"}


# ------------------------------------------------------------ devices


def list_audio_devices() -> list[dict]:
    import sounddevice as sd

    return [dict(d) for d in sd.query_devices()]


def find_device(devices: list[dict], fragment: str, kind: str) -> int | None:
    frag = fragment.casefold()
    key = "max_input_channels" if kind == "input" else "max_output_channels"
    for idx, d in enumerate(devices):
        if frag in str(d.get("name", "")).casefold() and d.get(key, 0) > 0:
            return d.get("index", idx)
    return None


def check_blackhole(devices: list[dict], dev_in: str = DEV_IN, dev_out: str = DEV_OUT) -> dict:
    have_in = find_device(devices, dev_in, "input")
    have_out = find_device(devices, dev_out, "output")
    missing = [n for n, v in ((dev_in, have_in), (dev_out, have_out)) if v is None]
    if missing:
        raise MissingDependency(
            f"Audio cables missing: {', '.join(missing)}. Build and install cables WhatsApp accepts with "
            f"{CABLES_SCRIPT} (needs Xcode, then sudo once to install them).",
            missing=missing,
            install=CABLES_SCRIPT,
        )
    return {"input": have_in, "output": have_out}


# ------------------------------------------------------------ macOS default devices


def route_state_path() -> Path:
    return calls_dir().parent / "audio-route.json"


class SystemAudioRoute:
    """Points the macOS default input/output at the BlackHole cables and puts the
    previous devices back. `backend` has devices(), get_default(kind) and
    set_default(kind, id) (the real one is `coreaudio.CoreAudio`)."""

    def __init__(self, backend=None, state_path: Path | None = None):
        if backend is None:
            from .coreaudio import CoreAudio

            backend = CoreAudio()
        self.backend = backend
        self.state_path = state_path or route_state_path()
        self.saved: dict[str, dict] = {}  # kind -> {"uid", "name", "set_uid", "set_name"}

    def _by_uid(self, uid: str):
        return next((d for d in self.backend.devices() if d.uid == uid), None)

    def _by_name(self, fragment: str, kind: str):
        frag = fragment.casefold()
        ok = (lambda d: d.inputs) if kind == "input" else (lambda d: d.outputs)
        return next((d for d in self.backend.devices() if frag in d.name.casefold() and ok(d)), None)

    def _current(self, kind: str):
        cur = self.backend.get_default(kind)
        return next((d for d in self.backend.devices() if d.id == cur), None)

    def switch(self, input_name: str, output_name: str) -> dict:
        """Default input -> `input_name`, default output -> `output_name`."""
        changes = {}
        for kind, name in (("input", input_name), ("output", output_name)):
            target = self._by_name(name, kind)
            if target is None:
                raise MissingDependency(f"Audio device {name!r} not found in CoreAudio.", missing=[name], install=BREW_CMD)
            prev = self._current(kind)
            changes[kind] = {"from": prev.name if prev else None, "to": target.name}
            if prev is not None and prev.id == target.id:
                continue
            self.saved[kind] = {"uid": prev.uid if prev else None, "name": prev.name if prev else None,
                                "set_uid": target.uid, "set_name": target.name}
            self._persist()  # before the change: a crash still leaves a way back
            self.backend.set_default(kind, target.id)
        return changes

    def restore(self) -> dict:
        """Put back what switch() changed, unless someone picked another device meanwhile."""
        out = {}
        for kind, info in list(self.saved.items()):
            out[kind] = self._restore_one(kind, info)
            self.saved.pop(kind, None)
        self._persist()
        return out

    def _restore_one(self, kind: str, info: dict) -> dict:
        try:
            cur = self._current(kind)
            if cur is not None and cur.uid != info.get("set_uid"):
                return {"restored": False, "reason": "changed_meanwhile", "current": cur.name}
            prev = self._by_uid(info["uid"]) if info.get("uid") else None
            if prev is None:
                return {"restored": False, "reason": "previous_device_gone", "previous": info.get("name")}
            self.backend.set_default(kind, prev.id)
            return {"restored": True, "to": prev.name}
        except Exception as exc:  # never let the restore hide the call result
            return {"restored": False, "reason": f"{type(exc).__name__}: {str(exc)[:200]}"}

    def _persist(self) -> None:
        try:
            if self.saved:
                self.state_path.parent.mkdir(parents=True, exist_ok=True)
                self.state_path.write_text(json.dumps(self.saved, ensure_ascii=False, indent=2), encoding="utf-8")
            elif self.state_path.exists():
                self.state_path.unlink()
        except OSError:
            pass

    def recover(self) -> dict | None:
        """Restore what an earlier run left switched (it died before restoring)."""
        try:
            saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(saved, dict) or not saved:
            return None
        self.saved = {k: v for k, v in saved.items() if k in ("input", "output") and isinstance(v, dict)}
        return self.restore()


# ------------------------------------------------------------ resampling


def resample_pcm16(data: bytes, src_rate: int, dst_rate: int) -> bytes:
    import numpy as np

    if not data or src_rate == dst_rate:
        return data
    x = np.frombuffer(data, dtype="<i2").astype(np.float32)
    n_out = max(1, int(round(len(x) * dst_rate / src_rate)))
    t_src = np.arange(len(x)) / src_rate
    t_dst = np.arange(n_out) / dst_rate
    y = np.interp(t_dst, t_src, x)
    return np.clip(np.round(y), -32768, 32767).astype("<i2").tobytes()


def to_mono_pcm16(frames, channels: int) -> bytes:
    """float32/int16 (frames x channels) -> PCM16 mono."""
    import numpy as np

    a = np.asarray(frames)
    integer = np.issubdtype(a.dtype, np.integer)
    if a.ndim == 2 and a.shape[1] > 1:
        a = a.astype(np.float64).mean(axis=1)
    elif a.ndim == 2:
        a = a[:, 0]
    if not integer:
        a = a * 32767.0
    return np.clip(np.round(a), -32768, 32767).astype("<i2").tobytes()


def pcm16_stats(pcm: bytes) -> tuple[float, float, int]:
    """(sum of squares, peak, samples) of PCM16 mono."""
    import numpy as np

    x = np.frombuffer(pcm, dtype="<i2").astype(np.float64)
    if not len(x):
        return 0.0, 0.0, 0
    return float(np.dot(x, x)), float(np.abs(x).max()), len(x)


def _dbfs(value: float) -> float:
    import math

    return round(20 * math.log10(value / 32768.0), 1) if value > 0 else SILENCE_DBFS


class InputMeter:
    """Level of the audio the agent receives, per second of the session (thread-safe)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.buckets: dict[int, list[float]] = {}  # second -> [sum of squares, samples, peak]

    def add(self, t: float, pcm: bytes) -> None:
        sq, peak, n = pcm16_stats(pcm)
        if not n:
            return
        sec = max(0, int(t))
        with self.lock:
            b = self.buckets.setdefault(sec, [0.0, 0, 0.0])
            b[0] += sq
            b[1] += n
            b[2] = max(b[2], peak)

    def summary(self) -> dict:
        with self.lock:
            buckets = {k: list(v) for k, v in self.buckets.items()}
        if not buckets:
            return {"input_rms_dbfs": [], "input_peak_dbfs": [], "input_seconds": 0.0}
        last = max(buckets)
        rms, peak = [], []
        for sec in range(last + 1):
            b = buckets.get(sec)
            if b is None:  # no audio arrived in this second
                rms.append(None)
                peak.append(None)
            else:
                rms.append(_dbfs((b[0] / b[1]) ** 0.5))
                peak.append(_dbfs(b[2]))
        total = sum(b[1] for b in buckets.values())
        loud = [r for r in rms if r is not None and r > -50]
        return {"input_rms_dbfs": rms, "input_peak_dbfs": peak, "input_seconds": round(total / API_RATE, 1),
                "seconds_above_minus50_dbfs": len(loud)}


# ------------------------------------------------------------ instructions


def build_instructions(goal: str, max_minutes: float, owner: str | None = None, language: str | None = None) -> str:
    if owner:
        who = f"{owner}'s voice assistant"
        intro = f"Hi, this is {owner}'s assistant."
        principal = owner
    else:
        who = "the voice assistant of the person who uses this WhatsApp account"
        intro = "Hi, this is a virtual assistant."
        principal = "the person you represent"
    if language:
        lang_rule = f"Speak only {language}, in short, natural sentences. Say your introduction in {language} too.\n"
    else:
        lang_rule = (
            "Start speaking in English. If the other person answers in another language, switch to "
            "their language and keep using it. Use short, natural sentences.\n"
        )
    return (
        f"You are {who}, on a WhatsApp call on their behalf.\n"
        + lang_rule
        + f"In your FIRST turn, introduce yourself like this: \"{intro}\" "
        "and say in one sentence why you are calling.\n"
        f"You NEVER say you are {principal}, never pretend to be them and never imitate their voice. "
        "If asked, say you are a virtual assistant speaking on their behalf.\n"
        f"Goal of the call (follow only this): {goal}\n"
        f"If the person asks for anything outside the goal, politely say that {principal} will get back "
        "to them, then return to the goal. Do not agree to commitments, amounts or dates that are not in the goal.\n"
        "Do not ask for or write down passwords, codes or bank details.\n"
        f"The call lasts at most {max_minutes:g} minute(s). When the goal is done, when the person wants "
        "to finish or when time runs out, say goodbye in one sentence and call the `end_call` tool with "
        "a summary of the result."
    )


END_CALL_TOOL = {
    "type": "function",
    "name": "end_call",
    "description": "Ends the call. Call it after saying goodbye.",
    "parameters": {
        "type": "object",
        "properties": {
            "summary": {"type": "string", "description": "Result of the call in 1 to 3 sentences."},
            "goal_met": {"type": "boolean"},
        },
        "required": ["summary"],
    },
}


def session_update(instructions: str, voice: str = DEFAULT_VOICE, language: str | None = None) -> dict:
    transcription = {"model": "gpt-4o-mini-transcribe"}
    if language:
        transcription["language"] = language.split("-")[0].lower()  # pt-BR -> pt
    return {
        "type": "session.update",
        "session": {
            "type": "realtime",
            "instructions": instructions,
            "output_modalities": ["audio"],
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": API_RATE},
                    "turn_detection": {"type": "server_vad"},
                    "transcription": transcription,
                },
                "output": {"format": {"type": "audio/pcm", "rate": API_RATE}, "voice": voice},
            },
            "tools": [END_CALL_TOOL],
            "tool_choice": "auto",
        },
    }


# ------------------------------------------------------------ audio


class AudioBridge:
    """Audio interface used by the session (the real one uses sounddevice; the tests, a fake)."""

    def start(self, on_input: Callable[[bytes], None]) -> None:  # PCM16 mono 24 kHz
        raise NotImplementedError

    def play(self, pcm24k: bytes) -> None:
        raise NotImplementedError

    def clear(self) -> None:  # interruption (the person started talking)
        raise NotImplementedError

    def pending_seconds(self) -> float:
        raise NotImplementedError

    def stop(self) -> None:
        raise NotImplementedError


class _Ring:
    def __init__(self):
        self.buf = bytearray()
        self.lock = threading.Lock()

    def push(self, data: bytes):
        with self.lock:
            self.buf.extend(data)

    def pull(self, n: int) -> bytes:
        with self.lock:
            out = bytes(self.buf[:n])
            del self.buf[:n]
        return out + b"\0" * (n - len(out))

    def clear(self):
        with self.lock:
            self.buf.clear()

    def __len__(self):
        with self.lock:
            return len(self.buf)


class SoundDeviceBridge(AudioBridge):
    """Device input -> agent; agent -> output. `monitor` mirrors both sides to the
    default speaker."""

    def __init__(self, input_device=None, output_device=None, monitor: bool = False, blocksize_ms: int = 20,
                 monitor_device=None):
        import sounddevice as sd

        self.sd = sd
        self.input_device = input_device
        self.output_device = output_device
        self.monitor = monitor
        self.monitor_device = monitor_device  # None = the default output
        self.blocksize_ms = blocksize_ms
        self.out_ring = _Ring()
        self.mon_ring = _Ring()
        self.streams: list = []
        self.out_rate = API_RATE

    def _rate(self, device, kind) -> int:
        info = self.sd.query_devices(device, kind)
        return int(info["default_samplerate"])

    def start(self, on_input):
        sd = self.sd
        in_rate = self._rate(self.input_device, "input")
        max_in = int(sd.query_devices(self.input_device, "input").get("max_input_channels", 1) or 1)
        in_ch = max(1, min(2, max_in))  # both sides of a stereo cable, mixed to mono
        self.out_rate = self._rate(self.output_device, "output")
        self.info = {"input_device": self.input_device, "input_rate": in_rate, "input_channels": in_ch,
                     "output_device": self.output_device, "output_rate": self.out_rate}

        def in_cb(indata, frames, t, status):
            pcm = to_mono_pcm16(indata, in_ch)
            pcm24 = resample_pcm16(pcm, in_rate, API_RATE)
            on_input(pcm24)
            if self.monitor:
                self.mon_ring.push(pcm24)

        def out_cb(outdata, frames, t, status):
            outdata[:] = _bytes_to_frames(self.out_ring.pull(frames * 2), outdata.shape)

        self.streams.append(sd.InputStream(device=self.input_device, channels=in_ch, samplerate=in_rate, dtype="int16",
                                           blocksize=int(in_rate * self.blocksize_ms / 1000), callback=in_cb))
        self.streams.append(sd.OutputStream(device=self.output_device, channels=1, samplerate=self.out_rate, dtype="int16",
                                            blocksize=int(self.out_rate * self.blocksize_ms / 1000), callback=out_cb))
        if self.monitor:
            mon_rate = self._rate(self.monitor_device, "output")
            self.mon_rate = mon_rate

            def mon_cb(outdata, frames, t, status):
                outdata[:] = _bytes_to_frames(self.mon_ring.pull(frames * 2), outdata.shape)

            self.streams.append(sd.OutputStream(device=self.monitor_device, channels=1, samplerate=mon_rate, dtype="int16",
                                                blocksize=int(mon_rate * self.blocksize_ms / 1000), callback=mon_cb))
        for s in self.streams:
            s.start()

    def describe(self) -> dict:
        return dict(getattr(self, "info", {}))

    def play(self, pcm24k):
        self.out_ring.push(resample_pcm16(pcm24k, API_RATE, self.out_rate))
        if self.monitor:
            self.mon_ring.push(resample_pcm16(pcm24k, API_RATE, getattr(self, "mon_rate", API_RATE)))

    def clear(self):
        self.out_ring.clear()

    def pending_seconds(self):
        return len(self.out_ring) / 2 / self.out_rate

    def stop(self):
        for s in self.streams:
            try:
                s.stop()
                s.close()
            except Exception:
                pass
        self.streams.clear()


def _bytes_to_frames(data: bytes, shape):
    import numpy as np

    return np.frombuffer(data, dtype="<i2").reshape(shape)


# ------------------------------------------------------------ Realtime session


async def _ws_connect(url: str, key: str):
    from websockets.asyncio.client import connect

    return await connect(url, additional_headers={"Authorization": f"Bearer {key}"}, max_size=None)


AUDIO_DELTA = ("response.output_audio.delta", "response.audio.delta")
AGENT_TRANSCRIPT_DONE = ("response.output_audio_transcript.done", "response.audio_transcript.done")
USER_TRANSCRIPT_DONE = ("conversation.item.input_audio_transcription.completed",)


@dataclass
class VoiceSession:
    goal: str
    max_minutes: float
    model: str
    key: str
    audio: AudioBridge
    connect: Callable[[str, str], Awaitable[Any]] = _ws_connect
    clock: Callable[[], float] = time.monotonic
    owner: str | None = None
    language: str | None = None
    voice: str = DEFAULT_VOICE
    call_alive: Callable[[], bool] | None = None  # False when the WhatsApp call is over
    transcript: list[dict] = field(default_factory=list)
    outcome: dict = field(default_factory=dict)
    ended_by: str | None = None
    errors: list[str] = field(default_factory=list)
    events: dict[str, int] = field(default_factory=dict)
    vad: list[dict] = field(default_factory=list)
    session_config: dict = field(default_factory=dict)

    async def run(self) -> dict:
        started = self.clock()
        deadline = started + self.max_minutes * 60
        ws = await self.connect(REALTIME_URL.format(model=self.model), self.key)
        loop = asyncio.get_running_loop()
        stop = asyncio.Event()
        wrap_sent = False
        meter = InputMeter()

        async def send(obj):
            await ws.send(json.dumps(obj))

        def on_input(pcm: bytes):
            if stop.is_set() or not pcm:
                return
            meter.add(self.clock() - started, pcm)
            msg = json.dumps({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm).decode()})
            loop.call_soon_threadsafe(lambda: asyncio.ensure_future(_safe_send(ws, msg)))

        await send(session_update(build_instructions(self.goal, self.max_minutes, self.owner, self.language),
                                  self.voice, self.language))
        self.audio.start(on_input)

        async def reader():
            nonlocal wrap_sent
            async for raw in ws:
                ev = json.loads(raw)
                t = ev.get("type", "")
                self.events[t] = self.events.get(t, 0) + 1
                if t in AUDIO_DELTA:
                    self.audio.play(base64.b64decode(ev.get("delta", "")))
                elif t == "input_audio_buffer.speech_started":
                    self.audio.clear()  # the person interrupted
                    self.vad.append({"t": round(self.clock() - started, 1), "event": "speech_started"})
                elif t == "input_audio_buffer.speech_stopped":
                    self.vad.append({"t": round(self.clock() - started, 1), "event": "speech_stopped"})
                elif t in ("session.created", "session.updated"):
                    audio_in = ((ev.get("session") or {}).get("audio") or {}).get("input") or {}
                    self.session_config = {"event": t, "turn_detection": audio_in.get("turn_detection"),
                                           "transcription": audio_in.get("transcription"),
                                           "format": audio_in.get("format")}
                elif t == "conversation.item.input_audio_transcription.failed":
                    err = (ev.get("error") or {}).get("message", "transcription failed")
                    self.errors.append(f"input transcription: {str(err)[:280]}")
                elif t in AGENT_TRANSCRIPT_DONE:
                    self._add("assistant", ev.get("transcript", ""), started)
                elif t in USER_TRANSCRIPT_DONE:
                    self._add("person", ev.get("transcript", ""), started)
                elif t == "response.function_call_arguments.done" and ev.get("name") == "end_call":
                    try:
                        args = json.loads(ev.get("arguments") or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    self.outcome = {"summary": args.get("summary"), "goal_met": args.get("goal_met")}
                    await send({"type": "conversation.item.create", "item": {
                        "type": "function_call_output", "call_id": ev.get("call_id"), "output": "ok"}})
                    self.ended_by = self.ended_by or "agent"
                    stop.set()
                    return
                elif t == "error":
                    msg = (ev.get("error") or {}).get("message", "error")
                    self.errors.append(str(msg)[:300])
            self.ended_by = self.ended_by or "connection_closed"
            stop.set()

        async def timer():
            nonlocal wrap_sent
            while not stop.is_set():
                now = self.clock()
                if not wrap_sent and now >= deadline - WRAP_UP_SECONDS:
                    wrap_sent = True
                    await send({"type": "conversation.item.create", "item": {
                        "type": "message", "role": "system",
                        "content": [{"type": "input_text", "text": "Time is almost up: say goodbye now and call end_call."}]}})
                    await send({"type": "response.create"})
                if now >= deadline + HARD_STOP_GRACE:
                    self.ended_by = self.ended_by or "max_minutes"
                    stop.set()
                    return
                try:
                    await asyncio.wait_for(stop.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    pass

        async def watch_call():
            misses = 0
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), timeout=CALL_POLL_SECONDS)
                    return
                except asyncio.TimeoutError:
                    pass
                try:
                    alive = await asyncio.to_thread(self.call_alive)
                except Exception:  # osascript hiccup: do not end the call over it
                    alive = True
                misses = 0 if alive else misses + 1
                if misses >= 2:
                    self.ended_by = self.ended_by or "call_ended"
                    stop.set()
                    return

        tasks = [asyncio.ensure_future(reader()), asyncio.ensure_future(timer())]
        if self.call_alive is not None:
            tasks.append(asyncio.ensure_future(watch_call()))
        try:
            await stop.wait()
            # let the goodbye finish playing
            drain_until = self.clock() + DRAIN_TIMEOUT
            while self.audio.pending_seconds() > 0.05 and self.clock() < drain_until:
                await asyncio.sleep(0.1)
        except (KeyboardInterrupt, asyncio.CancelledError):
            self.ended_by = self.ended_by or "interrupted"
        finally:
            for tsk in tasks:
                tsk.cancel()
            self.audio.stop()
            try:
                await ws.close()
            except Exception:
                pass
        return {
            "ended_by": self.ended_by,
            "duration_s": round(self.clock() - started, 1),
            "outcome": self.outcome,
            "transcript": self.transcript,
            "errors": self.errors,
            "diagnostics": {
                **meter.summary(),
                "audio": self._describe_audio(),
                "vad": self.vad,
                "events": self.events,
                "session": self.session_config,
            },
        }

    def _describe_audio(self) -> dict:
        describe = getattr(self.audio, "describe", None)
        try:
            return describe() if callable(describe) else {}
        except Exception:
            return {}

    def _add(self, role: str, text: str, started: float):
        text = (text or "").strip()
        if text:
            self.transcript.append({"role": role, "t": round(self.clock() - started, 1), "text": text})


async def _safe_send(ws, msg: str):
    try:
        await ws.send(msg)
    except Exception:
        pass


def save_record(record: dict, directory: Path | None = None) -> Path:
    directory = directory or calls_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{datetime.now().strftime('%Y-%m-%dT%H-%M-%S')}.json"
    n = 1
    while path.exists():
        path = directory / f"{datetime.now().strftime('%Y-%m-%dT%H-%M-%S')}-{n}.json"
        n += 1
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _summary(result: dict) -> str:
    out = result.get("outcome") or {}
    if out.get("summary"):
        return out["summary"]
    return f"Call ended ({result.get('ended_by')}); the agent left no summary."


# ------------------------------------------------------------ orchestration


def _validate(goal: str, max_minutes: float) -> tuple[str, float]:
    goal = (goal or "").strip()
    if not goal:
        raise InvalidArgument("give the goal of the call (--goal)")
    if len(goal) > MAX_GOAL_CHARS:
        raise InvalidArgument(f"goal too long (maximum {MAX_GOAL_CHARS} characters)")
    try:
        max_minutes = float(max_minutes)
    except (TypeError, ValueError):
        raise InvalidArgument("max-minutes must be a number") from None
    if not 0.5 <= max_minutes <= MAX_MINUTES_LIMIT:
        raise InvalidArgument(f"max-minutes must be between 0.5 and {MAX_MINUTES_LIMIT}")
    return goal, max_minutes


@dataclass
class VoiceDeps:
    """Everything that touches the real world, so tests can swap it."""

    devices: Callable[[], list[dict]] = list_audio_devices
    key: Callable[[Mapping[str, str]], str | None] = get_api_key
    list_models: Callable[[str], list[str]] = _http_models
    make_bridge: Callable[..., AudioBridge] = SoundDeviceBridge
    make_route: Callable[[], SystemAudioRoute] | None = SystemAudioRoute
    connect: Callable[[str, str], Awaitable[Any]] = _ws_connect
    ui: Any = None
    save_dir: Path | None = None
    clock: Callable[[], float] = time.monotonic


def voice_call(wa, to: str, goal: str, max_minutes: float = 5, monitor: bool = False, confirm: bool = False,
               env: Mapping[str, str] | None = None, deps: VoiceDeps | None = None) -> dict:
    from . import actions

    env = os.environ if env is None else env
    deps = deps or VoiceDeps()
    goal, max_minutes = _validate(goal, max_minutes)
    rec, _ = actions._recipient(wa, to)
    try:
        devices = deps.devices()
    except Exception:  # sounddevice missing: check_blackhole below explains it when calling
        devices = []
    dev_in, dev_out = cable_names(env, devices)
    # BlackHole is `virt`, which WhatsApp hides: route it through the macOS defaults.
    # Cables WhatsApp lists (WA-Listen/WA-Speak) are picked in the menu directly.
    use_route = deps.make_route is not None and (dev_in, dev_out) == (DEV_IN, DEV_OUT)
    plan = {
        "mode": "plan",
        "to": rec,
        "goal": goal,
        "max_minutes": max_minutes,
        "monitor": monitor,
        "plan": [
            f"call {rec['phone']} (menu Chat > Voice call)",
            *([f"macOS default input = {dev_out}, default output = {dev_in} (restored at the end)"] if use_route else []),
            f"Call menu: Microphone = {dev_out}, Speaker = {dev_in} "
            "(or \"Use system setting\" when WhatsApp hides the virtual device)",
            "hang up at once if WhatsApp is not using the cables",
            "audio bridge with the OpenAI Realtime API",
            "hang up through Call > End Call",
            f"save the transcript to {calls_dir()}",
        ],
        "allowed_by_env": actions.calls_allowed(env),
    }
    if not confirm:
        plan["hint"] = "Nothing was done. To call: --confirm (MCP: confirm=true) with WA_ALLOW_CALLS=1."
        return plan
    if not actions.calls_allowed(env):
        raise ActionRefused("Call refused: set WA_ALLOW_CALLS=1 in the process environment.", plan=plan)

    if not devices:
        devices = deps.devices()
    idx = check_blackhole(devices, dev_in, dev_out)
    key = deps.key(env)
    if not key:
        raise missing_key_error()
    model = choose_model(env, key, deps.list_models)

    ui = deps.ui or actions.WhatsAppUI()
    with _signals_raise_interrupt():
        route = deps.make_route() if use_route else None
        record: dict = {"kind": "whatsapp_call", "to": rec, "goal": goal, "model": model["model"],
                        "max_minutes": max_minutes, "started_at": datetime.now().astimezone().isoformat(timespec="seconds")}
        call: dict = {}
        try:
            if route is not None:
                leftover = route.recover()
                if leftover:
                    record["recovered_audio_route"] = leftover
                # Before the call: WhatsApp opens the default devices when the call starts.
                record["system_audio"] = route.switch(dev_out, dev_in)
            _ACTIVE_CALL.update(ui=ui, env=env, route=route)
            call = actions.start_call(wa, to, "voice", confirm=True, env=env, ui=ui)
            _ACTIVE_CALL["call"] = call
            record["call"] = {k: call.get(k) for k in ("started", "verified", "reason")}
            if not call.get("started"):
                record["ended_by"] = "call_not_started"
            else:
                record["devices"] = {
                    "microphone": actions.select_call_device(ui, actions.SUBMENU_MICROPHONE, dev_out,
                                                             fallback_system=route is not None),
                    "speaker": actions.select_call_device(ui, actions.SUBMENU_SPEAKER, dev_in,
                                                          fallback_system=route is not None),
                }
                if not _truthy(env.get("WA_VOICE_SKIP_ROUTE_CHECK")):
                    check_call_route(record["devices"], dev_in, dev_out)
                monitor_dev = None
                if monitor and record.get("system_audio"):
                    # the default output is now BlackHole 2ch: mirror to the speaker used before
                    prev = (record["system_audio"].get("output") or {}).get("from")
                    monitor_dev = find_device(devices, prev, "output") if prev else None
                bridge = deps.make_bridge(input_device=idx["input"], output_device=idx["output"], monitor=monitor,
                                          **({"monitor_device": monitor_dev} if monitor_dev is not None else {}))
                session = VoiceSession(goal, max_minutes, model["model"], key, bridge, connect=deps.connect, clock=deps.clock,
                                       owner=owner_name(env), language=voice_language(env),
                                       call_alive=lambda: actions.call_active(ui))
                record.update(asyncio.run(session.run()))
        except WAError as exc:
            record["error"] = exc.to_dict()
            record.setdefault("ended_by", "error")
        except KeyboardInterrupt as exc:
            record.setdefault("ended_by", "interrupted")
            if exc.args:
                record["signal"] = str(exc.args[0])
        except Exception as exc:  # network, audio: hang up anyway
            record["error"] = {"error": "voice_session_failed", "message": f"{type(exc).__name__}: {str(exc)[:200]}"}
            record.setdefault("ended_by", "error")
        finally:
            try:
                if call.get("started"):
                    try:
                        hung = actions.hangup(confirm=True, env=env, ui=ui)
                        record["hangup"] = {k: hung.get(k) for k in ("done", "verified", "reason")}
                    except WAError as exc:
                        record["hangup"] = exc.to_dict()
            finally:
                _ACTIVE_CALL.clear()
                if route is not None:
                    record["audio_restored"] = route.restore()
    record["ended_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    return _finish(record, deps, {"mode": "executed", "called": bool(call.get("started"))})


# The call voice_call() is running, so a signal handler elsewhere (wa-mcp) can end it.
_ACTIVE_CALL: dict = {}
_EXIT_SIGNALS = tuple(getattr(signal, n) for n in ("SIGTERM", "SIGHUP") if hasattr(signal, n))


@contextmanager
def _signals_raise_interrupt():
    """SIGTERM/SIGHUP behave like Ctrl-C while the call runs, so the hangup and the
    restore of the macOS default devices still happen. Only the first signal counts;
    later ones are ignored so they cannot cut the cleanup short. Main thread only
    (Python delivers signals there); elsewhere wa-mcp's handler covers it."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    fired = []

    def handler(signum, frame):
        if fired:
            return
        fired.append(signum)
        raise KeyboardInterrupt(signal.Signals(signum).name)

    old = {}
    for sig in _EXIT_SIGNALS:
        try:
            old[sig] = signal.signal(sig, handler)
        except (ValueError, OSError):
            pass
    try:
        yield
    finally:
        for sig, prev in old.items():
            signal.signal(sig, prev)


def abort_active_call(make_route: Callable[[], SystemAudioRoute] | None = SystemAudioRoute) -> dict:
    """Best effort, for a process that is about to die: hang up the call voice_call() is
    running and put the macOS default devices back (from memory, or from the state file
    an earlier run left)."""
    from . import actions

    out: dict = {}
    active = dict(_ACTIVE_CALL)
    if active.get("call", {}).get("started"):
        try:
            hung = actions.hangup(confirm=True, env=active.get("env"), ui=active.get("ui"))
            out["hangup"] = {k: hung.get(k) for k in ("done", "verified", "reason")}
        except Exception as exc:
            out["hangup"] = {"error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    try:
        route = active.get("route")
        if route is not None:
            out["audio_restored"] = route.restore()
        elif make_route is not None:
            out["audio_restored"] = make_route().recover()
    except Exception as exc:
        out["audio_restored"] = {"error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    return out


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def check_call_route(devices: dict, dev_in: str, dev_out: str) -> None:
    """The picked menu items must name the cables. WhatsApp Desktop skips CoreAudio
    devices with the `virt` (BlackHole) and `grup` (aggregate) transport types, and its
    "Use system setting" then resolves to a device it does list (it shows which one in
    parentheses). In that case the agent would hear nothing and the other person would
    hear the Mac's microphone, so stop before the conversation starts."""
    wrong = {role: title for role, title, cable in (("microphone", devices.get("microphone"), dev_out),
                                                    ("speaker", devices.get("speaker"), dev_in))
             if cable.casefold() not in str(title or "").casefold()}
    if wrong:
        raise ActionFailed(
            "WhatsApp is not using the audio cables: "
            + "; ".join(f"{role} = {title!r}" for role, title in wrong.items())
            + ". WhatsApp Desktop ignores virtual (BlackHole) and aggregate audio devices, even as the macOS "
            "default, so the voice agent cannot hear or speak in the call. Build and install cables it "
            f"accepts with {CABLES_SCRIPT} (needs sudo once); wa then uses them on its own.",
            reason="whatsapp_ignores_virtual_devices",
            devices=devices,
        )


def _finish(record: dict, deps: VoiceDeps, out: dict) -> dict:
    path = save_record(record, deps.save_dir)
    out.update(
        {
            "summary": _summary(record),
            "ended_by": record.get("ended_by"),
            "duration_s": record.get("duration_s"),
            "outcome": record.get("outcome"),
            "turns": len(record.get("transcript") or []),
            "record_path": str(path),
        }
    )
    for k in ("error", "hangup", "devices", "model", "system_audio", "audio_restored", "recovered_audio_route"):
        if k in record:
            out[k] = record[k]
    diag = record.get("diagnostics")
    if diag:
        out["input_audio"] = {
            "seconds": diag.get("input_seconds"),
            "seconds_above_minus50_dbfs": diag.get("seconds_above_minus50_dbfs"),
            "speech_started": sum(1 for v in diag.get("vad") or [] if v.get("event") == "speech_started"),
        }
    return out


def voice_test(goal: str, max_minutes: float = 3, env: Mapping[str, str] | None = None,
               deps: VoiceDeps | None = None) -> dict:
    """Same session, with the Mac's default microphone and speaker, without WhatsApp."""
    env = os.environ if env is None else env
    deps = deps or VoiceDeps()
    goal, max_minutes = _validate(goal, max_minutes)
    key = deps.key(env)
    if not key:
        raise missing_key_error()
    model = choose_model(env, key, deps.list_models)
    bridge = deps.make_bridge(input_device=None, output_device=None, monitor=False)
    session = VoiceSession(goal, max_minutes, model["model"], key, bridge, connect=deps.connect, clock=deps.clock,
                           owner=owner_name(env), language=voice_language(env))
    record = {"kind": "voice_test", "goal": goal, "model": model["model"], "max_minutes": max_minutes,
              "started_at": datetime.now().astimezone().isoformat(timespec="seconds")}
    record.update(asyncio.run(session.run()))
    record["ended_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    return _finish(record, deps, {"mode": "test", "model": model})
