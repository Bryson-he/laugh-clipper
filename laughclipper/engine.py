"""Audio capture + laugh detection (Google's YAMNet sound classifier via MediaPipe)."""

import ctypes
import logging
import math
import struct
import sys
import threading
import time
import urllib.request
import warnings
from collections import Counter, deque

import numpy as np
from PySide6.QtCore import QObject, Signal

from . import config
from .config import S

log = logging.getLogger(__name__)

SR = 48000
HOP = 0.25                 # analyse a 1 s window every 0.25 s
CHUNK = 0.05               # audio is read in 50 ms pieces, so the loudness meter updates 20 times a second
KEEP_RATIO = 0.55          # once laughing, a score above 55% of the trigger keeps it "still laughing"
POLL = 0.010               # how often a recorder asks Windows for new audio (soundcard's own loop asks ~1000×/s)
STALL_SECONDS = 8          # a source that hasn't delivered audio for this long is restarted
DEFAULT_CHECK = 5          # how often (s) a source on "Windows default" checks the default hasn't changed
GROUP_RATIO = 0.75         # group laughs: each source only needs 75% of its trigger level…
GROUP_WINDOW = 1.0         # …as long as your mic and another source are both at it within a second of each other
# sounds you can trigger on: key -> (name, "still ..." text, YAMNet class names)
SOUNDS = {
    "laughter": ("Laughter", "Still laughing",
                 {"Laughter", "Giggle", "Snicker", "Belly laugh", "Chuckle, chortle", "Baby laughter"}),
    "cheering": ("Cheering", "Still cheering", {"Cheering", "Whoop", "Applause"}),
    "shouting": ("Shouting", "Still shouting", {"Shout", "Yell", "Bellow", "Children shouting"}),
    "screaming": ("Screaming", "Still screaming", {"Screaming"}),
    "gasp": ("Gasp", "Still going", {"Gasp"}),
}
# things that start a moment without being a YAMNet sound: name, "still ..." text
OTHER_SOUNDS = {"hype": ("Hype", "Still going"), "button": ("Clip button", "Saving"),
                "test": ("Test clip", "Saving")}
LABEL_SOUND = {label: key for key, (_, _, labels) in SOUNDS.items() for label in labels}
MODEL_URL = "https://storage.googleapis.com/mediapipe-models/audio_classifier/yamnet/float32/1/yamnet.tflite"

_SC = None
_SC_LOCK = threading.Lock()
_MODEL_LOCK = threading.Lock()


def com_init():
    if sys.platform == "win32":
        try:
            ctypes.windll.ole32.CoInitializeEx(None, 0)
        except Exception:
            pass


def get_soundcard():
    """Import soundcard once, from a thread with no COM set up yet (it initialises COM itself
    and errors if that's already been done), then join the calling thread to COM."""
    global _SC
    with _SC_LOCK:
        if _SC is None:
            import soundcard
            warnings.filterwarnings("ignore", category=soundcard.SoundcardRuntimeWarning)
            _patch_soundcard()
            _SC = soundcard
    com_init()
    return _SC


# KSDATAFORMAT_SUBTYPE_IEEE_FLOAT, {00000003-0000-0010-8000-00AA00389B71}
_FLOAT_GUID = struct.pack("<IHH", 3, 0, 0x10) + bytes([0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71])


def _patch_soundcard():
    """soundcard 0.4.6 can only open devices whose own format is described as WAVE_FORMAT_EXTENSIBLE
    float. Plenty of real microphones (Elgato's XLR Dock, headset mics…) describe theirs as plain float or
    PCM, and soundcard fails on them with a bare AssertionError. When that happens, open the device again
    asking Windows for 32-bit float in the extensible form; Windows converts (soundcard already asks it to).
    Devices that opened fine before never reach the fallback."""
    if sys.platform != "win32":
        return
    from soundcard import mediafoundation as mf
    if getattr(mf, "_laughclipper_patched", False):
        return
    original = mf._AudioClient.__init__

    def init(self, ptr, samplerate, channels, blocksize, isloopback, exclusive_mode=False):
        try:
            return original(self, ptr, samplerate, channels, blocksize, isloopback, exclusive_mode)
        except AssertionError:
            pass                       # the format check failed; self._ptr and self.channelmap are already set
        if blocksize is None:
            blocksize = self.deviceperiod[0] * samplerate
        n = len(set(self.channelmap))
        rate = int(samplerate)
        # packed WAVEFORMATEXTENSIBLE: tag, channels, rate, bytes/s, block align, bits, cbSize, valid bits,
        # channel mask, sub-format
        raw = struct.pack("<HHIIHHHHI", 0xFFFE, n, rate, rate * n * 4, n * 4, 32, 22, 32, (1 << n) - 1)
        buf = mf._ffi.new("char[]", raw + _FLOAT_GUID + bytes(8))
        sharemode = mf._ole32.AUDCLNT_SHAREMODE_EXCLUSIVE if exclusive_mode else mf._ole32.AUDCLNT_SHAREMODE_SHARED
        streamflags = 0x00100000 | 0x80000000 | 0x08000000 | 0x00080000      # same flags soundcard uses
        if isloopback:
            streamflags |= 0x00020000
        hr = self._ptr[0][0].lpVtbl.Initialize(self._ptr[0], sharemode, streamflags,
                                                int(blocksize / samplerate * 10000000), 0,
                                                mf._ffi.cast("WAVEFORMATEXTENSIBLE*", buf), mf._ffi.NULL)
        mf._com.check_error(hr)
        self._laughclipper_format = buf    # keep the format alive as long as the client
        self.samplerate = samplerate
        self._idle_start_time = None

    mf._AudioClient.__init__ = init
    _patch_polling(mf)
    mf._laughclipper_patched = True


def _patch_polling(mf):
    """soundcard waits for audio by asking WASAPI "anything yet?" every quarter of the device's minimum period:
    about a thousand times a second per source. Each ask is a call into the Windows Audio service, which with
    three sources cost it ~4.4% of a 12-thread CPU (measured 15 Nov 2026), far more than our own process. Asking
    every POLL (10 ms, one device period) costs ~0.6% and loses nothing: the audio waits in WASAPI's buffer.
    Don't go slower: soundcard treats a wait of 4 device periods (40 ms) as "the device is silent" and makes
    up zeros for it, on top of the real audio that then arrives."""
    original = mf._Recorder._record_chunk

    def record_chunk(self):
        if self._capture_available_frames() == 0:
            # the device period never changes, and asking for it is another call into the audio service
            # (soundcard asks on every pass: that alone was ~4% of a core per source)
            period = getattr(self, "_laughclipper_period", None)
            if period is None:
                period = self._laughclipper_period = self.deviceperiod[0]
        while self._capture_available_frames() == 0:
            # the same waiting soundcard does (silent devices deliver nothing, so zeros are made up for them),
            # only less often
            if self._idle_start_time is None:
                self._idle_start_time = time.perf_counter_ns()
            time.sleep(POLL)
            elapsed_ns = time.perf_counter_ns() - self._idle_start_time
            if elapsed_ns / 1e9 > max(period, POLL) * 4:
                frames = int(self.samplerate * elapsed_ns / 1e9)
                self._idle_start_time += elapsed_ns
                return np.zeros([frames * len(set(self.channelmap))], dtype="float32")
        return original(self)          # frames are waiting, so its own loop is skipped

    mf._Recorder._record_chunk = record_chunk


def short_name(device_name):
    """'Voice Chat (Elgato Virtual Audio)' -> 'Voice Chat'"""
    return device_name.split(" (")[0] if " (" in device_name else device_name


def model_path():
    bundled = config.resource("models/yamnet.tflite")
    if bundled.exists():
        return bundled
    path = config.DATA_DIR / "yamnet.tflite"
    with _MODEL_LOCK:
        if not path.exists():
            log.info("Downloading sound model…")
            config.DATA_DIR.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".part")
            urllib.request.urlretrieve(MODEL_URL, tmp)
            tmp.replace(path)
    return path


def _skip_matplotlib():
    """MediaPipe imports matplotlib for drawing helpers we never use: about 40 MB of memory and half a second
    at startup. Give it empty stand-ins instead (they're also left out of the built app). The same for
    sounddevice, which loads PortAudio and scans every audio device just by being imported; we record with
    soundcard."""
    import types
    for name in ("matplotlib", "matplotlib.pyplot", "sounddevice"):
        sys.modules.setdefault(name, types.ModuleType(name))


def make_classifier():
    _skip_matplotlib()
    from mediapipe.tasks import python as mp_python
    from mediapipe.tasks.python import audio as mp_audio
    opts = mp_audio.AudioClassifierOptions(
        base_options=mp_python.BaseOptions(model_asset_buffer=model_path().read_bytes()),
        running_mode=mp_audio.RunningMode.AUDIO_CLIPS,
        max_results=-1,
    )
    return mp_audio.AudioClassifier.create_from_options(opts)


def classify(classifier, samples):
    """Returns ({sound key: score 0-1}, name of the most likely sound)."""
    from mediapipe.tasks.python.components.containers import audio_data as ad
    data = ad.AudioData.create_from_array(samples, SR)
    scores, top, top_score = dict.fromkeys(SOUNDS, 0.0), "", 0.0
    # YAMNet looks at 0.975 s at a time, so a 1 s window comes back as two results: the real one, and one for
    # the last 25 ms padded out with silence. Only the first means anything.
    for res in classifier.classify(data)[:1]:
        for c in res.classifications[0].categories:
            sound = LABEL_SOUND.get(c.category_name)
            if sound:
                scores[sound] = max(scores[sound], c.score)
            if c.score > top_score:
                top, top_score = c.category_name, c.score
    return scores, top


def sound_names(sound):
    """(name, "still ..." text) for a sound key, including the ones that aren't YAMNet sounds."""
    return SOUNDS.get(sound) or OTHER_SOUNDS.get(sound) or SOUNDS["laughter"]


def downmix(block):
    """Frames × channels -> mono. Stereo is averaged. Surround devices (5.1, 7.1) mostly carry sound in two or
    three of their channels, so averaging all of them would make it 3-4 times quieter than it is: those are
    summed and halved instead, like a stereo downmix."""
    if block.ndim < 2:
        return block.astype(np.float32)
    channels = block.shape[1]
    if channels <= 2:
        return block.mean(axis=1).astype(np.float32)
    return np.clip(block.sum(axis=1) / 2, -1.0, 1.0).astype(np.float32)


def source_id(key):
    """How a source is named in the `sound_sources` setting: "mic", or "out:<device name>"."""
    return "mic" if key[0] == "mic" else f"out:{key[1]}"


def sound_level(sound):
    """The trigger level for one sound: its own, or the main one from the Detection page."""
    return S["sound_levels"].get(sound, S["threshold"])


def judge(scores, source):
    """Of the sounds we trigger on that listen to this source, which stands out most?
    Returns (sound, its score, strength). Strength is the score divided by that sound's trigger level,
    so 1.0 or more is a hit whatever each level is. sound is None if nothing listens to this source."""
    best = (None, 0.0, 0.0)
    for k in S["triggers"]:
        allowed = S["sound_sources"].get(k)
        if k not in scores or (allowed is not None and source not in allowed):
            continue
        strength = scores[k] / max(sound_level(k), 0.01)
        if best[0] is None or strength > best[2]:
            best = (k, scores[k], strength)
    return best


class TriggerWindow:
    """Fires when ~75% of the last `need` windows were hits, so one quiet breath in the middle of a
    laugh doesn't reset it."""

    def __init__(self):
        self.recent = deque()

    def clear(self):
        self.recent.clear()

    def feed(self, hit, need):
        """hit: the sound heard in this window, or None. Returns the sound heard most when it fires."""
        need = max(1, need)
        self.recent.append(hit)
        while len(self.recent) > need:
            self.recent.popleft()
        hits = [s for s in self.recent if s]
        if len(self.recent) == need and self.recent[-1] and len(hits) >= math.ceil(need * 0.75):
            self.recent.clear()
            return Counter(hits).most_common(1)[0][0]
        return None


class Engine(QObject):
    laugh = Signal(object, str)         # source key ("mic", name) or ("out", name), sound key ("cheering")
    group = Signal(object, str, list)   # a group laugh: source key, sound key, the other sources laughing too
    devices = Signal(list, list, str)   # microphones, outputs, default output

    def __init__(self):
        super().__init__()
        self.threads = {}    # key -> stop Event
        self.levels = {}     # key -> latest trigger score, or "loading" / "error"
        self.sound = {}      # key -> (which sound that score is for, its raw score)
        self.heard = {}      # key -> (top sound, volume)
        self.volume = {}     # key -> loudness (RMS) of the last 50 ms, for the meters
        self.scores = {}     # key -> every sound's latest score, e.g. {"laughter": 0.4, "cheering": 0.1}
        self.activity = {}   # key -> last time the score was above the keep-alive level
        self.near = {}       # key -> last time the score was above the group-laugh level
        self.alive = {}      # key -> last time (monotonic) its thread got audio or tried to start
        self.broken = {}     # key -> when (time.time()) it started failing; gone again once it works
        self.gated = False   # True while waiting for a game: keep recording, but don't classify
        self.voice = None    # voice.VoiceCommands, fed the mic's audio
        self.discord = None  # discord.Discord: who is talking in voice chat
        self.left_out = {}   # key -> (when, who): a laugh that didn't count because of who was talking

    # ----- sources -----
    def wanted(self):
        if not S["running"]:
            return set()
        keys = {("out", n) for n in (S["outputs"] or [])}
        if S["listen_mic"]:
            keys.add(("mic", S["mic_device"]))
        return keys

    def sync(self):
        wanted = self.wanted()
        for key in list(self.threads):
            if key not in wanted:
                self.threads.pop(key).set()
                for d in (self.levels, self.sound, self.heard, self.activity, self.volume, self.scores, self.near,
                          self.alive, self.broken):
                    d.pop(key, None)
        for key in wanted - set(self.threads):
            stop = threading.Event()
            self.threads[key] = stop
            threading.Thread(target=self._listen, args=(key, stop), daemon=True,
                             name=f"listen-{key[0]}-{short_name(key[1])}").start()

    def resting(self, key):
        """While waiting for a game there's nothing to listen for, so this source's stream is closed. The mic
        is kept while a popup is up, for "don't clip"."""
        if not self.gated:
            return False
        return not (key[0] == "mic" and self.voice is not None and self.voice.active)

    def restart_stalled(self):
        """A recorder can hang without an error (a device vanishing mid-read, sleep/wake). Give any source that
        has been silent for STALL_SECONDS a new thread; the stuck one is left to die. Returns the keys restarted."""
        now = time.monotonic()
        stalled = [k for k in list(self.threads) if now - self.alive.get(k, now) > STALL_SECONDS]
        for key in stalled:
            log.warning("[%s] no audio for %d s, restarting it", short_name(key[1]) or "mic", STALL_SECONDS)
            self.threads.pop(key).set()
            self.alive.pop(key, None)
            self.broken.setdefault(key, time.time())
            self.levels[key] = "error"
        if stalled:
            self.sync()
        return stalled

    def problems(self, after=10):
        """Sources that have been failing for more than `after` seconds (unplugged, or in use elsewhere)."""
        now = time.time()
        return [k for k, t in list(self.broken.items()) if k in self.threads and now - t >= after]

    def stop_all(self):
        for stop in self.threads.values():
            stop.set()
        self.threads.clear()

    def refresh_devices(self):
        def worker():
            try:
                sc = get_soundcard()
                mics = [m.name for m in sc.all_microphones()]
                spks = [s.name for s in sc.all_speakers()]
                try:
                    default = sc.default_speaker().name
                except Exception:
                    default = ""
            except Exception as e:
                log.warning("Couldn't list audio devices: %s", e)
                mics, spks, default = [], [], ""
            self.devices.emit(mics, spks, default)
        threading.Thread(target=worker, daemon=True, name="devices").start()

    # ----- state for the UI -----
    def last_activity(self):
        """When anything we're listening to last sounded like laughing."""
        return max((t for k, t in list(self.activity.items()) if k in self.threads), default=0.0)

    def laughing(self, now=None):
        """True while anything is laughing, allowing short pauses (pause tolerance)."""
        return (now or time.time()) - self.last_activity() <= S["pause_tolerance"]

    def together(self, key, now=None):
        """The other sources that sounded like laughing in the last GROUP_WINDOW seconds, if they make this a
        group laugh: your mic plus at least one PC output (two outputs could just be the same audio twice, like
        Wave Link's monitor mix)."""
        now = now or time.time()
        others = [k for k, t in list(self.near.items())
                  if k != key and k in self.threads and k[0] != key[0] and now - t <= GROUP_WINDOW]
        return others

    def max_level(self):
        vals = [v for k, v in list(self.levels.items()) if k in self.threads and isinstance(v, float)]
        return max(vals, default=0.0)

    def counted(self, key, scores, now=None):
        """judge(), minus what doesn't count because of who was talking. Voice chat is one mixed stream, so a
        sound there could be anyone's: if Discord says the only people making a sound were ones that sound is
        switched off for, it's dropped and the next sound gets its turn (someone with laughter off can still
        set off screaming). Returns (sound, score, strength) like judge(); strength 0 when nothing is left."""
        source = source_id(key)
        best = judge(scores, source)
        if best[2] < KEEP_RATIO or self.discord is None or not S["discord_on"]:
            return best
        from . import discord
        if discord.source_key() != key:
            return best
        first, scores = best, dict(scores)
        while best[0] is not None and best[2] >= KEEP_RATIO:
            who = self.discord.left_out(best[0], now=now)
            if not who:
                return best
            when = now or time.time()
            if best[2] >= 1 and when - self.left_out.get(key, (0.0, ""))[0] > 5:
                log.info("[%s] %s left out: only %s was talking", short_name(key[1]), best[0], who)
            self.left_out[key] = (when, who)
            scores.pop(best[0])
            best = judge(scores, source)
        return best if best[0] is not None else (first[0], first[1], 0.0)

    # ----- worker -----
    def _listen(self, key, stop):
        kind, name = key
        label = short_name(name) or "mic"
        classifier = None
        last_error = None
        while not stop.is_set():
            self.alive[key] = time.monotonic()
            if self.resting(key):
                # waiting for a game: don't hold a recording stream open (an open stream keeps the Windows
                # audio engine working for us even when we throw the audio away)
                self.levels[key] = 0.0
                self.heard[key] = ("paused", 0.0)
                self.volume[key] = 0.0
                self.scores.pop(key, None)
                stop.wait(0.25)
                continue
            try:
                sc = get_soundcard()
                if classifier is None:
                    self.levels[key] = "loading"
                    classifier = make_classifier()
                if kind == "mic":
                    dev = (next((m for m in sc.all_microphones() if m.name == name), None)
                           if name else sc.default_microphone())
                else:
                    spk = next((s for s in sc.all_speakers() if s.name == name), None)
                    dev = sc.get_microphone(id=spk.id, include_loopback=True) if spk else None
                if dev is None:
                    raise RuntimeError("device not found")
            except Exception as e:
                error = f"{type(e).__name__} {e}"
                if error != last_error:              # say it once, not every 3 s while it's unplugged
                    log.warning("[%s] couldn't start: %s", label, error)
                    last_error = error
                if not stop.is_set():
                    self.levels[key] = "error"
                    self.broken.setdefault(key, time.time())
                stop.wait(3)
                continue

            log.info("listening on: %s", dev.name)
            last_error = None
            follow_default = kind == "mic" and not name
            checked = time.monotonic()
            window = np.zeros(SR, dtype=np.float32)
            chunk_n = int(SR * CHUNK)
            per_hop = round(HOP / CHUNK)
            chunks = 0
            trigger = TriggerWindow()
            group = TriggerWindow()        # the same, with the lower group-laugh bar
            near_logged = 0.0
            try:
                with dev.recorder(samplerate=SR) as rec:
                    while not stop.is_set():
                        # read in small chunks so the loudness meter moves smoothly; classify every HOP
                        block = rec.record(numframes=chunk_n)
                        mono = downmix(block)
                        window = np.concatenate([window[len(mono):], mono])
                        self.volume[key] = float(np.sqrt(np.mean(mono ** 2)))
                        self.alive[key] = time.monotonic()
                        self.broken.pop(key, None)
                        if follow_default and self.alive[key] - checked > DEFAULT_CHECK:
                            checked = self.alive[key]
                            if sc.default_microphone().id != dev.id:
                                log.info("[%s] Windows' default microphone changed", label)
                                break
                        if kind == "mic" and self.voice is not None:
                            self.voice.feed(mono, self.gated)
                        chunks += 1
                        if chunks % per_hop:
                            continue
                        vol = float(np.sqrt(np.mean(window[-chunk_n * per_hop:] ** 2)))

                        if self.resting(key):
                            log.info("[%s] resting until a game is in front", label)
                            break
                        if self.gated:                 # the mic stays open for "don't clip" while a popup is up
                            self.levels[key] = 0.0
                            self.heard[key] = ("paused", vol)
                            self.scores.pop(key, None)
                            trigger.clear()
                            group.clear()
                            continue
                        if float(np.sqrt(np.mean(window ** 2))) < S["silence_level"]:
                            self.levels[key] = 0.0
                            self.heard[key] = ("silence", vol)
                            self.scores.pop(key, None)
                            trigger.clear()
                            group.clear()
                            continue

                        scores, top = classify(classifier, window)
                        if stop.is_set():
                            break
                        sound, score, strength = self.counted(key, scores)
                        self.levels[key] = strength * S["threshold"]    # meters show every sound against one tick
                        self.sound[key] = (sound, score)
                        self.scores[key] = scores
                        self.heard[key] = (top, vol)
                        if strength >= KEEP_RATIO:
                            self.activity[key] = time.time()
                        if strength >= GROUP_RATIO:
                            self.near[key] = time.time()
                        if S["group_laughs"]:
                            together = group.feed(sound if strength >= GROUP_RATIO else None,
                                                  round(S["min_laugh"] / 2 / HOP))
                            others = self.together(key) if together else []
                            if together and not others and time.time() - near_logged > 20:
                                near_logged = time.time()      # for tuning: this source was ready, who wasn't?
                                rest = ", ".join(f"{short_name(k[1]) or k[0]} {v / max(S['threshold'], 0.01):.2f}"
                                                 for k, v in list(self.levels.items())
                                                 if k != key and isinstance(v, float))
                                log.info("[%s] %s at %.2f, but no group: %s", label, together, strength,
                                         rest or "no other source")
                            if others:
                                log.info("[%s] group %s with %s (score %.2f)", label, together,
                                         ", ".join(short_name(k[1]) or k[0] for k in others), score)
                                trigger.clear()
                                self.group.emit(key, together, others)
                                continue
                        heard = trigger.feed(sound if strength >= 1 else None, round(S["min_laugh"] / HOP))
                        if heard:
                            log.info("[%s] %s (score %.2f)", label, heard, score)
                            self.laugh.emit(key, heard)
            except Exception as e:
                log.warning("[%s] audio stopped: %s %s", label, type(e).__name__, e)
                if not stop.is_set():
                    self.levels[key] = "error"
                    self.broken.setdefault(key, time.time())
                stop.wait(2)
