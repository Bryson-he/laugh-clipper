"""2.4: "don't clip" waits until the speech model is sure, and Discord says whose laugh it was."""

import json
import struct
import threading
import time

import numpy as np
import pytest

from conftest import SENT
from laughclipper import config, discord, engine, voice, winutil
from laughclipper.config import S
from test_clipping import flush

VOICE = ("out", "Voice Chat (Elgato Virtual Audio)")
GAME = ("out", "Game (Elgato Virtual Audio)")
CHUNK = np.zeros(2400, np.float32)


# ---------------------------------------------------------------- "don't clip"
class FakeRecognizer:
    """Plays back a script of what the speech model would say for each 50 ms chunk: ("partial", text) or
    ("final", text, confidence)."""

    def __init__(self, script):
        self.script = list(script)
        self.now = None

    def AcceptWaveform(self, _):
        self.now = self.script.pop(0) if self.script else ("partial", "")
        return self.now[0] == "final"

    def PartialResult(self):
        return json.dumps({"partial": self.now[1]})

    def Result(self):
        words = [{"word": w, "conf": self.now[2]} for w in self.now[1].split()]
        return json.dumps({"text": self.now[1], "result": words})


def hear(script, chunks=None):
    """Run a script through the listener with a popup up; returns what it reported."""
    S["voice_cancel"] = True
    v = voice.VoiceCommands()
    v.model = object()
    v.start()
    v._rec = FakeRecognizer(script)
    v._rec_key = (v.generation, tuple(voice.grammar(True, False)))
    heard = []
    v.heard.connect(lambda kind, text: heard.append((kind, text)))
    for _ in range(chunks or len(script)):
        v.feed(CHUNK)
    return v, heard


def test_a_flicker_of_dont_clip_doesnt_cancel():
    # what laughing does to the model: "don't clip" for a moment, then it changes its mind (seen on real clips)
    v, heard = hear([("partial", "")] * 5 + [("partial", "don't clip")] * 14 + [("partial", "don't")] * 3
                    + [("final", "don't", 0.57)])
    assert heard == [] and v.active


def test_dont_clip_counts_once_the_model_settles():
    v, heard = hear([("partial", "don't clip")] * 6 + [("final", "[unk] don't clip", 0.9)])
    assert heard == [("cancel", "[unk] don't clip")] and not v.active


def test_an_unsure_dont_clip_is_ignored():
    v, heard = hear([("partial", "don't clip")] * 4 + [("final", "don't clip", 0.3)])
    assert heard == [] and v.active and not v.hearing_cancel()


def test_dont_clip_held_for_a_second_counts_without_waiting_for_quiet():
    # people still laughing, so the model never gets the pause it needs to finish the phrase
    v, heard = hear([("partial", "don't clip")] * 30)
    assert heard == [("cancel", "don't clip")]
    v, heard = hear([("partial", "don't clip")] * 19)
    assert heard == [] and v.hearing_cancel()


def test_cancel_confidence():
    words = [{"word": w, "conf": c} for w, c in (("[unk]", 1.0), ("don't", 0.8), ("clip", 0.6), ("way", 0.1))]
    assert voice.cancel_confidence({"result": words}) == 0.6          # only the phrase's own words
    assert voice.cancel_confidence({"result": words[:2]}) == 0.0
    assert voice.cancel_confidence({}) == 0.0


def test_auto_save_waits_for_a_half_heard_dont_clip(ctrl, pc, qapp):
    S["auto_clip"], S["clip_delay"], S["voice_cancel"] = True, 5, True
    ctrl.on_laugh(GAME, "laughter")
    ctrl.voice._held = 0.4                      # the model is part-way through hearing it
    pc.wait(5.2)
    ctrl.on_tick()
    flush(qapp)
    assert SENT == [] and ctrl.pending          # held back…
    ctrl.on_voice_cancel("don't clip")
    pc.wait(3)
    ctrl.on_tick()
    flush(qapp)
    assert SENT == []                           # …and the cancel arrived in time


def test_auto_save_doesnt_wait_forever(ctrl, pc, qapp):
    S["auto_clip"], S["clip_delay"], S["voice_cancel"] = True, 5, True
    ctrl.on_laugh(GAME, "laughter")
    ctrl.voice._held = 0.4
    pc.wait(5.2)
    ctrl.on_tick()
    pc.wait(2)
    ctrl.on_tick()
    flush(qapp)
    assert SENT == [S["hotkey"]]


# ---------------------------------------------------------------- Discord
class FakeDiscordApp:
    """The Discord app's end of the pipe: answers like the real one and lets a test push events."""

    def __init__(self, channel=None, token_ok=True):
        self.buffer = b""
        self.inbox = []                # frames waiting for the client: (op, payload)
        self.sent = []                 # what the client sent
        self.channel = channel
        self.token_ok = token_ok
        self.closed = False
        self.lock = threading.Lock()

    def push(self, evt, data):
        with self.lock:
            self.inbox.append((1, {"cmd": "DISPATCH", "evt": evt, "data": data}))

    def send(self, op, payload):
        self.sent.append((op, payload))
        cmd, nonce = payload.get("cmd"), payload.get("nonce")
        reply = None
        if op == 0:
            reply = {"cmd": "DISPATCH", "evt": "READY", "data": {"v": 1}}
        elif cmd == "AUTHORIZE":
            reply = {"cmd": cmd, "nonce": nonce, "data": {"code": "the-code"}}
        elif cmd == "AUTHENTICATE":
            ok = self.token_ok and payload["args"]["access_token"] == "good-token"
            reply = ({"cmd": cmd, "nonce": nonce, "data": {"user": {"id": "1", "username": "me"}}} if ok else
                     {"cmd": cmd, "nonce": nonce, "evt": "ERROR", "data": {"code": 4009, "message": "bad token"}})
        elif cmd == "GET_SELECTED_VOICE_CHANNEL":
            reply = {"cmd": cmd, "nonce": nonce, "data": self.channel}
        elif cmd in ("SUBSCRIBE", "UNSUBSCRIBE"):
            reply = {"cmd": cmd, "nonce": nonce, "data": {"evt": payload.get("evt")}}
        if reply:
            with self.lock:
                self.inbox.append((1, reply))

    def recv(self):
        if self.closed:
            raise discord.PipeClosed("closed")
        with self.lock:
            return self.inbox.pop(0) if self.inbox else None

    def close(self):
        pass


def person(uid, name, nick=None):
    return {"user": {"id": uid, "username": name.lower(), "global_name": name}, "nick": nick,
            "voice_state": {}}


CHANNEL = {"id": "500", "name": "General", "voice_states": [person("1", "Me"), person("2", "Sam"),
                                                            person("3", "Alex", nick="Lexi")]}


def until(check, seconds=3.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def connected(monkeypatch):
    """A Discord connection signed in to a fake Discord app, in a voice channel with Sam and Alex."""
    monkeypatch.setattr(discord, "RETRY", 0.05)
    S.update(discord_on=True, discord_client_id="123456789012345678", discord_secret=winutil.protect("shh"),
             discord_token=winutil.protect(json.dumps({"access": "good-token", "refresh": "r",
                                                       "expires": time.time() + 86400})),
             outputs=[VOICE[1], GAME[1]])
    fake = FakeDiscordApp(dict(CHANNEL))
    d = discord.Discord()
    d.open_pipe = lambda: fake
    d.http_token = lambda fields: pytest.fail("no sign-in needed with a saved token")
    d.sync()
    assert until(lambda: d.status == "connected" and d.channel)
    yield d, fake
    d.stop()


def test_frames_are_split_and_joined():
    def frame(payload):
        data = json.dumps(payload).encode()
        return struct.pack("<II", 1, len(data)) + data
    pipe = type("P", (), {})()
    pipe.buffer = frame({"a": 1}) + frame({"b": 2})[:10]
    assert discord.take_frame(pipe) == (1, {"a": 1})
    assert discord.take_frame(pipe) is None                 # half a frame: wait for the rest
    pipe.buffer += frame({"b": 2})[10:]
    assert discord.take_frame(pipe) == (1, {"b": 2})


def test_secrets_are_not_kept_as_plain_text():
    stored = winutil.protect("my client secret")
    assert "secret" not in stored and winutil.unprotect(stored) == "my client secret"
    assert winutil.unprotect("") == "" and winutil.unprotect("plain") == "" and winutil.protect("") == ""


def test_connects_and_knows_who_is_in_the_channel(connected):
    d, fake = connected
    assert d.me == "1" and d.people == {"1": "Me", "2": "Sam", "3": "Lexi"}      # the server nickname wins
    assert d.status_text() == "Connected  ·  General  ·  2 others"
    subs = {(p["evt"], p["args"].get("channel_id")) for _, p in fake.sent if p.get("cmd") == "SUBSCRIBE"}
    assert ("SPEAKING_START", "500") in subs and ("VOICE_CHANNEL_SELECT", None) in subs
    assert S["discord_known"] == {"2": "Sam", "3": "Lexi"}                       # not you


def test_only_muted_people_talking(connected):
    d, fake = connected
    S["discord_muted"] = {"2": "Sam"}
    assert d.only_muted() == ""                             # nobody talking: when in doubt it counts
    fake.push("SPEAKING_START", {"user_id": "2"})
    assert until(lambda: "2" in d.speaking)
    assert d.only_muted() == "Sam"
    fake.push("SPEAKING_START", {"user_id": "3"})
    assert until(lambda: "3" in d.speaking)
    assert d.only_muted() == "" and d.names() == "Lexi"     # Alex is laughing too, and Alex counts
    fake.push("SPEAKING_STOP", {"user_id": "3"})
    fake.push("SPEAKING_STOP", {"user_id": "2"})
    assert until(lambda: not d.speaking)
    assert d.only_muted() == ""                             # Alex only just stopped: still part of this laugh
    assert d.only_muted(now=time.time() + 5) == ""          # long after, nobody is talking at all
    fake.push("SPEAKING_START", {"user_id": "1"})           # you talking is your mic's business
    fake.push("SPEAKING_START", {"user_id": "2"})
    assert until(lambda: {"1", "2"} <= d.speaking)
    assert d.only_muted(now=time.time() + 5) == "Sam"


def test_changing_channel_moves_the_subscriptions(connected):
    d, fake = connected
    fake.push("SPEAKING_START", {"user_id": "2"})
    assert until(lambda: "2" in d.speaking)
    fake.channel = {"id": "600", "name": "Ranked", "voice_states": [person("1", "Me"), person("4", "Jo")]}
    fake.push("VOICE_CHANNEL_SELECT", {"channel_id": "600", "guild_id": "9"})
    assert until(lambda: d.channel and d.channel["id"] == "600")
    assert d.people == {"1": "Me", "4": "Jo"} and not d.speaking         # no SPEAKING_STOP comes for the old one
    sent = [(p["cmd"], p.get("evt"), p["args"].get("channel_id")) for _, p in fake.sent if "cmd" in p]
    assert ("UNSUBSCRIBE", "SPEAKING_START", "500") in sent and ("SUBSCRIBE", "SPEAKING_START", "600") in sent
    fake.channel = None
    fake.push("VOICE_CHANNEL_SELECT", {"channel_id": None, "guild_id": None})
    assert until(lambda: d.channel is None)
    assert d.status_text() == "Connected. You're not in a voice channel."


def test_people_joining_and_leaving(connected):
    d, fake = connected
    fake.push("VOICE_STATE_CREATE", person("4", "Jo"))
    assert until(lambda: d.people.get("4") == "Jo")
    fake.push("SPEAKING_START", {"user_id": "4"})
    assert until(lambda: "4" in d.speaking)
    fake.push("VOICE_STATE_DELETE", person("4", "Jo"))
    assert until(lambda: "4" not in d.people)
    assert "4" not in d.speaking and S["discord_known"]["4"] == "Jo"


def test_first_sign_in_asks_discord_and_keeps_the_token(monkeypatch):
    monkeypatch.setattr(discord, "RETRY", 0.05)
    S.update(discord_on=True, discord_client_id="123456789012345678", discord_secret=winutil.protect("shh"))
    fake = FakeDiscordApp(None)
    asked = []
    d = discord.Discord()
    d.open_pipe = lambda: fake

    def token(fields):
        asked.append(fields)
        return {"access_token": "good-token", "refresh_token": "again", "expires_in": 604800}
    d.http_token = token
    d.sync()
    assert until(lambda: d.status == "signin")              # it never pops Discord's prompt on its own
    assert not any(p.get("cmd") == "AUTHORIZE" for _, p in fake.sent)
    d.connect_now()
    assert until(lambda: d.status == "connected")
    d.stop()
    assert asked[0]["code"] == "the-code" and asked[0]["client_secret"] == "shh"
    assert asked[0]["redirect_uri"] == discord.REDIRECT
    saved = json.loads(winutil.unprotect(S["discord_token"]))
    assert saved["access"] == "good-token" and saved["refresh"] == "again"
    assert "good-token" not in S["discord_token"]


def test_an_expired_sign_in_is_renewed(monkeypatch):
    monkeypatch.setattr(discord, "RETRY", 0.05)
    S.update(discord_on=True, discord_client_id="123456789012345678", discord_secret=winutil.protect("shh"),
             discord_token=winutil.protect(json.dumps({"access": "old", "refresh": "r", "expires": time.time()})))
    fake = FakeDiscordApp(None)
    d = discord.Discord()
    d.open_pipe = lambda: fake
    d.http_token = lambda f: ({"access_token": "good-token", "refresh_token": "r2", "expires_in": 604800}
                              if f["grant_type"] == "refresh_token" and f["refresh_token"] == "r" else {})
    d.sync()
    assert until(lambda: d.status == "connected")
    d.stop()


def test_discord_not_running_or_not_set_up(monkeypatch):
    monkeypatch.setattr(discord, "RETRY", 0.05)
    S["discord_on"] = True
    d = discord.Discord()
    d.open_pipe = lambda: None
    d.sync()
    assert until(lambda: d.status == "setup")
    S.update(discord_client_id="123456789012345678", discord_secret=winutil.protect("shh"))
    assert until(lambda: d.status == "no_discord")
    S["discord_on"] = False
    d.sync()
    assert d.status == "off" and d.only_muted() == ""


def test_which_output_is_discord():
    S["outputs"] = [GAME[1], VOICE[1]]
    assert discord.source_key() == VOICE                    # the one that sounds like voice chat
    S["discord_source"] = GAME[1]
    assert discord.source_key() == GAME                     # unless you chose
    S["discord_source"], S["outputs"] = "", ["Speakers (Realtek)"]
    assert discord.source_key() == ("out", "Speakers (Realtek)")
    S["outputs"] = ["Speakers (Realtek)", "Headphones (Arctis)"]
    assert discord.source_key() is None                     # can't tell: nothing is filtered


class FakeDiscord:
    status = "connected"

    def __init__(self, who):
        self.who = who

    def left_out(self, sound, now=None):
        return self.who if self.sounds is None or sound in self.sounds else ""

    sounds = None


def test_engine_leaves_out_a_muted_persons_laugh():
    S.update(discord_on=True, outputs=[VOICE[1], GAME[1]], triggers=["laughter"], threshold=0.3, sound_levels={})
    scores = dict.fromkeys(engine.SOUNDS, 0.0) | {"laughter": 0.6}
    eng = engine.Engine()
    eng.discord = FakeDiscord("Sam")
    assert eng.counted(VOICE, scores) == ("laughter", 0.6, 0.0)
    assert eng.left_out[VOICE][1] == "Sam"
    assert eng.counted(GAME, scores)[2] == 2.0                         # the game isn't Discord
    assert eng.counted(("mic", ""), scores)[2] == 2.0
    eng.discord = FakeDiscord("")
    assert eng.counted(VOICE, scores)[2] == 2.0                        # someone who counts was talking
    eng.discord = FakeDiscord("Sam")
    S["discord_on"] = False
    assert eng.counted(VOICE, scores)[2] == 2.0


def test_engine_moves_on_to_a_sound_that_does_count():
    S.update(discord_on=True, outputs=[VOICE[1]], triggers=["laughter", "screaming"], threshold=0.3,
             sound_levels={})
    eng = engine.Engine()
    eng.discord = FakeDiscord("Sam")
    eng.discord.sounds = {"laughter"}                                  # Sam's laughter is off, his screams aren't
    scores = dict.fromkeys(engine.SOUNDS, 0.0) | {"laughter": 0.6, "screaming": 0.45}
    assert eng.counted(VOICE, scores) == ("screaming", 0.45, 1.5)
    assert eng.counted(VOICE, scores | {"screaming": 0.0}) == ("screaming", 0.0, 0.0)
    eng.discord.sounds = {"laughter", "screaming"}
    assert eng.counted(VOICE, scores) == ("laughter", 0.6, 0.0)


def test_one_sound_off_for_one_person(connected):
    d, fake = connected
    S["discord_sounds_off"] = {"2": {"name": "Sam", "off": ["laughter"]}}
    fake.push("SPEAKING_START", {"user_id": "2"})
    assert until(lambda: "2" in d.speaking)
    assert d.left_out("laughter") == "Sam" and d.left_out("screaming") == ""
    assert d.only_muted() == "" and d.names(sound="laughter") == "" and d.names(sound="screaming") == "Sam"
    fake.push("SPEAKING_START", {"user_id": "3"})
    assert until(lambda: "3" in d.speaking)
    assert d.left_out("laughter") == ""                     # Alex is laughing too
    S["discord_muted"] = {"3": "Lexi"}
    assert d.left_out("laughter") == "Lexi, Sam" and d.left_out("screaming") == ""


def test_peoples_settings_are_remembered(connected, ctrl):
    d, fake = connected
    ctrl.discord_sound("2", "Sam", "cheering", False)
    ctrl.discord_sound("2", "Sam", "laughter", False)
    ctrl.discord_mute("3", "Lexi", True)
    assert S["discord_sounds_off"] == {"2": {"name": "Sam", "off": ["laughter", "cheering"]}}
    fake.channel = None                                     # you leave the call…
    fake.push("VOICE_CHANNEL_SELECT", {"channel_id": None})
    assert until(lambda: d.channel is None)
    assert [(u, n) for u, n, _ in discord.roster(d)][:2] == [("3", "Lexi"), ("2", "Sam")]
    config.save()
    S["discord_sounds_off"], S["discord_muted"], S["discord_known"] = {}, {}, {}
    assert config.load()                                    # …and start the app again another day
    assert S["discord_sounds_off"] == {"2": {"name": "Sam", "off": ["laughter", "cheering"]}}
    assert S["discord_muted"] == {"3": "Lexi"}
    fake.channel = {"id": "500", "name": "General", "voice_states": [person("1", "Me"), person("2", "Sammy")]}
    fake.push("VOICE_CHANNEL_SELECT", {"channel_id": "500"})
    assert until(lambda: d.people.get("2") == "Sammy")
    fake.push("SPEAKING_START", {"user_id": "2"})
    assert until(lambda: "2" in d.speaking)
    assert d.left_out("laughter") == "Sammy"                # same person, new name: still off
    assert S["discord_sounds_off"]["2"]["name"] == "Sammy"
    ctrl.discord_sound("2", "Sammy", "laughter", True)
    ctrl.discord_sound("2", "Sammy", "cheering", True)
    assert S["discord_sounds_off"] == {}


def test_discord_settings_are_cleaned_up():
    config.SETTINGS_PATH.write_text(json.dumps({
        "discord_muted": {"22": "Sam", "x": "?"}, "discord_known": [1], "discord_secret": 5, "discord_on": True,
        "discord_sounds_off": {"22": {"name": "Sam", "off": ["gasp", "nope", "laughter"]}, "23": {"off": []},
                               "24": "laughter", "x": {"off": ["gasp"]}}}), encoding="utf-8")
    assert config.load()
    assert S["discord_sounds_off"] == {"22": {"name": "Sam", "off": ["laughter", "gasp"]}}
    assert S["discord_muted"] == {"22": "Sam"} and S["discord_known"] == {} and S["discord_secret"] == ""


def test_history_says_who_was_talking(ctrl, pc, qapp):
    S.update(discord_on=True, outputs=[VOICE[1]], min_laugh=1.0)
    ctrl.discord.status, ctrl.discord.people, ctrl.discord.me = "connected", {"1": "Me", "2": "Sam"}, "1"
    ctrl.discord.speaking = {"2"}
    ctrl.on_laugh(VOICE, "laughter")
    assert ctrl.moment["who"] == "Sam"
    ctrl.on_laugh(GAME, "laughter")
    ctrl.discord.status = "off"


def test_people_switches_on_the_audio_page(ctrl, qapp):
    from laughclipper.settings_window import SettingsWindow
    S.update(discord_on=True, outputs=[VOICE[1]], discord_muted={"7": "Old Mate"})
    d = ctrl.discord
    d.status, d.me, d.people = "connected", "1", {"1": "Me", "2": "Sam", "3": "Lexi"}
    d.channel = {"id": "500", "name": "General"}
    w = SettingsWindow(ctrl)
    assert list(w.people_rows) == ["3", "2", "7"]           # the call (by name), then people switched off
    assert w.discord_row.sub.text() == "Connected  ·  General  ·  2 others"
    row, sw = w.people_rows["2"]
    sw.click()
    assert S["discord_muted"] == {"7": "Old Mate", "2": "Sam"}
    d.speaking = {"2"}
    w.update_people()
    assert row.sub.text() == "Talking  ·  switched off"
    assert w.people_rows["7"][0].sub.text() == "Not in your voice channel  ·  switched off"
    w.people_rows["7"][1].click()
    assert S["discord_muted"] == {"2": "Sam"}
    d.status = "off"


def test_sound_chips_for_each_person(ctrl, qapp):
    from laughclipper.settings_window import SettingsWindow
    S.update(discord_on=True, outputs=[VOICE[1]], triggers=["laughter"])
    d = ctrl.discord
    d.status, d.me, d.people = "connected", "1", {"1": "Me", "2": "Sam", "3": "Lexi"}
    w = SettingsWindow(ctrl)
    assert w.people_chips["2"] == {}                        # one sound: the switch already says it all
    ctrl.set("triggers", ["laughter", "screaming"])
    chips = w.people_chips["2"]
    assert list(chips) == ["laughter", "screaming"] and all(c.isChecked() for c in chips.values())
    chips["laughter"].click()
    assert S["discord_sounds_off"] == {"2": {"name": "Sam", "off": ["laughter"]}}
    assert w.people_rows["2"][0].sub.text() == "In your voice channel  ·  not counting laughter"
    assert w.people_chips["3"]["laughter"].isChecked()      # only Sam
    w.people_rows["2"][1].click()                           # everything off: the chips keep their choice
    assert not chips["screaming"].isEnabled() and not chips["laughter"].isChecked()
    w.people_rows["2"][1].click()
    chips["laughter"].click()
    assert S["discord_sounds_off"] == {} and chips["laughter"].isEnabled()
    d.status = "off"


def test_discord_setup_window(ctrl, qapp, monkeypatch):
    from laughclipper.discord_setup import DiscordSetup
    started = []
    monkeypatch.setattr(ctrl.discord, "connect_now", lambda: started.append(True))
    w = DiscordSetup(ctrl)
    assert not w.connect_btn.isEnabled()
    w.client_id.setText("not a number")
    w.secret.setText("s3cret")
    assert not w.connect_btn.isEnabled() and "long number" in w.status.text()
    w.client_id.setText("123456789012345678")
    assert w.connect_btn.isEnabled()
    w.connect_btn.click()
    assert started == [True] and S["discord_on"] and S["discord_client_id"] == "123456789012345678"
    assert S["discord_secret"].startswith("dp:") and "s3cret" not in S["discord_secret"]
    assert winutil.unprotect(S["discord_secret"]) == "s3cret" and w.secret.text() == ""


def test_cancelled_clips_show_under_skipped(ctrl, qapp):
    from laughclipper.settings_window import SettingsWindow
    S["voice_cancel"] = True
    ctrl.on_laugh(GAME, "laughter")
    ctrl.on_voice_cancel("don't clip")
    w = SettingsWindow(ctrl)
    w.history_filter.index = 3
    w.build_history()
    assert len(w.history_rows) == 1 and "don’t clip" in w.history_rows[0].sub.text()
