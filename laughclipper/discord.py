"""Who is talking in your Discord voice channel, so some people's laughs can be left out.

Voice chat reaches us as one mixed stream, so the audio can't say whose laugh it was. Discord can: its desktop
app answers on a local pipe (its "RPC" interface) and reports who starts and stops speaking in the channel
you're in. `Discord.left_out(sound)` is what the audio thread asks: "was everyone who made a sound just now someone
this sound doesn't count from?" Each person has a switch for everything (`discord_muted`) and one per sound
(`discord_sounds_off`); both are kept by user id, so they're remembered from one call to the next.

Discord only lets an application use this for its own developer and the testers they add, so each person makes
a (free) application of their own in the Developer Portal and pastes its Client ID and Client Secret here. The
secret and the sign-in tokens are kept encrypted for this Windows account (`winutil.protect`). Nothing but the
sign-in itself goes over the internet (to discord.com); the speaking events never leave the PC.

Protocol notes (checked against Discord's RPC docs, 12 Dec 2026):
- pipe `\\\\?\\pipe\\discord-ipc-0`…`9`; a frame is opcode + length (two little-endian int32s) + JSON.
- handshake (op 0) -> READY; AUTHORIZE -> a code, exchanged at /oauth2/token; AUTHENTICATE with the token.
- speaking events are per channel and don't follow you: on VOICE_CHANNEL_SELECT, unsubscribe the old channel's
  and subscribe the new one's. No SPEAKING_STOP comes for someone who leaves, so leaving clears them."""

import json
import logging
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from PySide6.QtCore import QObject, Signal

from . import winutil
from .config import S
from .version import VERSION

log = logging.getLogger(__name__)

OP_HANDSHAKE, OP_FRAME, OP_CLOSE, OP_PING, OP_PONG = range(5)
SCOPES = ["rpc", "rpc.voice.read", "identify"]
REDIRECT = "http://localhost"            # must be listed on the application (OAuth2 -> Redirects)
TOKEN_URL = "https://discord.com/api/oauth2/token"
PORTAL_URL = "https://discord.com/developers/applications"
CHANNEL_EVENTS = ("VOICE_STATE_CREATE", "VOICE_STATE_UPDATE", "VOICE_STATE_DELETE", "SPEAKING_START",
                  "SPEAKING_STOP")
RETRY = 5                 # seconds between tries while Discord isn't running
AUTHORIZE_WAIT = 120      # how long you get to press Authorize in Discord
SPOKE_WINDOW = 1.25       # a laugh is judged on the last second of sound (plus a little for Discord's delay)
KNOWN_MAX = 40            # people remembered from past calls, so they can be switched off before the next one

STATUS_TEXT = {
    "off": "Off",
    "setup": "Needs a Discord application. Click Set Up.",
    "connecting": "Connecting to Discord…",
    "no_discord": "Discord isn't running",
    "authorize": "Waiting for you to press Authorize in Discord…",
    "signin": "Not connected. Click Set Up, then Connect.",
    "connected": "Connected",
    "error": "Couldn't connect",
}


class PipeClosed(Exception):
    pass


class Pipe:
    """Discord's local pipe. Reads are polled (PeekNamedPipe) so the thread can be stopped."""

    def __init__(self, n):
        self.file = open(rf"\\?\pipe\discord-ipc-{n}", "r+b", buffering=0)
        self.buffer = b""

    def send(self, op, payload):
        data = json.dumps(payload).encode("utf-8")
        try:
            self.file.write(struct.pack("<II", op, len(data)) + data)
        except (OSError, ValueError) as e:
            raise PipeClosed(str(e)) from e

    def recv(self):
        """The next (opcode, payload), or None when nothing is waiting."""
        try:
            waiting = winutil.pipe_waiting(self.file)
            if waiting:
                self.buffer += self.file.read(waiting)
        except (OSError, ValueError) as e:
            raise PipeClosed(str(e)) from e
        return take_frame(self)

    def close(self):
        try:
            self.file.close()
        except OSError:
            pass


def take_frame(pipe):
    """Pull one whole frame out of pipe.buffer (a read can hold several, or part of one)."""
    if len(pipe.buffer) < 8:
        return None
    op, size = struct.unpack("<II", pipe.buffer[:8])
    if len(pipe.buffer) < 8 + size:
        return None
    body, pipe.buffer = pipe.buffer[8:8 + size], pipe.buffer[8 + size:]
    try:
        return op, json.loads(body.decode("utf-8"))
    except ValueError:
        return op, {}


def open_pipe():
    for n in range(10):
        try:
            return Pipe(n)
        except OSError:
            continue
    return None


def http_token(fields):
    """POST to Discord's token endpoint. Returns the parsed reply; raises RuntimeError with a readable reason."""
    req = urllib.request.Request(TOKEN_URL, data=urllib.parse.urlencode(fields).encode(),
                                 headers={"Content-Type": "application/x-www-form-urlencoded",
                                          "User-Agent": f"LaughClipper/{VERSION}"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode("utf-8"))
            reason = detail.get("error_description") or detail.get("error") or str(e)
        except Exception:
            reason = str(e)
        raise RuntimeError(reason) from e
    except OSError as e:
        raise RuntimeError(f"couldn't reach discord.com ({e})") from e


def display_name(state):
    """What to call someone: their server nickname, else their display name, else their username."""
    user = state.get("user") or {}
    return str(state.get("nick") or user.get("global_name") or user.get("username") or "Someone")


def source_key():
    """The audio source Discord plays on: the one chosen, else an output that sounds like voice chat, else the
    only output there is. None when it can't be told (then nothing is filtered)."""
    outs = S["outputs"] or []
    if S["discord_source"] in outs:
        return ("out", S["discord_source"])
    named = [n for n in outs if any(w in n.lower() for w in ("voice", "chat", "discord"))]
    if named:
        return ("out", named[0])
    return ("out", outs[0]) if len(outs) == 1 else None


def sounds_off(uid):
    """The sounds that don't count from this person (everything else of theirs does)."""
    return (S["discord_sounds_off"].get(uid) or {}).get("off") or []


def counts(uid, sound):
    """Does this sound count when it comes from this person?"""
    return uid not in S["discord_muted"] and sound not in sounds_off(uid)


def saved_name(uid):
    """The name kept for someone with settings of their own, for when they aren't in the call."""
    return (S["discord_muted"].get(uid) or (S["discord_sounds_off"].get(uid) or {}).get("name")
            or S["discord_known"].get(uid) or "")


def load_secret(key):
    return winutil.unprotect(S[key]) if S[key] else ""


class Discord(QObject):
    """Keeps a connection to the Discord app while `discord_on` is set, and tracks who is in your voice channel
    and who is speaking. Everything it learns is read from other threads, so the dicts are only ever replaced
    or changed one key at a time."""
    changed = Signal()                 # status, channel or the people in it changed (not who's speaking)

    def __init__(self):
        super().__init__()
        self.status = "off"
        self.error = ""
        self.channel = None            # {"id", "name"} of the voice channel you're in
        self.me = ""                   # your own user id (your own voice is your mic's business)
        self.people = {}               # user id -> name, for everyone in the channel
        self.speaking = set()          # user ids speaking right now
        self.spoke = {}                # user id -> when they last stopped (time.time())
        self.consent = False           # you pressed Connect, so Discord's Authorize prompt may be shown
        self.ignored = (0.0, "")       # (when, who): the last laugh left out, for the Audio page
        self.thread = None
        self.stop_event = threading.Event()
        self.nonces = {}
        self.open_pipe = open_pipe     # swapped in tests
        self.http_token = http_token

    # ----- asked by the audio thread -----
    def talkers(self, window=SPOKE_WINDOW, now=None):
        """User ids (not you) who were speaking at any point in the last `window` seconds."""
        now = now or time.time()
        ids = set(self.speaking) | {u for u, t in list(self.spoke.items()) if now - t <= window}
        ids.discard(self.me)
        return ids

    def left_out(self, sound, window=SPOKE_WINDOW, now=None):
        """The names of the people talking just now when this sound doesn't count from any of them (they're
        switched off, or that one sound is), else "". With nobody talking (or no connection) it's "": when in
        doubt, it counts. sound None asks about people switched off altogether."""
        if self.status != "connected" or not (S["discord_muted"] or S["discord_sounds_off"]):
            return ""
        ids = self.talkers(window, now)
        if not ids or any(counts(u, sound) for u in ids):
            return ""
        names = ", ".join(sorted(self.people.get(u) or saved_name(u) or "someone" for u in ids))
        self.ignored = (now or time.time(), names)
        return names

    def only_muted(self, window=SPOKE_WINDOW, now=None):
        """The names of the people talking just now when every one of them is switched off, else ""."""
        return self.left_out(None, window, now)

    def names(self, window=SPOKE_WINDOW, now=None, sound=None):
        """Who was talking just now and counts ("Sam", "Sam + Alex"), for the clip history."""
        ids = [u for u in self.talkers(window, now) if counts(u, sound)]
        return " + ".join(sorted(self.people.get(u, "") for u in ids if self.people.get(u)))

    # ----- run by the app -----
    def sync(self):
        """Start or stop the connection to match the settings."""
        want = bool(S["discord_on"])
        if want and self.thread is None:
            self.stop_event = threading.Event()
            self.thread = threading.Thread(target=self._run, args=(self.stop_event,), daemon=True, name="discord")
            self.thread.start()
        elif not want and self.thread is not None:
            self.stop_event.set()
            self.thread = None
            self._reset("off")

    def connect_now(self):
        """The Connect button: sign in, letting Discord show its Authorize prompt."""
        self.consent = True
        self.restart()

    def restart(self):
        if self.thread is not None:
            self.stop_event.set()
            self.thread = None
        self.sync()

    def forget(self):
        """Disconnect and throw the sign-in away (the application's ID and secret stay)."""
        S["discord_token"] = ""
        self.consent = False
        self.restart()

    def stop(self):
        self.stop_event.set()
        self.thread = None

    def status_text(self):
        if self.status == "connected":
            if not self.channel:
                return "Connected. You're not in a voice channel."
            others = len([u for u in self.people if u != self.me])
            return f"Connected  ·  {self.channel['name']}  ·  {others} other{'' if others == 1 else 's'}"
        if self.status == "error" and self.error:
            return f"Couldn't connect: {self.error}"
        return STATUS_TEXT.get(self.status, "")

    # ----- the connection thread -----
    def _set(self, status, error=""):
        if (status, error) != (self.status, self.error):
            self.status, self.error = status, error
            if status in ("error", "connected", "no_discord", "signin"):
                log.info("discord: %s%s", status, f" ({error})" if error else "")
            self.changed.emit()

    def _reset(self, status, error=""):
        self.channel, self.people, self.speaking, self.spoke = None, {}, set(), {}
        self._set(status, error)
        self.changed.emit()

    def _run(self, stop):
        while not stop.is_set():
            if not S["discord_client_id"] or not S["discord_secret"]:
                self._reset("setup")
                stop.wait(1)
                continue
            pipe = self.open_pipe()
            if pipe is None:
                self._reset("no_discord")
                stop.wait(RETRY)
                continue
            try:
                self._session(pipe, stop)
            except PipeClosed:
                log.info("discord: the connection closed")
            except Exception as e:
                log.warning("discord: %s %s", type(e).__name__, e)
                if not stop.is_set():
                    self._reset("error", str(e))
            finally:
                pipe.close()
            if not stop.is_set():
                if self.status == "connected":
                    self._reset("connecting")
                stop.wait(RETRY)

    def _send(self, pipe, cmd, args=None, evt=None):
        nonce = uuid.uuid4().hex
        payload = {"cmd": cmd, "args": args or {}, "nonce": nonce}
        if evt:
            payload["evt"] = evt
        pipe.send(OP_FRAME, payload)
        return nonce

    def _wait(self, pipe, stop, nonce=None, evt=None, timeout=10.0):
        """Read frames until the reply to `nonce` (or the event `evt`) arrives; other frames are handled as
        usual. Returns its payload; raises on an error reply, a timeout or the pipe closing."""
        deadline = time.monotonic() + timeout
        while not stop.is_set():
            frame = pipe.recv()
            if frame is None:
                if time.monotonic() > deadline:
                    raise TimeoutError("Discord didn't answer")
                stop.wait(0.05)
                continue
            op, msg = frame
            if op == OP_CLOSE:
                raise RuntimeError(msg.get("message") or "Discord closed the connection")
            if op == OP_PING:
                pipe.send(OP_PONG, msg)
                continue
            if (nonce and msg.get("nonce") == nonce) or (evt and msg.get("evt") == evt):
                if msg.get("evt") == "ERROR":
                    data = msg.get("data") or {}
                    err = RuntimeError(data.get("message") or "Discord said no")
                    err.code = data.get("code")
                    raise err
                return msg
            self._handle(pipe, msg)
        raise PipeClosed("stopped")

    def _session(self, pipe, stop):
        self._set("connecting")
        client_id = S["discord_client_id"]
        pipe.send(OP_HANDSHAKE, {"v": 1, "client_id": client_id})
        self._wait(pipe, stop, evt="READY")
        token = self._token(pipe, stop)
        if not token:
            return
        try:
            reply = self._wait(pipe, stop, self._send(pipe, "AUTHENTICATE", {"access_token": token}))
        except RuntimeError as e:
            S["discord_token"] = ""                 # a token Discord won't take: sign in again next time
            self._reset("signin" if not self.consent else "error", str(e))
            return
        self.me = str(((reply.get("data") or {}).get("user") or {}).get("id") or "")
        self.consent = False
        self._send(pipe, "SUBSCRIBE", evt="VOICE_CHANNEL_SELECT")
        self._send(pipe, "GET_SELECTED_VOICE_CHANNEL")
        self._set("connected")
        while not stop.is_set():
            frame = pipe.recv()
            if frame is None:
                stop.wait(0.05)
                continue
            op, msg = frame
            if op == OP_CLOSE:
                raise PipeClosed(str(msg))
            if op == OP_PING:
                pipe.send(OP_PONG, msg)
            elif op == OP_FRAME:
                self._handle(pipe, msg)

    def _token(self, pipe, stop):
        """An access token: the saved one, a refreshed one, or a new sign-in if you pressed Connect."""
        client = {"client_id": S["discord_client_id"], "client_secret": load_secret("discord_secret")}
        try:
            saved = json.loads(load_secret("discord_token") or "{}")
        except ValueError:
            saved = {}
        if saved.get("access") and saved.get("expires", 0) - time.time() > 3600:
            return saved["access"]
        if saved.get("refresh"):
            try:
                return self._keep(self.http_token({**client, "grant_type": "refresh_token",
                                                   "refresh_token": saved["refresh"]}))
            except RuntimeError as e:
                log.info("discord: couldn't renew the sign-in (%s)", e)
                if "reach" in str(e) and saved.get("access") and saved.get("expires", 0) > time.time():
                    return saved["access"]          # offline, and the old token still has time left
        if not self.consent:
            self._reset("signin")
            stop.wait(RETRY)
            return None
        self._set("authorize")
        try:
            reply = self._wait(pipe, stop, self._send(pipe, "AUTHORIZE", {"client_id": S["discord_client_id"],
                                                                         "scopes": SCOPES}),
                               timeout=AUTHORIZE_WAIT)
            code = (reply.get("data") or {}).get("code")
            return self._keep(self.http_token({**client, "grant_type": "authorization_code", "code": code,
                                               "redirect_uri": REDIRECT}))
        except (RuntimeError, TimeoutError) as e:
            self.consent = False
            text = str(e)
            if "invalid_scope" in text or "scope" in text.lower():
                text = ("Discord only allows this for the application's owner and its testers. Sign in to "
                        "Discord with the account that made the application.")
            elif isinstance(e, TimeoutError):
                text = "Authorize wasn't pressed in Discord."
            elif "invalid_client" in text:
                text = "Discord didn't accept the Client Secret. Copy it again."
            elif "redirect" in text.lower():
                text = f"Add {REDIRECT} under OAuth2 → Redirects in your Discord application."
            self._reset("error", text)
            stop.wait(RETRY)
            return None

    def _keep(self, reply):
        token = reply.get("access_token")
        if not token:
            raise RuntimeError("Discord sent no token")
        S["discord_token"] = winutil.protect(json.dumps({
            "access": token, "refresh": reply.get("refresh_token", ""),
            "expires": time.time() + float(reply.get("expires_in") or 0)}))
        self.changed.emit()                     # the app saves the settings on this
        return token

    def _handle(self, pipe, msg):
        cmd, evt, data = msg.get("cmd"), msg.get("evt"), msg.get("data")
        if evt == "ERROR":
            log.info("discord: %s", (data or {}).get("message"))
        elif cmd == "GET_SELECTED_VOICE_CHANNEL":
            self._joined(pipe, data)
        elif evt == "VOICE_CHANNEL_SELECT":
            if not (data or {}).get("channel_id"):
                self._joined(pipe, None)
            else:
                self._send(pipe, "GET_SELECTED_VOICE_CHANNEL")
        elif evt in ("VOICE_STATE_CREATE", "VOICE_STATE_UPDATE") and data:
            uid = str((data.get("user") or {}).get("id") or "")
            if uid and self.people.get(uid) != display_name(data):
                self.people = {**self.people, uid: display_name(data)}
                self._remember()
                self.changed.emit()
        elif evt == "VOICE_STATE_DELETE" and data:
            uid = str((data.get("user") or {}).get("id") or "")
            if uid in self.people:
                self.people = {k: v for k, v in self.people.items() if k != uid}
                self.speaking.discard(uid)
                self.changed.emit()
        elif evt == "SPEAKING_START" and data:
            self.speaking.add(str(data.get("user_id")))
        elif evt == "SPEAKING_STOP" and data:
            uid = str(data.get("user_id"))
            self.speaking.discard(uid)
            self.spoke[uid] = time.time()

    def _joined(self, pipe, channel):
        """You joined, changed or left a voice channel: move the per-channel subscriptions over."""
        old = self.channel
        if old and (not channel or channel.get("id") != old["id"]):
            for evt in CHANNEL_EVENTS:
                self._send(pipe, "UNSUBSCRIBE", {"channel_id": old["id"]}, evt)
        if channel and (not old or channel.get("id") != old["id"]):
            for evt in CHANNEL_EVENTS:
                self._send(pipe, "SUBSCRIBE", {"channel_id": channel["id"]}, evt)
        self.speaking, self.spoke = set(), {}
        if channel:
            self.channel = {"id": channel.get("id"), "name": str(channel.get("name") or "Voice channel")}
            self.people = {str((s.get("user") or {}).get("id")): display_name(s)
                           for s in channel.get("voice_states") or [] if (s.get("user") or {}).get("id")}
            self._remember()
        else:
            self.channel, self.people = None, {}
        self.changed.emit()

    def _remember(self):
        """Keep the names of people you've been in a call with, newest last (and refresh a renamed one)."""
        known = {k: v for k, v in S["discord_known"].items() if k not in self.people}
        known.update({k: v for k, v in self.people.items() if k != self.me})
        S["discord_known"] = dict(list(known.items())[-KNOWN_MAX:])
        for uid in S["discord_muted"]:
            if uid in self.people:
                S["discord_muted"][uid] = self.people[uid]
        for uid, entry in S["discord_sounds_off"].items():
            if uid in self.people:
                entry["name"] = self.people[uid]


def roster(discord):
    """The people to list on the Audio page: [(user id, name, in the call)], the call first, then anyone
    with settings of their own (switched off, or some of their sounds are), then others from past calls."""
    here = [(u, n, True) for u, n in discord.people.items() if u != discord.me]
    seen = {u for u, _, _ in here}
    muted = [(u, saved_name(u) or "Someone", False) for u in list(S["discord_muted"]) + list(S["discord_sounds_off"])
             if u not in seen]
    muted = list(dict.fromkeys(muted))
    seen |= {u for u, _, _ in muted}
    past = [(u, n, False) for u, n in reversed(list(S["discord_known"].items())) if u not in seen]
    return sorted(here, key=lambda p: p[1].lower()) + sorted(muted, key=lambda p: p[1].lower()) + past[:8]

