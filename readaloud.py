#!/usr/bin/env python3
"""
readaloud — EPUB/TXT reader with multi-backend neural TTS
Backends: edge-tts, azure (online), kokoro, piper, f5-tts (offline)
Deps: ebooklib + edge-tts (pip, in the venv), ffmpeg/ffplay; mpv optional (preferred player); Azure needs only a key
Usage: readaloud [file]   or just `readaloud` for file picker
       readaloud --debug  to start with debug overlay on
       readaloud --gen-lexicon book.epub  build pronunciation entries from a book (same as the L key)

Reading Scenarios (auto-selected by panel visibility):
  Scenario 1 — both panels visible     → 1 bordered reading column (tight space)
  Scenario 2 — exactly one panel       → 2 snake-flow columns
  Scenario 3 — neither panel visible   → 3 snake-flow columns (maximum space)
"""

import os, sys, re, json, shutil, subprocess, tempfile, threading, time, signal
import curses, logging, importlib.util, urllib.request, urllib.error, urllib.parse
import bisect, queue, socket, posixpath
from itertools import accumulate
from logging.handlers import RotatingFileHandler
from pathlib import Path
from html.parser import HTMLParser
from typing import Dict, List, Optional, Tuple
from xml.sax.saxutils import escape as _xml_escape

# ─── Logging (debug file, never pollutes curses) ──────────────────────────────

LOG_PATH = Path.home() / ".config" / "readaloud" / "debug.log"
LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
# Rotating so a long listening session can't grow debug.log without bound
# (1 MB, one backup: debug.log.1).
_log_handler = RotatingFileHandler(str(LOG_PATH), maxBytes=1_000_000,
                                   backupCount=1, encoding="utf-8")
_log_handler.setFormatter(logging.Formatter(
    "%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S"))
logging.basicConfig(level=logging.DEBUG, handlers=[_log_handler])
log = logging.getLogger("readaloud")

# ─── Config paths ─────────────────────────────────────────────────────────────

CONFIG_DIR  = Path.home() / ".config" / "readaloud"
VOICES_DIR  = CONFIG_DIR / "voices"
MODELS_DIR  = CONFIG_DIR / "models"
CONFIG_PATH = CONFIG_DIR / "config.json"

for _d in (CONFIG_DIR, VOICES_DIR, MODELS_DIR):
    _d.mkdir(parents=True, exist_ok=True)

# ─── Backend system ───────────────────────────────────────────────────────────

class BaseTTSBackend:
    """Shared interface all TTS engines implement."""
    def generate_chunk(self, text: str, voice: str, speed: float, output_path: str) -> bool:
        raise NotImplementedError


class _CooldownMixin:
    """Failure pause shared by the online backends (Edge TTS, Azure TTS).
    After a hard failure (auth / quota / rate limit / network) the backend is
    paused for COOLDOWN_SECS so preload workers and chapter changes fail fast
    instead of hammering a service that is refusing us; the player uses the
    pause to fall back to an offline engine."""
    COOLDOWN_SECS    = 120
    LABEL            = "TTS"
    _cooldown_until  = 0.0
    _cooldown_reason = ""

    # last_error is per *thread*: the live player thread and the preload
    # workers share one backend object, and a worker that merely hit the
    # cooldown used to overwrite the live thread's real failure reason
    # ("paused 117s after: HTTP 429" instead of the actual error).
    @property
    def last_error(self) -> str:
        tl = self.__dict__.get("_err_tl")
        return getattr(tl, "value", "") if tl is not None else ""

    @last_error.setter
    def last_error(self, value: str):
        tl = self.__dict__.setdefault("_err_tl", threading.local())
        tl.value = value

    def in_cooldown(self) -> bool:
        return time.time() < self._cooldown_until

    def cooldown_remaining(self) -> int:
        return max(0, int(self._cooldown_until - time.time() + 0.999))

    def _trip(self, reason: str):
        self._cooldown_until  = time.time() + self.COOLDOWN_SECS
        self._cooldown_reason = reason
        log.warning("%s paused for %ds: %s", self.LABEL, self.COOLDOWN_SECS, reason)


# ─── Edge TTS endpoint workaround (rany2/edge-tts issue #490 / PR #491) ───────
# Microsoft moved Edge's Read Aloud synthesis from speech.platform.bing.com to
# api.msedgeservices.com, so edge-tts 7.2.8 gets HTTP 403 on the handshake.
# Until upstream releases PR #491 we mirror exactly what that PR changes —
# WSS_URL only — by patching the library's constant at runtime, in memory only
# (nothing inside the venv is edited).  Everything else stays legacy on
# purpose, as in the PR: the legacy token (sent as Ocp-Apim-Subscription-Key),
# the legacy Sec-MS-GEC / Sec-MS-GEC-Version and the legacy User-Agent headers
# are accepted by the new host, and VOICE_LIST still answers on the old one.
# The patch only applies to edge-tts <= EDGE_PATCH_MAX_VERSION; once you
# upgrade to a newer release (presumably the upstream fix) it switches itself
# off so it can never override the real solution.
#   READALOUD_EDGE_PATCH=0      disable the patch
#   READALOUD_EDGE_PATCH=force  apply it regardless of edge-tts version
EDGE_NEW_BASE_URL   = "api.msedgeservices.com/tts/cognitiveservices"
EDGE_FALLBACK_TOKEN = "6A5AA1D4EAFF4E9FB37E23D68491D6F4"

EDGE_PATCH_MAX_VERSION = (7, 2, 8)

_edge_patched    = False
_edge_patch_skip = False
_edge_patch_lock = threading.Lock()


def _edge_tts_version() -> tuple:
    """Installed edge-tts version as a tuple, or () if it can't be determined."""
    try:
        from importlib.metadata import version
        return tuple(int(p) for p in re.findall(r"\d+", version("edge-tts"))[:3])
    except Exception:
        return ()


def _apply_edge_patch() -> bool:
    """Point edge_tts at the new endpoint. Idempotent and thread-safe.
    Patches every already-imported edge_tts submodule that bound the old
    constants via `from .constants import ...` (e.g. edge_tts.communicate).
    Returns True when the patch is active."""
    global _edge_patched, _edge_patch_skip
    mode = os.environ.get("READALOUD_EDGE_PATCH", "auto").strip().lower()
    if mode in ("0", "off", "false", "no"):
        return False
    with _edge_patch_lock:
        if _edge_patched:
            return True
        if _edge_patch_skip and mode != "force":
            return False
        try:
            import edge_tts  # noqa: F401
            import edge_tts.constants as _C
        except ImportError:
            return False
        if mode != "force":
            ver = _edge_tts_version()
            if ver and ver > EDGE_PATCH_MAX_VERSION:
                _edge_patch_skip = True
                log.info("EdgeTTS endpoint patch skipped: edge-tts %s is newer than %s",
                         ".".join(map(str, ver)), ".".join(map(str, EDGE_PATCH_MAX_VERSION)))
                return False

        token = getattr(_C, "TRUSTED_CLIENT_TOKEN", EDGE_FALLBACK_TOKEN)
        # communicate.py appends &ConnectionId=..&Sec-MS-GEC=..&Sec-MS-GEC-Version=..
        # to WSS_URL, so it must already end in a query string.
        new_wss = (f"wss://{EDGE_NEW_BASE_URL}/websocket/v1"
                   f"?Ocp-Apim-Subscription-Key={token}")

        # Patch every already-imported edge_tts module that bound the old
        # constant via `from .constants import WSS_URL` (e.g. communicate).
        patched_mods = 0
        for mod_name, mod in list(sys.modules.items()):
            if mod is None or not (mod_name == "edge_tts" or mod_name.startswith("edge_tts.")):
                continue
            if hasattr(mod, "WSS_URL"):
                try:
                    setattr(mod, "WSS_URL", new_wss)
                    patched_mods += 1
                except Exception:
                    pass

        _edge_patched = True
        log.info("EdgeTTS endpoint patch applied (%d modules) -> %s",
                 patched_mods, new_wss)
        return True


class EdgeTTSBackend(_CooldownMixin, BaseTTSBackend):
    """Microsoft Edge neural TTS — uses edge_tts Python API for WordBoundary timing.
    Falls back to CLI subprocess if the import is unavailable.
    generate_chunk_with_timing() returns (success, [(audio_secs, char_offset, word_len), ...]).

    Failure handling:
      * last_error holds a short human-readable reason (never the raw URL).
      * Transient errors (e.g. NoAudioReceived) are retried once.
      * Hard failures (HTTP 401/403/429/503 or a connection-level error) pause
        the backend for COOLDOWN_SECS so preload workers and chapter changes
        fail fast instead of hammering a service that is refusing us.  The
        player uses this to fall back to an offline engine.
    """

    LABEL         = "EdgeTTS"
    COOLDOWN_SECS = 120
    MAX_ATTEMPTS  = 2
    HARD_STATUSES = (401, 403, 429, 503)
    RATE_LIMIT_BACKOFF = 3.0     # seconds to wait before the one retry after a 429

    def __init__(self):
        self.last_error       = ""
        self._cooldown_until  = 0.0
        self._cooldown_reason = ""

    @staticmethod
    def _describe(exc: Exception) -> str:
        status = getattr(exc, "status", None)
        if status in (401, 403):
            return f"HTTP {status} — refused by Microsoft (endpoint/token changed or IP blocked)"
        if status == 429:
            return "HTTP 429 — rate limited by Microsoft"
        if status:
            return f"HTTP {status} from Microsoft"
        return f"{type(exc).__name__}: {exc}"

    def generate_chunk(self, text: str, voice: str, speed: float, output_path: str) -> bool:
        ok, _ = self.generate_chunk_with_timing(text, voice, speed, output_path)
        return ok

    def _generate_via_cli(self, text: str, voice: str, output_path: str) -> tuple:
        """CLI fallback — no word events; _build_timing_map used by caller."""
        try:
            subprocess.run(
                ["pipx", "run", "edge-tts",
                 "--voice", voice, "--text", text, "--write-media", output_path],
                check=True, capture_output=True, timeout=60)
            return True, []
        except Exception as e:
            tail = ""
            err = getattr(e, "stderr", None)
            if err:
                lines = err.decode("utf-8", errors="replace").strip().splitlines()
                if lines:
                    tail = f" — {lines[-1]}"
            self.last_error = f"CLI: {type(e).__name__}{tail}"[:160]
            log.error("EdgeTTS CLI error: %s", e)
            return False, []

    def generate_chunk_with_timing(self, text: str, voice: str, speed: float,
                                    output_path: str) -> tuple:
        """Returns (success, timing_map).
        timing_map is [(audio_time_secs, char_offset_in_text, word_len), ...] sorted by time.

        The edge_tts Python library WordBoundary chunk has keys:
            type, offset (100ns ticks), duration (100ns), text (word string)
        It does NOT have text_offset — we recover char position by scanning
        forward through the input text, matching each word in sequence.

        Falls back to CLI (no timing data → duration-map fallback) if import fails.
        """
        self.last_error = ""

        # Edge is paused after a recent hard failure — fail fast, no request.
        if self.in_cooldown():
            self.last_error = (f"paused {self.cooldown_remaining()}s after: "
                               f"{self._cooldown_reason}")
            return False, []

        try:
            import asyncio
            import edge_tts
        except ImportError:
            log.debug("edge_tts library not available, falling back to CLI")
            return self._generate_via_cli(text, voice, output_path)

        # Redirect the library to Microsoft's new endpoint (issue #490).
        _apply_edge_patch()

        # ── Library path: true word-level timing ─────────────────────────────
        timing_map: List[tuple] = []

        async def _stream():
            communicate = edge_tts.Communicate(text, voice)
            audio_bytes = bytearray()
            search_pos = 0   # scan cursor in `text`
            async for chunk in communicate.stream():
                if chunk["type"] == "audio":
                    audio_bytes.extend(chunk["data"])
                elif chunk["type"] == "WordBoundary":
                    audio_secs = chunk["offset"] / 10_000_000.0
                    word = chunk.get("text", "")
                    if word:
                        # Find this word's position in text, scanning forward
                        # from where we last matched to stay in sequence.
                        idx = text.find(word, search_pos)
                        if idx == -1:
                            # Case-insensitive fallback
                            idx = text.lower().find(word.lower(), search_pos)
                        if idx != -1:
                            timing_map.append((audio_secs, idx, len(word)))
                            search_pos = idx + len(word)
                        else:
                            # Word not found (punctuation artefact) — use last pos
                            timing_map.append((audio_secs, search_pos, 0))
            with open(output_path, "wb") as f:
                f.write(audio_bytes)

        for attempt in range(1, self.MAX_ATTEMPTS + 1):
            timing_map.clear()
            if attempt > 1 and self.in_cooldown():
                # another thread tripped the pause while we were backing off
                self.last_error = (f"paused {self.cooldown_remaining()}s after: "
                                   f"{self._cooldown_reason}")
                return False, []
            try:
                asyncio.run(_stream())
                log.debug("EdgeTTS WB: %d word events, %d chars", len(timing_map), len(text))
                return True, list(timing_map)
            except Exception as e:
                self.last_error = self._describe(e)[:160]
                log.error("EdgeTTS stream error (attempt %d/%d): %s",
                          attempt, self.MAX_ATTEMPTS, self.last_error)
                log.debug("EdgeTTS raw exception: %r", e)
                status = getattr(e, "status", None)
                if status == 429 and attempt < self.MAX_ATTEMPTS:
                    # Often a momentary throttle — back off once before pausing
                    # the whole engine for COOLDOWN_SECS.
                    time.sleep(self.RATE_LIMIT_BACKOFF)
                    continue
                if status in self.HARD_STATUSES or isinstance(e, OSError):
                    self._trip(self.last_error)
                    return False, []
                if attempt < self.MAX_ATTEMPTS:
                    time.sleep(1.0)
        return False, []


# ─── Azure AI Speech (REST) ───────────────────────────────────────────────────
# Official Azure text-to-speech over plain HTTPS — stdlib only, no SDK needed.
# Credentials are never stored in config.json or the log:
#   env   AZURE_SPEECH_KEY + AZURE_SPEECH_REGION      (win over the file)
#   file  ~/.config/readaloud/azure.json  {"key": "...", "region": "eastus"}
AZURE_CFG_PATH      = CONFIG_DIR / "azure.json"
AZURE_OUTPUT_FORMAT = "audio-24khz-96kbitrate-mono-mp3"
_AZURE_REGION_RE    = re.compile(r"^[a-z0-9]{3,32}$")
_AZURE_VOICE_RE     = re.compile(r"^[A-Za-z0-9-]+$")


def azure_credentials() -> tuple:
    """(key, region) from env vars, then azure.json. Either part is "" when
    missing; a region that is not a plain identifier is treated as missing so
    it can never be spliced into the request URL."""
    key    = os.environ.get("AZURE_SPEECH_KEY", "").strip()
    region = os.environ.get("AZURE_SPEECH_REGION", "").strip().lower()
    if (not key or not region) and AZURE_CFG_PATH.exists():
        try:
            data   = json.loads(AZURE_CFG_PATH.read_text())
            key    = key    or str(data.get("key", "")).strip()
            region = region or str(data.get("region", "")).strip().lower()
        except Exception as e:
            log.warning("azure.json unreadable: %s", e)
    if region and not _AZURE_REGION_RE.match(region):
        log.warning("Azure region %r is not a plain region id (e.g. eastus) — ignored", region)
        region = ""
    return key, region


# ─── Azure free-tier quota tracking ───────────────────────────────────────────
# The F0 (free) Speech tier allows 500,000 neural characters per calendar month.
# Azure's REST API does not report remaining quota, so readaloud keeps a local
# counter of every character it sends (preload workers included) in
# ~/.config/readaloud/azure_usage.json.  It resets when the UTC month changes
# and drives the warning shown in the footer while Azure is the active engine.
#   env   AZURE_SPEECH_QUOTA                     (wins over the file)
#   file  azure.json  {"quota": 500000}          (0 disables the warning)
AZURE_USAGE_PATH    = CONFIG_DIR / "azure_usage.json"
AZURE_DEFAULT_QUOTA = 500_000
AZURE_WARN_FRAC     = 0.80     # footer warning from here
AZURE_CRIT_FRAC     = 0.95     # warning turns red from here
_MONTH_ABBR = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
               "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _azure_quota_setting() -> int:
    """Monthly character quota: env, then azure.json, else the free-tier default.
    0 means "no limit" (paid tier) and disables the footer warning."""
    raw = os.environ.get("AZURE_SPEECH_QUOTA", "").strip()
    if not raw and AZURE_CFG_PATH.exists():
        try:
            val = json.loads(AZURE_CFG_PATH.read_text()).get("quota")
            raw = "" if val is None else str(val).strip()
        except Exception as e:
            log.warning("azure.json unreadable for quota: %s", e)
    if not raw:
        return AZURE_DEFAULT_QUOTA
    try:
        return max(0, int(raw.replace(",", "").replace("_", "")))
    except ValueError:
        log.warning("Azure quota %r is not a number — using %d", raw, AZURE_DEFAULT_QUOTA)
        return AZURE_DEFAULT_QUOTA


def _next_month_label() -> str:
    """'1 Nov' style label for the first day of the next UTC month."""
    mon = time.gmtime().tm_mon          # 1..12 → next month's abbr is index mon % 12
    return f"1 {_MONTH_ABBR[mon % 12]}"


class AzureUsage:
    """Thread-safe local counter of Azure characters used this (UTC) month."""

    def __init__(self):
        self._lock  = threading.Lock()
        self.quota  = _azure_quota_setting()
        self._month = self._this_month()
        self._chars = 0
        self._load()

    @staticmethod
    def _this_month() -> str:
        return time.strftime("%Y-%m", time.gmtime())

    def _roll(self):
        m = self._this_month()
        if m != self._month:
            self._month, self._chars = m, 0

    def _load(self):
        try:
            if AZURE_USAGE_PATH.exists():
                data = json.loads(AZURE_USAGE_PATH.read_text())
                if data.get("month") == self._month:
                    self._chars = max(0, int(data.get("chars", 0)))
        except Exception as e:
            log.warning("azure_usage.json unreadable (%s) — counting from 0", e)

    def _save(self):
        try:
            tmp = AZURE_USAGE_PATH.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"month": self._month, "chars": self._chars}))
            os.replace(tmp, AZURE_USAGE_PATH)
        except OSError as e:
            log.warning("azure_usage.json not saved: %s", e)

    def add(self, n: int):
        if n <= 0:
            return
        with self._lock:
            self._roll()
            before = self._chars
            self._chars += n
            self._save()
            if self.quota and before < self.quota * AZURE_WARN_FRAC <= self._chars:
                log.warning("Azure usage passed %d%% of quota: %d/%d chars",
                            int(AZURE_WARN_FRAC * 100), self._chars, self.quota)

    def snapshot(self) -> tuple:
        """(chars_used_this_month, quota) — cheap, no disk access."""
        with self._lock:
            self._roll()
            return self._chars, self.quota


_azure_usage: Optional[AzureUsage] = None
_azure_usage_lock = threading.Lock()


def get_azure_usage() -> AzureUsage:
    global _azure_usage
    with _azure_usage_lock:
        if _azure_usage is None:
            _azure_usage = AzureUsage()
        return _azure_usage


class AzureTTSBackend(_CooldownMixin, BaseTTSBackend):
    """Azure AI Speech neural TTS via the REST endpoint (SSML in, MP3 out).
    The REST API has no word-boundary events, so highlighting uses the
    duration-based sentence timing map like the offline engines.

    Failure handling mirrors Edge TTS:
      * last_error holds a short human-readable reason (never the key).
      * HTTP 401/403/429 or a network error pause the backend for
        COOLDOWN_SECS; the player then falls back to an offline engine.
      * 5xx / empty audio are retried once; other 4xx fail immediately.
    """
    LABEL         = "AzureTTS"
    MAX_ATTEMPTS  = 2
    HARD_STATUSES = (401, 403, 429)
    TIMEOUT       = 60

    def __init__(self):
        self.last_error = ""

    @staticmethod
    def _describe(code: int) -> str:
        return {
            400: "HTTP 400 — request rejected (bad voice name or text?)",
            401: "HTTP 401 — key rejected (wrong key or region?)",
            403: "HTTP 403 — forbidden (quota exhausted or resource disabled?)",
            429: "HTTP 429 — rate limited by Azure",
        }.get(code, f"HTTP {code} from Azure")

    def generate_chunk(self, text: str, voice: str, speed: float, output_path: str) -> bool:
        self.last_error = ""
        if self.in_cooldown():
            self.last_error = (f"paused {self.cooldown_remaining()}s after: "
                               f"{self._cooldown_reason}")
            return False
        key, region = azure_credentials()
        if not key or not region:
            self.last_error = ("no credentials — set AZURE_SPEECH_KEY and "
                               "AZURE_SPEECH_REGION or fill azure.json")
            return False
        if not voice or not _AZURE_VOICE_RE.match(voice):
            self.last_error = f"invalid voice name: {voice!r}"
            return False

        lang = "-".join(voice.split("-")[:2]) or "en-US"
        ssml = (f"<speak version='1.0' xml:lang='{lang}'>"
                f"<voice name='{voice}'>{_xml_escape(text)}</voice></speak>")
        req = urllib.request.Request(
            f"https://{region}.tts.speech.microsoft.com/cognitiveservices/v1",
            data=ssml.encode("utf-8"), method="POST",
            headers={"Ocp-Apim-Subscription-Key": key,
                     "Content-Type": "application/ssml+xml",
                     "X-Microsoft-OutputFormat": AZURE_OUTPUT_FORMAT,
                     "User-Agent": "readaloud"})

        for attempt in range(1, self.MAX_ATTEMPTS + 1):
            try:
                with urllib.request.urlopen(req, timeout=self.TIMEOUT) as resp:
                    audio = resp.read()
                if not audio:
                    raise ValueError("empty audio response")
                with open(output_path, "wb") as f:
                    f.write(audio)
                get_azure_usage().add(len(text))     # billed characters (local counter)
                return True
            except urllib.error.HTTPError as e:
                self.last_error = self._describe(e.code)
                try:
                    body = e.read().decode("utf-8", errors="replace").strip()[:160]
                except Exception:
                    body = ""
                log.error("AzureTTS HTTP %s (attempt %d/%d) %s",
                          e.code, attempt, self.MAX_ATTEMPTS, body)
                if e.code in self.HARD_STATUSES:
                    self._trip(self.last_error)
                    return False
                if e.code < 500:
                    return False     # 400/415/... will not improve on retry
            except OSError as e:     # URLError, timeouts, connection resets
                self.last_error = f"network: {e}"[:160]
                log.error("AzureTTS network error: %s", e)
                self._trip(self.last_error)
                return False
            except Exception as e:
                self.last_error = f"{type(e).__name__}: {e}"[:160]
                log.error("AzureTTS error (attempt %d/%d): %s",
                          attempt, self.MAX_ATTEMPTS, e)
            if attempt < self.MAX_ATTEMPTS:
                time.sleep(1.0)
        return False


class KokoroBackend(BaseTTSBackend):
    """Kokoro offline TTS — fast, high-quality CPU inference.
    Tries in order:
      1. native 'kokoro' (hexgrad, KPipeline) — requires Python <3.13
      2. 'pykokoro' (pure-Python ONNX, no version cap) — build_pipeline API
      3. CLI fallback
    Pipeline is cached per (voice, speed) so ONNX loads once per session.
    last_error is set on failure so callers can surface the real message.
    """
    def __init__(self):
        self.last_error = ""
        self._pykokoro_pipeline = None   # cached pykokoro pipeline
        self._pykokoro_key      = None   # (voice, speed) key for cache

    def _get_pykokoro_pipeline(self, voice: str, speed: float):
        """Return a cached pykokoro pipeline, rebuilding only when voice/speed changes."""
        key = (voice, speed)
        if self._pykokoro_pipeline is not None and self._pykokoro_key == key:
            return self._pykokoro_pipeline
        from pykokoro import build_pipeline, PipelineConfig, GenerationConfig
        cfg = PipelineConfig(
            voice=voice,
            generation=GenerationConfig(speed=speed),
        )
        pipeline = build_pipeline(config=cfg, eager=True)
        self._pykokoro_pipeline = pipeline
        self._pykokoro_key      = key
        log.info("pykokoro: pipeline built for voice=%s speed=%s", voice, speed)
        return pipeline

    def generate_chunk(self, text: str, voice: str, speed: float, output_path: str) -> bool:
        import traceback as _tb
        self.last_error = ""
        # Playback speed is applied by ffplay's atempo filter (and the timing
        # map divides by it), so synthesise at 1.0 — applying `speed` here too
        # played 1.5x at ~2.25x and skewed the highlight.  It also makes the
        # audio speed-independent, so the preload cache can be shared.
        speed = 1.0

        # 1. Native kokoro (Python <3.13)
        try:
            from kokoro import KPipeline
            import soundfile as sf
            lang_code = "a" if voice.startswith("am_") or voice.startswith("af_") else "b"
            pipeline  = KPipeline(lang_code=lang_code)
            generator = pipeline(text, voice=voice, speed=speed, split_pattern=r"\n+")
            for _, _, audio in generator:
                sf.write(output_path, audio, 24000)
                return True
            self.last_error = "kokoro: generator produced no audio"
            return False
        except ImportError:
            log.debug("kokoro not available, trying pykokoro")
        except Exception as e:
            self.last_error = f"kokoro: {type(e).__name__}: {e}"
            log.error("kokoro (native) error:\n%s", _tb.format_exc())
            return False

        # 2. pykokoro — cached pipeline (ONNX loads once per voice/speed)
        try:
            pipeline = self._get_pykokoro_pipeline(voice, speed)
            result   = pipeline(text)
            result.save_wav(output_path)
            return True
        except ImportError:
            log.debug("pykokoro not available, trying CLI")
        except Exception as e:
            self.last_error = f"pykokoro: {type(e).__name__}: {e}"
            log.error("pykokoro error:\n%s", _tb.format_exc())
            # Invalidate cache on error so next call retries fresh
            self._pykokoro_pipeline = None
            self._pykokoro_key      = None
            return False

        # 3. CLI last resort
        try:
            subprocess.run(
                ["kokoro", "--voice", voice, "--text", text, "--output", output_path],
                check=True, capture_output=True, timeout=120)
            return True
        except Exception as e:
            self.last_error = f"kokoro CLI: {type(e).__name__}: {e}"
            log.error("Kokoro CLI error: %s", e)
            return False


class PiperBackend(BaseTTSBackend):
    """Piper offline TTS — ultra-lightweight ONNX runtime."""
    def generate_chunk(self, text: str, voice: str, speed: float, output_path: str) -> bool:
        model_path = MODELS_DIR / f"{voice}.onnx"
        if not model_path.exists():
            log.error("Piper model not found: %s", model_path)
            return False
        try:
            proc = subprocess.Popen(
                ["piper", "--model", str(model_path), "--output_file", output_path],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL)
            proc.communicate(input=text.encode("utf-8"))
            return proc.returncode == 0
        except Exception as e:
            log.error("Piper error: %s", e)
            return False


# F5-TTS loads its reference clip with torchaudio.load(), which on current
# torchaudio goes through torchcodec and needs shared FFmpeg libs v4-8.
# Systems on FFmpeg 9+ (e.g. rolling Arch) can't satisfy that, so we run the
# F5 CLI through this shim, which swaps in a soundfile-based loader.
F5_SHIM = (
    "import sys, soundfile as sf, torch, torchaudio\n"
    "def _load(uri, *a, **k):\n"
    "    data, sr = sf.read(uri, dtype='float32', always_2d=True)\n"
    "    return torch.from_numpy(data.T.copy()), sr\n"
    "torchaudio.load = _load\n"
    "sys.argv[0] = 'f5-tts_infer-cli'\n"
    "from f5_tts.infer.infer_cli import main\n"
    "main()\n"
)


class F5TTSBackend(BaseTTSBackend):
    """F5-TTS flow-matching voice cloner (slow on CPU, GPU recommended).
    The `voice` argument is the stem of a reference clip in
    ~/.config/readaloud/voices/ — e.g. "ref" → ref.wav (+ optional ref.txt),
    "ref_ryan" → ref_ryan.wav (+ optional ref_ryan.txt).
    last_error carries the tail of the CLI's stderr so the footer and
    debug.log show the real reason a synthesis failed.
    """
    def __init__(self):
        self.last_error = ""

    def generate_chunk(self, text: str, voice: str, speed: float, output_path: str) -> bool:
        self.last_error = ""
        stem = voice or "ref"
        ref_audio = VOICES_DIR / f"{stem}.wav"
        ref_text_file = VOICES_DIR / f"{stem}.txt"
        if not ref_audio.exists():
            self.last_error = f"reference clip not found: {ref_audio.name}"
            log.error("F5-TTS: reference clip not found at %s", ref_audio)
            return False
        use_shim = importlib.util.find_spec("f5_tts") is not None
        if not use_shim and not shutil.which("f5-tts_infer-cli"):
            self.last_error = "f5-tts_infer-cli not on PATH (is ~/.local/bin in PATH?)"
            log.error("F5-TTS: %s", self.last_error)
            return False
        ref_text = ""
        if ref_text_file.exists():
            ref_text = ref_text_file.read_text().strip()
        out_path = Path(output_path)
        out_dir  = out_path.parent
        base = [sys.executable, "-c", F5_SHIM] if use_shim else ["f5-tts_infer-cli"]
        cmd = base + [
               "--ref_audio",   str(ref_audio),
               "--ref_text",    ref_text or "Reference voice sample.",
               "--gen_text",    text,
               "--output_dir",  str(out_dir),
               "--output_file", out_path.name]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=600)
        except subprocess.TimeoutExpired:
            self.last_error = "timed out after 600s (CPU too slow? try a shorter chunk or GPU)"
            log.error("F5-TTS: %s", self.last_error)
            return False
        except Exception as e:
            self.last_error = f"{type(e).__name__}: {e}"[:160]
            log.error("F5-TTS error: %s", e)
            return False

        stderr = r.stderr.decode("utf-8", errors="replace").strip()
        stdout = r.stdout.decode("utf-8", errors="replace").strip()
        if stderr:
            log.debug("F5-TTS stderr (tail):\n%s", "\n".join(stderr.splitlines()[-25:]))
        if r.returncode != 0:
            lines = [l for l in (stderr or stdout).splitlines() if l.strip()]
            tail  = lines[-1] if lines else "no output"
            self.last_error = f"exit {r.returncode}: {tail}"[:160]
            log.error("F5-TTS failed: %s", self.last_error)
            return False
        if out_path.exists():
            return True
        # Older CLI builds ignore --output_file and write out.wav
        legacy_out = out_dir / "out.wav"
        if legacy_out.exists():
            legacy_out.rename(output_path)
            return True
        self.last_error = f"CLI exited 0 but wrote no {out_path.name}"
        log.error("F5-TTS: %s (stdout tail: %s)", self.last_error, stdout[-200:])
        return False


# ─── System scanner ───────────────────────────────────────────────────────────

ENGINE_META: Dict[str, Dict[str, str]] = {
    "edge-tts": {
        "label": "Edge TTS",
        "type":  "online",
        "note":  "Microsoft neural voices (needs internet)",
        "ext":   ".mp3",
    },
    "azure": {
        "label": "Azure TTS",
        "type":  "online",
        "note":  "Azure AI Speech (needs key + region — see README)",
        "ext":   ".mp3",
    },
    "kokoro": {
        "label": "Kokoro",
        "type":  "offline",
        "note":  "Fast, high-quality CPU engine",
        "ext":   ".wav",
    },
    "piper": {
        "label": "Piper",
        "type":  "offline",
        "note":  "Ultra-light ONNX, needs model in ~/.config/readaloud/models/",
        "ext":   ".wav",
    },
    "f5-tts": {
        "label": "F5-TTS",
        "type":  "offline",
        "note":  "Voice cloner — slow on CPU, needs a .wav in ~/.config/readaloud/voices/",
        "ext":   ".wav",
    },
}


class SystemScanner:
    """Runs once at startup; discovers which TTS backends are usable."""

    @staticmethod
    def scan() -> Dict[str, bool]:
        status: Dict[str, bool] = {k: False for k in ENGINE_META}

        if not (shutil.which("ffmpeg") and shutil.which("ffplay")):
            log.warning("ffmpeg/ffplay missing — no audio possible")
            return status

        # edge-tts: pipx available or direct import
        try:
            import edge_tts  # noqa: F401
            status["edge-tts"] = True
        except ImportError:
            if shutil.which("edge-tts") or shutil.which("pipx"):
                status["edge-tts"] = True

        # kokoro — accepts native kokoro, pykokoro (Python 3.13+ ONNX wrapper), or CLI
        try:
            import kokoro  # noqa: F401
            status["kokoro"] = True
        except ImportError:
            try:
                import pykokoro  # noqa: F401
                status["kokoro"] = True
            except ImportError:
                if shutil.which("kokoro"):
                    status["kokoro"] = True

        # piper
        if shutil.which("piper"):
            status["piper"] = True
        else:
            try:
                import piper  # noqa: F401
                status["piper"] = True
            except ImportError:
                pass

        # f5-tts
        if shutil.which("f5-tts_infer-cli") or shutil.which("f5-tts"):
            status["f5-tts"] = True
        else:
            try:
                import f5_tts  # noqa: F401
                status["f5-tts"] = True
            except ImportError:
                pass

        # azure — pure HTTPS, so "available" means credentials are configured
        _akey, _aregion = azure_credentials()
        status["azure"] = bool(_akey and _aregion)

        log.info("Scanner: %s", {k: v for k, v in status.items()})
        return status


class MasterPlaybackManager:
    """Routes synthesis calls to the active backend."""

    def __init__(self):
        self.availability = SystemScanner.scan()
        self._backends: Dict[str, BaseTTSBackend] = {
            "edge-tts": EdgeTTSBackend(),
            "azure":    AzureTTSBackend(),
            "kokoro":   KokoroBackend(),
            "piper":    PiperBackend(),
            "f5-tts":   F5TTSBackend(),
        }

    def available_engines(self) -> List[str]:
        return [k for k in ENGINE_META if self.availability.get(k)]

    def is_available(self, engine: str) -> bool:
        return self.availability.get(engine, False)

    def output_ext(self, engine: str) -> str:
        return ENGINE_META.get(engine, {}).get("ext", ".mp3")

    def fallback_for(self, engine: str) -> Optional[tuple]:
        """Return (engine, voice_id) of an offline engine to use when `engine`
        fails, or None.  Only online engines (Edge TTS, Azure TTS) fall back
        (offline engines have nowhere further to go).  Kokoro is preferred,
        then Piper if a model is present; F5-TTS is never a fallback (too slow
        on CPU)."""
        if ENGINE_META.get(engine, {}).get("type") != "online":
            return None
        for cand in ("kokoro", "piper"):
            if not self.is_available(cand):
                continue
            voices = get_voices_for_engine(cand)
            if voices and voices[0][3]:
                return cand, voices[0][3]
        return None

    def pause_remaining(self, engine: str) -> int:
        """Seconds left on an online engine's failure pause (0 = not paused)."""
        fn = getattr(self._backends.get(engine), "cooldown_remaining", None)
        return fn() if fn else 0

    def synthesize(self, engine: str, text: str, voice: str,
                   speed: float, dest_path: str) -> bool:
        if not self.is_available(engine):
            log.warning("Engine %s unavailable, falling back to edge-tts", engine)
            engine = "edge-tts"
        return self._backends[engine].generate_chunk(text, voice, speed, dest_path)


# Singleton — created once at startup
_manager: Optional[MasterPlaybackManager] = None


def get_manager() -> MasterPlaybackManager:
    global _manager
    if _manager is None:
        _manager = MasterPlaybackManager()
    return _manager


# ─── Dependency check ─────────────────────────────────────────────────────────

def check_deps():
    missing = []
    try:
        import ebooklib  # noqa: F401
    except ImportError:
        missing.append("ebooklib  →  ~/.local/share/readaloud/venv/bin/pip install ebooklib  (or re-run install.sh)")
    if not shutil.which("ffplay"):
        missing.append("ffplay    →  sudo pacman -S ffmpeg")
    # edge-tts is optional: the scanner greys the engine out when it is absent
    # and the offline engines take over.  (This used to run `pipx run edge-tts`
    # on every launch, which could block for up to 30s or hit the network.)
    try:
        import edge_tts  # noqa: F401
    except ImportError:
        if not shutil.which("edge-tts"):
            log.warning("edge-tts not installed — Edge engine unavailable")
    if missing:
        print("\033[1;31m✗ Missing dependencies:\033[0m")
        for m in missing:
            print(f"  {m}")
        sys.exit(1)


# ─── EPUB / TXT parsing ───────────────────────────────────────────────────────

class _HTMLStripper(HTMLParser):
    def __init__(self):
        super().__init__()
        self._parts, self._skip = [], False
    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip = True
        if tag in ("p","h1","h2","h3","h4","li","br","div"):
            self._parts.append("\n")
    def handle_endtag(self, tag):
        if tag in ("script","style"):
            self._skip = False
    def handle_data(self, data):
        if not self._skip:
            self._parts.append(data)
    def get_text(self):
        return re.sub(r'\n{3,}', '\n\n', "".join(self._parts)).strip()

def _html_to_text(html_bytes):
    p = _HTMLStripper()
    try:
        p.feed(html_bytes.decode("utf-8", errors="replace"))
    except Exception:
        pass
    return p.get_text()

def _epub_toc_titles(book) -> Dict[str, str]:
    """{normalised spine-file name: title} from the EPUB's real table of contents.
    A leaf entry (a real chapter link) always wins over a section heading that
    points at the same file ("Part I" must not hide "Chapter 1: The Boar")."""
    leaf: Dict[str, str] = {}
    sect: Dict[str, str] = {}

    def add(node, bucket):
        href  = getattr(node, "href", "") or ""
        title = " ".join(str(getattr(node, "title", "") or "").split())
        if not href or not title:
            return
        key = posixpath.normpath(urllib.parse.unquote(href.split("#", 1)[0]))
        bucket.setdefault(key, title)

    def walk(items):
        for it in items:
            if isinstance(it, (list, tuple)):
                if it:
                    add(it[0], sect)
                if len(it) > 1 and isinstance(it[1], (list, tuple)):
                    walk(it[1])
            else:
                add(it, leaf)

    try:
        walk(book.toc)
    except Exception as e:
        log.warning("EPUB TOC unreadable: %s", e)
    return {**sect, **leaf}


def parse_epub(path):
    from ebooklib import epub, ITEM_DOCUMENT
    book  = epub.read_epub(path, options={"ignore_ncx": False})
    spine = [item_id for item_id, _ in book.spine]
    toc   = _epub_toc_titles(book)
    by_base: Dict[str, Optional[str]] = {}
    for k, v in toc.items():                    # basename fallback (nav in another dir)
        bn = posixpath.basename(k)
        by_base[bn] = v if bn not in by_base else None
    out   = []
    for iid in spine:
        item = book.get_item_with_id(iid)
        if item is None or item.get_type() != ITEM_DOCUMENT:
            continue
        text = _html_to_text(item.get_content())
        if len(text.strip()) < 80:
            continue
        name  = posixpath.normpath(item.get_name())
        title = toc.get(name) or by_base.get(posixpath.basename(name))
        if not title:
            title = item.get_name().replace("/", " › ")
            m = re.search(r'^\s*(.{3,80})', text)
            if m:
                fl = m.group(1).strip()
                if len(fl) < 80:
                    title = fl
        out.append((title, text))
    return out

def parse_txt(path):
    text   = Path(path).read_text(errors="replace")
    chunks = re.split(r'(?m)\n{3,}|^(Chapter\s+\w+.*)', text)
    out, buf, n = [], [], 1
    for chunk in chunks:
        if chunk is None:
            continue
        buf.append(chunk)
        if len("\n".join(buf)) > 8000:
            out.append((f"Part {n}", "\n".join(buf).strip()))
            buf, n = [], n + 1
    if buf:
        out.append((f"Part {n}", "\n".join(buf).strip()))
    return [(t, c) for t, c in out if len(c.strip()) > 80]


def parse_pdf(path):
    """Extract text from PDF using pdfminer.six; split into chapters by page groups."""
    try:
        from pdfminer.high_level import extract_pages
        from pdfminer.layout import LTTextContainer
    except ImportError:
        raise ImportError("pdfminer.six not installed — run: pip install pdfminer.six")
    pages = []
    for page_layout in extract_pages(path):
        parts = []
        for element in page_layout:
            if isinstance(element, LTTextContainer):
                parts.append(element.get_text())
        pages.append("".join(parts).strip())
    GROUP = 10
    out, n = [], 1
    for i in range(0, len(pages), GROUP):
        block = "\n\n".join(p for p in pages[i:i+GROUP] if p)
        if len(block.strip()) > 80:
            out.append((f"Pages {i+1}–{min(i+GROUP, len(pages))}", block))
            n += 1
    return out


def parse_docx(path):
    """Extract text from DOCX via python-docx; split on Heading styles."""
    try:
        import docx
    except ImportError:
        raise ImportError("python-docx not installed — run: pip install python-docx")
    doc = docx.Document(path)
    chapters, cur_title, buf = [], "Introduction", []
    for para in doc.paragraphs:
        style = para.style.name if para.style else ""
        text  = para.text.strip()
        if style.startswith("Heading") and text:
            if buf and "\n".join(buf).strip():
                chapters.append((cur_title, "\n".join(buf)))
            cur_title = text
            buf = []
        else:
            buf.append(para.text)
    if buf and "\n".join(buf).strip():
        chapters.append((cur_title, "\n".join(buf)))
    if not chapters:
        all_text = "\n".join(p.text for p in doc.paragraphs)
        return parse_txt_string(all_text, Path(path).stem)
    return [(t, c) for t, c in chapters if len(c.strip()) > 80]


def parse_html(path):
    """Parse standalone HTML file using the existing HTML stripper."""
    raw = Path(path).read_bytes()
    text = _html_to_text(raw)
    return parse_txt_string(text, Path(path).stem)


def parse_rtf(path):
    """Strip RTF markup and treat as plain text."""
    try:
        from striprtf.striprtf import rtf_to_text
    except ImportError:
        raise ImportError("striprtf not installed — run: pip install striprtf")
    raw  = Path(path).read_text(errors="replace")
    text = rtf_to_text(raw)
    return parse_txt_string(text, Path(path).stem)


def parse_md(path):
    """Convert Markdown → HTML → plain text."""
    try:
        import markdown2
    except ImportError:
        raise ImportError("markdown2 not installed — run: pip install markdown2")
    raw  = Path(path).read_text(errors="replace")
    html = markdown2.markdown(raw, extras=["fenced-code-blocks", "tables"])
    text = _html_to_text(html.encode("utf-8"))
    return parse_txt_string(text, Path(path).stem)


def parse_txt_string(text: str, stem: str) -> list:
    """Split a plain-text string into chapter tuples (shared helper)."""
    chunks = re.split(r'(?m)\n{3,}|^(Chapter\s+\w+.*)', text)
    out, buf, n = [], [], 1
    for chunk in chunks:
        if chunk is None:
            continue
        buf.append(chunk)
        if len("\n".join(buf)) > 8000:
            out.append((f"{stem} — Part {n}", "\n".join(buf).strip()))
            buf, n = [], n + 1
    if buf:
        out.append((f"{stem} — Part {n}", "\n".join(buf).strip()))
    return [(t, c) for t, c in out if len(c.strip()) > 80]


# Dispatch table: extension → parser function
_EXT_PARSER = {
    ".epub": parse_epub,
    ".txt":  parse_txt,
    ".pdf":  parse_pdf,
    ".docx": parse_docx,
    ".html": parse_html,
    ".htm":  parse_html,
    ".rtf":  parse_rtf,
    ".md":   parse_md,
    ".markdown": parse_md,
}

SUPPORTED_EXTS = frozenset(_EXT_PARSER.keys())


# ─── Constants & config ───────────────────────────────────────────────────────

# Edge-TTS voices (used only when engine == "edge-tts")
EDGE_VOICES = [
    ("Aria",     "US", "F", "en-US-AriaNeural"),
    ("Jenny",    "US", "F", "en-US-JennyNeural"),
    ("Michelle", "US", "F", "en-US-MichelleNeural"),
    ("Guy",      "US", "M", "en-US-GuyNeural"),
    ("Davis",    "US", "M", "en-US-DavisNeural"),
    ("Sonia",    "GB", "F", "en-GB-SoniaNeural"),
    ("Maisie",   "GB", "F", "en-GB-MaisieNeural"),
    ("Ryan",     "GB", "M", "en-GB-RyanNeural"),
    ("Natasha",  "AU", "F", "en-AU-NatashaNeural"),
    ("William",  "AU", "M", "en-AU-WilliamNeural"),
    ("Clara",    "CA", "F", "en-CA-ClaraNeural"),
    ("Liam",     "CA", "M", "en-CA-LiamNeural"),
]

# Kokoro voices (short names; full IDs passed as voice string)
KOKORO_VOICES = [
    ("af_heart",  "US", "F", "af_heart"),
    ("af_bella",  "US", "F", "af_bella"),
    ("af_nicole", "US", "F", "af_nicole"),
    ("am_adam",   "US", "M", "am_adam"),
    ("am_michael","US", "M", "am_michael"),
    ("bf_emma",   "GB", "F", "bf_emma"),
    ("bm_george", "GB", "M", "bm_george"),
]

# Piper and F5 don't have static voice lists; they use model file names / ref.wav
ENGINE_VOICES: Dict[str, list] = {
    "edge-tts": EDGE_VOICES,
    "azure":    EDGE_VOICES,   # same neural voice catalogue
    "kokoro":   KOKORO_VOICES,
    "piper":    [],   # populated at runtime from MODELS_DIR
    "f5-tts":   [],   # single cloned voice from ref.wav
}

SPEEDS      = [0.75, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0]
ZOOM_LEVELS = [0, 2, 5, 9, 14, 20, 28]
ZOOM_DEFAULT = 0
ALIGN_ORDER  = ["left", "center", "right"]
THEME_ORDER  = ["terminal", "dark", "gruvbox", "nord", "solarized"]
ENGINE_ORDER = list(ENGINE_META.keys())

# F5-TTS animation frames (shown while generating)
F5_ANIM = ["◐ Generating", "◓ Generating", "◑ Generating", "◒ Generating"]

THEMES = {
    "terminal": {
        "name": "Terminal",
        "pairs": {
            "normal":  (curses.COLOR_WHITE,   -1),
            "accent":  (curses.COLOR_CYAN,    -1),
            "sel":     (curses.COLOR_BLACK,    curses.COLOR_CYAN),
            "playing": (curses.COLOR_YELLOW,  -1),
            "ok":      (curses.COLOR_GREEN,   -1),
            "err":     (curses.COLOR_RED,     -1),
            "dim":     (curses.COLOR_MAGENTA, -1),
            "hdr":     (curses.COLOR_WHITE,    curses.COLOR_BLUE),
            "ftr":     (curses.COLOR_BLACK,    curses.COLOR_WHITE),
            "hl":      (curses.COLOR_BLACK,    curses.COLOR_YELLOW),
            "bm":      (curses.COLOR_BLACK,    curses.COLOR_GREEN),
            "btn":     (curses.COLOR_BLACK,    curses.COLOR_CYAN),
            "rpanel":  (curses.COLOR_WHITE,    -1),
            "offline": (curses.COLOR_GREEN,   -1),
            "online":  (curses.COLOR_CYAN,    -1),
            "sent":    (curses.COLOR_YELLOW,  -1),
        },
    },
    "dark": {
        "name": "Dark Navy",
        "256": {
            "bg":(80,90,120),"fg":(900,910,940),"accent":(400,780,980),
            "yellow":(980,800,200),"green":(300,860,500),"red":(980,350,350),
            "dim":(650,550,800),"hdr_bg":(50,60,90),"hl_bg":(800,700,100),
            "rp_bg":(60,70,100),
        },
        "pairs": {
            "normal":(16,17),"accent":(18,17),"sel":(17,18),
            "playing":(19,17),"ok":(20,17),"err":(21,17),"dim":(22,17),
            "hdr":(16,23),"ftr":(17,16),"hl":(17,24),"bm":(17,20),
            "btn":(17,18),"rpanel":(16,17),"offline":(20,17),"online":(18,17),"sent":(19,17),
        },
    },
    "gruvbox": {
        "name": "Gruvbox",
        "256": {
            "bg":(156,141,100),"fg":(980,920,760),"accent":(980,740,180),
            "yellow":(980,740,180),"green":(690,730,200),"red":(980,360,220),
            "dim":(800,550,380),"hdr_bg":(120,110,80),"hl_bg":(980,740,180),
            "rp_bg":(130,120,90),
        },
        "pairs": {
            "normal":(16,17),"accent":(19,17),"sel":(17,19),
            "playing":(19,17),"ok":(20,17),"err":(21,17),"dim":(22,17),
            "hdr":(16,23),"ftr":(17,16),"hl":(17,24),"bm":(17,20),
            "btn":(17,19),"rpanel":(16,17),"offline":(20,17),"online":(19,17),"sent":(19,17),
        },
    },
    "nord": {
        "name": "Nord",
        "256": {
            "bg":(184,204,239),"fg":(840,870,910),"accent":(530,750,870),
            "yellow":(920,796,545),"green":(638,745,549),"red":(749,380,416),
            "dim":(700,600,780),"hdr_bg":(149,168,203),"hl_bg":(920,796,545),
            "rp_bg":(160,180,215),
        },
        "pairs": {
            "normal":(16,17),"accent":(18,17),"sel":(17,18),
            "playing":(19,17),"ok":(20,17),"err":(21,17),"dim":(22,17),
            "hdr":(16,23),"ftr":(17,16),"hl":(17,24),"bm":(17,20),
            "btn":(17,18),"rpanel":(16,17),"offline":(20,17),"online":(18,17),"sent":(19,17),
        },
    },
    "solarized": {
        "name": "Solarized Dark",
        "256": {
            "bg":(0,168,211),"fg":(513,580,588),"accent":(149,545,823),
            "yellow":(709,537,0),"green":(521,600,0),"red":(862,196,184),
            "dim":(423,443,768),"hdr_bg":(0,121,168),"hl_bg":(709,537,0),
            "rp_bg":(0,100,140),
        },
        "pairs": {
            "normal":(16,17),"accent":(18,17),"sel":(17,18),
            "playing":(19,17),"ok":(20,17),"err":(21,17),"dim":(22,17),
            "hdr":(16,23),"ftr":(17,16),"hl":(17,24),"bm":(17,20),
            "btn":(17,18),"rpanel":(16,17),"offline":(20,17),"online":(18,17),"sent":(19,17),
        },
    },
}

PAIR_IDX = {
    "normal":1,"accent":2,"sel":3,"playing":4,"ok":5,
    "err":6,"dim":7,"hdr":8,"ftr":9,"hl":10,"bm":11,"btn":12,"rpanel":13,
    "offline":14,"online":15,"sent":16,
}

BOX = {"tl":"╭","tr":"╮","bl":"╰","br":"╯","h":"─","v":"│","ml":"├","mr":"┤"}

STATE_ICONS = {
    "idle":"○","loading":"◌","playing":"▶","paused":"⏸","done":"✓","error":"✗",
    "generating":"◐",
}

_KITTY_INC   = b"\x1b]30001\x1b\\"
_KITTY_DEC   = b"\x1b]30002\x1b\\"
_KITTY_RESET = b"\x1b]30003\x1b\\"


# ─── Keybinds ─────────────────────────────────────────────────────────────────
# All user-remappable actions. Values are key strings resolved by _key_code().
# Special names: "esc", "enter", "space", "tab", "backspace",
#                "up", "down", "left", "right", "pgup", "pgdn".
# Single printable characters used directly, e.g. "q", "B", "?".
# To remap, add entries to the "keybinds" dict in config.json.
# Example: "keybinds": {"quit": "q", "panel_quotes": "Q"}

DEFAULT_KEYBINDS: Dict[str, str] = {
    # Playback
    "play_pause":    "space",
    "play_chapter":  "enter",
    "next_chapter":  "n",
    "prev_chapter":  "p",
    "cycle_speed":   "s",
    "skip_fwd":      "]",
    "skip_back":     "[",
    "sleep_timer":   "T",
    # Navigation
    "toggle_nav":    "\\",
    "goto_chapter":  "g",
    "search":        "f",
    "text_search":   "/",
    "cycle_focus":   "tab",
    # Display
    "cycle_align":   "a",
    "cycle_theme":   "t",
    "toggle_hl":     "h",
    "toggle_auto":   "z",
    # Panels (toggle open/close)
    "panel_voices":  "v",
    "panel_bmarks":  "B",
    "panel_quotes":  "q",
    "close_panel":   "backspace",
    # Content
    "save_quote":    "c",
    "add_bookmark":  "b",
    "export":        "E",
    "export_lexicon": "L",
    # Meta
    "help":          "f1",
    "toggle_debug":  "?",
    "quit":          "esc",
}


def _key_code(s: str) -> List[int]:
    """Resolve a keybind string to a list of matching integer key codes.
    The handler checks: key in _key_code(binding_string).
    Returns [] for unrecognised strings (binding effectively disabled).
    """
    import curses as _c
    SPECIAL: Dict[str, List[int]] = {
        "esc":       [27],
        "enter":     [_c.KEY_ENTER, 10, 13],
        "space":     [ord(" ")],
        "tab":       [9],
        "backspace": [_c.KEY_BACKSPACE, 127, 8],
        "up":        [_c.KEY_UP],
        "down":      [_c.KEY_DOWN],
        "left":      [_c.KEY_LEFT],
        "right":     [_c.KEY_RIGHT],
        "pgup":      [_c.KEY_PPAGE],
        "pgdn":      [_c.KEY_NPAGE],
        "delete":    [_c.KEY_DC],
        "home":      [_c.KEY_HOME],
        "end":       [_c.KEY_END],
    }
    for _i in range(1, 13):
        SPECIAL[f"f{_i}"] = [_c.KEY_F0 + _i]
    raw = s.strip()
    canonical = raw.lower() if len(raw) > 1 else raw
    if canonical in SPECIAL:
        return SPECIAL[canonical]
    if len(raw) == 1:
        return [ord(raw)]
    return []


_KEY_LABELS = {"space": "Space", "esc": "Esc", "enter": "Enter", "tab": "Tab",
               "backspace": "Bksp", "up": "↑", "down": "↓", "left": "←", "right": "→",
               "pgup": "PgUp", "pgdn": "PgDn", "delete": "Del", "home": "Home", "end": "End"}


def _key_label(binding: str) -> str:
    """Human label for a keybind string ("space" → "Space", "f1" → "F1")."""
    raw = binding.strip()
    low = raw.lower()
    if low in _KEY_LABELS:
        return _KEY_LABELS[low]
    if re.fullmatch(r"f\d{1,2}", low):
        return low.upper()
    return raw


# Full key reference for the help overlay.  (action, label) rows read their key
# from the live keybinds; (None, keys, label) rows are fixed keys.
HELP_SECTIONS = [
    ("PLAYBACK", [
        ("play_pause",   "Play / pause (continues where you left off)"),
        ("play_chapter", "Play the selected chapter from the start"),
        ("next_chapter", "Next chapter"),
        ("prev_chapter", "Previous chapter"),
        ("skip_fwd",     "Skip forward one sentence"),
        ("skip_back",    "Skip back (restart sentence, then previous)"),
        ("cycle_speed",  "Cycle speed 0.75× → 2.0×"),
        ("sleep_timer",  "Sleep timer: 15 / 30 / 45 / 60 min / end of chapter"),
    ]),
    ("NAVIGATION", [
        ("toggle_nav",   "Show / hide the chapter list"),
        ("cycle_focus",  "Cycle focus: chapters → text → panel"),
        ("goto_chapter", "Go to chapter by list number"),
        ("search",       "Search chapter titles"),
        ("text_search",  "Search the text of the whole book"),
        (None, "↑ ↓  PgUp PgDn", "Move in the chapter list / scroll the text"),
    ]),
    ("PANELS", [
        ("panel_voices", "Engines & voices"),
        ("panel_bmarks", "Bookmarks"),
        ("panel_quotes", "Quotes"),
        ("close_panel",  "Close the open panel"),
        (None, "Enter",  "Pick engine / voice / bookmark"),
        (None, "d",      "Delete bookmark / quote (panel focused)"),
        (None, "e",      "Export quotes to Markdown (quotes panel)"),
    ]),
    ("DISPLAY", [
        ("cycle_align",  "Text alignment"),
        ("cycle_theme",  "Theme"),
        ("toggle_hl",    "Toggle the spoken-text highlight"),
        ("toggle_auto",  "Auto-scroll: off / creep / page"),
        (None, "Ctrl+scroll", "Zoom text"),
    ]),
    ("CONTENT", [
        ("add_bookmark", "Bookmark the current chapter"),
        ("save_quote",   "Save the current sentence as a quote"),
        ("export",       "Export the chapter as an mp3"),
        ("export_lexicon", "Generate pronunciation lexicon from this book"),
    ]),
    ("OTHER", [
        ("help",         "This key reference"),
        ("toggle_debug", "Debug overlay"),
        ("quit",         "Quit (asks first)"),
        (None, "Mouse",  "Click the Book / Chapter bar to jump; wheel scrolls"),
    ]),
]


def _default_config() -> dict:
    return {
        "voice_index": 0,
        "speed_index": 2,
        "theme": "terminal",
        "align": "left",
        "zoom": ZOOM_DEFAULT,
        "last_file": None,
        "bookmarks": {},
        "quotes": {},
        "engine": "edge-tts",
        "keybinds": {},
        "resume": {},
        "player": "auto",
        "export_dir": "",
    }

def load_config():
    """Defaults overlaid with the saved config, so a hand-edited or older
    config.json with missing keys can't raise KeyError later.  A corrupt file
    is set aside as config.json.bad (so bookmarks aren't silently lost on the
    next save) and defaults are used."""
    cfg = _default_config()
    if CONFIG_PATH.exists():
        try:
            loaded = json.loads(CONFIG_PATH.read_text())
            if not isinstance(loaded, dict):
                raise ValueError("config root is not an object")
            cfg.update(loaded)
        except Exception as e:
            log.warning("config.json unreadable (%s) — using defaults", e)
            try:
                os.replace(CONFIG_PATH, CONFIG_PATH.with_suffix(".json.bad"))
            except OSError:
                pass
    return cfg

def save_config(cfg):
    """Atomic write (tmp + rename) so a crash mid-save can't truncate config."""
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2))
    os.replace(tmp, CONFIG_PATH)

def _kitty_font(seq: bytes):
    try:
        with open("/dev/tty", "wb", buffering=0) as tty:
            tty.write(seq)
    except OSError:
        pass


# ─── Voice helpers ────────────────────────────────────────────────────────────

def _piper_voices() -> list:
    """Scan MODELS_DIR for .onnx files and return as voice tuples."""
    voices = []
    try:
        for f in sorted(MODELS_DIR.glob("*.onnx")):
            name = f.stem
            voices.append((name, "??", "?", name))
    except Exception:
        pass
    return voices

def _f5_voices() -> list:
    """Scan VOICES_DIR for reference clips (*.wav) and return as voice tuples.
    The voice id is the file stem; a leading "ref_" is dropped from the label
    so ref_ryan.wav shows as "ryan" (plain ref.wav shows as "ref")."""
    voices = []
    try:
        for f in sorted(VOICES_DIR.glob("*.wav")):
            stem  = f.stem
            label = stem[4:] if stem.startswith("ref_") and len(stem) > 4 else stem
            voices.append((label, "", "", stem))
    except Exception:
        pass
    return voices

def get_voices_for_engine(engine: str) -> list:
    if engine == "piper":
        v = _piper_voices()
        return v if v else [("(no models)", "", "", "")]
    if engine == "f5-tts":
        v = _f5_voices()
        return v if v else [("(no ref .wav)", "", "", "")]
    return ENGINE_VOICES.get(engine, [])

def current_voice_id(cfg: dict) -> str:
    """Return the voice identifier string for the active engine."""
    engine = cfg.get("engine", "edge-tts")
    voices = get_voices_for_engine(engine)
    if not voices:
        return ""
    idx = cfg.get("voice_index", 0)
    idx = min(idx, len(voices) - 1)
    return voices[idx][3]  # 4th element is the ID


# ─── Text helpers ─────────────────────────────────────────────────────────────
#
# ONE coordinate system: everything downstream — TTS chunks, the highlight,
# sentence skipping, quotes, resume — works on (start, end) spans of the
# ORIGINAL chapter text.  Nothing is re-joined or whitespace-normalised, so a
# character offset means the same thing in the synthesiser, the timing tables
# and the screen.

# A boundary is whitespace after . ! ? … (optionally followed by a closing
# quote or bracket), or any line break.
_SENT_SPLIT_RE = re.compile(
    r"(?:(?<=[.!?…])|(?<=[.!?…][\"'”’)\]]))[ \t]+|\n+")


_ABBREVIATIONS = frozenset(("mr", "mrs", "ms", "dr", "st", "prof", "sr", "jr", "vs", "mt", "no"))


def sentence_spans(text: str) -> List[Tuple[int, int]]:
    """(start, end) of every sentence in `text`, as offsets into `text`."""
    raw: List[Tuple[int, int]] = []
    start = 0
    for m in _SENT_SPLIT_RE.finditer(text):
        if m.start() <= start:
            start = max(start, m.end())
            continue
        if "\n" not in m.group(0) and text[m.start() - 1] == ".":
            # "Mr. Smith" / "Dr. Who" is not a sentence end
            prev = text[start:m.start()].rsplit(None, 1)[-1].rstrip(".").lower()
            if prev in _ABBREVIATIONS:
                continue
        raw.append((start, m.start()))
        start = m.end()
    if start < len(text):
        raw.append((start, len(text)))
    out: List[Tuple[int, int]] = []
    for s, e in raw:
        seg  = text[s:e]
        lead = len(seg) - len(seg.lstrip())
        body = seg.strip()
        if body:
            out.append((s + lead, s + lead + len(body)))
    return out


def plan_chunks(spans: List[Tuple[int, int]],
                max_chars: int = 4500) -> List[Tuple[int, int, int, int]]:
    """Group consecutive sentences into synthesis chunks of <= max_chars.
    Returns (start_char, end_char, first_sentence, last_sentence) tuples; the
    chunk text is simply text[start_char:end_char] (a slice of the original)."""
    chunks: List[Tuple[int, int, int, int]] = []
    n, i = len(spans), 0
    while i < n:
        j, start = i, spans[i][0]
        while j + 1 < n and spans[j + 1][1] - start <= max_chars:
            j += 1
        chunks.append((start, spans[j][1], i, j))
        i = j + 1
    return chunks


def wrap_text_map(text: str, width: int, align: str):
    """Word-wrap `text` to `width` columns.
    Returns (lines, meta).  lines[i] is the display string (alignment padding
    included).  meta[i] = (src_start, lead, clen): the line's content is
    text[src_start:src_start+clen] and begins `lead` columns into lines[i];
    blank lines are (-1, 0, 0).  This is what lets the highlight paint an exact
    sentence or word span instead of a whole line."""
    lines: List[str] = []
    meta:  List[tuple] = []

    def emit(content: str, src: int):
        if align == "right":
            disp = content.rjust(width)
        elif align == "center":
            disp = content.center(width)
        else:
            disp = content
        lead = len(disp) - len(disp.lstrip(" "))
        lines.append(disp)
        meta.append((src, lead, len(content)))

    pos = 0
    for raw_para in text.split("\n"):
        lead_ws = len(raw_para) - len(raw_para.lstrip())
        para    = raw_para.strip()
        base    = pos + lead_ws
        pos    += len(raw_para) + 1
        if not para:
            lines.append(""); meta.append((-1, 0, 0)); continue
        cur = 0
        while len(para) - cur > width:
            seg = para[cur:]
            cut = seg.rfind(" ", 0, width)
            if cut == -1:
                cut = width
            emit(seg[:cut], base + cur)
            rest = seg[cut:]
            cur += cut + (len(rest) - len(rest.lstrip()))
        emit(para[cur:], base + cur)
    return lines, meta


def _audio_duration(path: str) -> float:
    """Return duration in seconds of an audio file.
    Tries soundfile first (core dep, handles WAV perfectly), then ffprobe for MP3.
    Returns 0.0 on any error — caller falls back to an estimate.
    """
    try:
        import soundfile as sf
        info = sf.info(path)
        return info.duration
    except Exception:
        pass
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=5)
        val = result.stdout.strip()
        if val:
            return float(val)
    except Exception:
        pass
    return 0.0


# ─── Pronunciation lexicon ────────────────────────────────────────────────────
# ~/.config/readaloud/lexicon.json  →  {"Fang Yuan": "Fong Yoo-en", ...}
# Whole-word, case-sensitive replacements applied to the text SENT to the TTS
# engine only; the screen text is untouched, and timing offsets are mapped back
# to the original text so the highlight stays exact.

LEXICON_PATH = CONFIG_DIR / "lexicon.json"
_lex      = {"loaded": False, "mtime": None, "rx": None, "map": {}}
_lex_lock = threading.Lock()


def _lexicon():
    try:
        mt = LEXICON_PATH.stat().st_mtime
    except OSError:
        mt = None
    with _lex_lock:
        if _lex["loaded"] and _lex["mtime"] == mt:
            return _lex["rx"], _lex["map"]
        mapping: Dict[str, str] = {}
        if mt is not None:
            try:
                data = json.loads(LEXICON_PATH.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    mapping = {str(k): str(v) for k, v in data.items()
                               if str(k).strip() and not str(k).startswith("_")}
            except Exception as e:
                log.warning("lexicon.json unreadable: %s", e)
        rx = None
        if mapping:
            keys = sorted(mapping, key=len, reverse=True)
            rx = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(k) for k in keys) + r")(?!\w)")
        _lex.update(loaded=True, mtime=mt, rx=rx, map=mapping)
        return rx, mapping


def apply_lexicon(text: str):
    """Return (spoken_text, remap).  remap(p) maps an offset in spoken_text back
    to the matching offset in `text`."""
    rx, mapping = _lexicon()
    if rx is None:
        return text, (lambda p: p)
    out, segs = [], []      # segs: (new_start, new_end, old_start, old_end)
    last = new_len = 0
    for m in rx.finditer(text):
        out.append(text[last:m.start()]); new_len += m.start() - last
        rep = mapping[m.group(0)]
        segs.append((new_len, new_len + len(rep), m.start(), m.end()))
        out.append(rep); new_len += len(rep); last = m.end()
    if not segs:
        return text, (lambda p: p)
    out.append(text[last:])
    starts, cum, acc = [], [], 0
    for ns, ne, os_, oe in segs:
        acc += (oe - os_) - (ne - ns)
        starts.append(ns); cum.append(acc)

    def remap(p: int) -> int:
        k = bisect.bisect_right(starts, p) - 1
        if k < 0:
            return p
        ns, ne, os_, oe = segs[k]
        return os_ if p < ne else p + cum[k]

    return "".join(out), remap


# ─── Lexicon generator ────────────────────────────────────────────────────────
# Scans the open book and proposes lexicon entries for Chinese (pinyin) names.
# Names are read syllable by syllable, so one entry per syllable ("Zhao" →
# "Jow") covers every name built from it.  A syllable that is also an English
# word ("Song", "Pan", "Sun") is not used on its own; only the multi-syllable
# phrases it appears in ("Song Zi", "Sun Yao") are emitted.  Capitalised words
# that are NOT pinyin (invented or Western names) are listed in a review file
# for hand-editing — guessing those would be wrong more often than right.

_PINYIN = frozenset("""
a ai an ang ao ba bai ban bang bao bei ben beng bi bian biao bie bin bing bo bu
ca cai can cang cao ce cen ceng cha chai chan chang chao che chen cheng chi chong
chou chu chua chuai chuan chuang chui chun chuo ci cong cou cu cuan cui cun cuo
da dai dan dang dao de dei den deng di dia dian diao die ding diu dong dou du duan
dui dun duo e ei en eng er fa fan fang fei fen feng fo fou fu
ga gai gan gang gao ge gei gen geng gong gou gu gua guai guan guang gui gun guo
ha hai han hang hao he hei hen heng hong hou hu hua huai huan huang hui hun huo
ji jia jian jiang jiao jie jin jing jiong jiu ju juan jue jun
ka kai kan kang kao ke kei ken keng kong kou ku kua kuai kuan kuang kui kun kuo
la lai lan lang lao le lei leng li lia lian liang liao lie lin ling liu long lou lu
luan lun luo ma mai man mang mao me mei men meng mi mian miao mie min ming miu mo mou mu
na nai nan nang nao ne nei nen neng ni nian niang niao nie nin ning niu nong nou nu
nuan nuo o ou pa pai pan pang pao pei pen peng pi pian piao pie pin ping po pou pu
qi qia qian qiang qiao qie qin qing qiong qiu qu quan que qun
ran rang rao re ren reng ri rong rou ru ruan rui run ruo
sa sai san sang sao se sen seng sha shai shan shang shao she shei shen sheng shi shou
shu shua shuai shuan shuang shui shun shuo si song sou su suan sui sun suo
ta tai tan tang tao te teng ti tian tiao tie ting tong tou tu tuan tui tun tuo
wa wai wan wang wei wen weng wo wu
xi xia xian xiang xiao xie xin xing xiong xiu xu xuan xue xun
ya yan yang yao ye yi yin ying yo yong you yu yuan yue yun
za zai zan zang zao ze zei zen zeng zha zhai zhan zhang zhao zhe zhei zhen zheng zhi
zhong zhou zhu zhua zhuai zhuan zhuang zhui zhun zhuo zi zong zou zu zuan zui zun zuo
""".split())

_PY_INITIALS = ("zh", "ch", "sh", "b", "p", "m", "f", "d", "t", "n", "l", "g", "k",
                "h", "j", "q", "x", "r", "z", "c", "s")
_PY_ONSET = {"zh": "j", "ch": "ch", "sh": "sh", "q": "ch", "x": "sh", "z": "dz", "c": "ts"}
# Syllables with no consonant initial, or written with y-/w-.
_PY_FIXED = {
    "a": "ah", "ai": "eye", "an": "ahn", "ang": "ahng", "ao": "ow", "e": "uh",
    "ei": "ay", "en": "un", "eng": "ung", "er": "ar", "o": "oh", "ou": "oh",
    "ya": "yah", "yan": "yen", "yang": "yahng", "yao": "yow", "ye": "yeh",
    "yi": "yee", "yin": "yin", "ying": "ying", "yo": "yoh", "yong": "yohng",
    "you": "yoh", "yu": "yoo", "yuan": "yoo-en", "yue": "yoo-eh", "yun": "yoon",
    "wa": "wah", "wai": "wye", "wan": "wahn", "wang": "wahng", "wei": "way",
    "wen": "wun", "weng": "wung", "wo": "woh", "wu": "woo",
}
_PY_FINALS = {
    "a": "ah", "an": "ahn", "ang": "ahng", "ao": "ow", "e": "uh", "ei": "ay",
    "en": "un", "eng": "ung", "ia": "yah", "ian": "yen", "iang": "yahng",
    "iao": "yow", "ie": "yeh", "in": "in", "ing": "ing", "iong": "yohng",
    "iu": "yoh", "o": "oh", "ong": "ohng", "ou": "oh", "u": "oo", "ua": "wah",
    "uai": "wye", "uan": "wahn", "uang": "wahng", "ui": "way", "un": "wun",
    "uo": "woh",
}
_PY_AI = {"b": "buy", "p": "pie", "m": "my", "d": "dye", "t": "tye", "n": "nye",
          "l": "lye", "g": "guy", "k": "kye", "h": "hi", "zh": "jye", "ch": "chye",
          "sh": "shy", "z": "dzye", "c": "tsye", "s": "sye", "r": "rye"}
# After j / q / x the letter u is really ü.
_PY_JQX = {"u": "yoo", "uan": "wen", "ue": "weh", "un": "wun"}
# Hand-tuned exceptions to the rules above (lower-case syllable → respelling).
_PY_OVERRIDES = {"zhen": "juhn"}      # "jun" would be read as the month "Jun"
# Capitalised words that look like pinyin but must always be respelled, even
# though their lower-case form is common ("gu worm", "gu master").
_LG_FORCE = {"Gu"}
# English words that are valid pinyin; never build phrases around them.
_LG_STOP = {"A", "An", "He", "She", "You"}
# Abbreviations that would only clutter the review file.
_LG_SKIP_REVIEW = {"Mr", "Mrs", "Ms", "Dr", "St", "Jr", "Sr", "Mt", "Prof", "Vs"}

_LG_TOKEN = re.compile(r"[A-Za-z]+(?:['\u2019][A-Za-z]+)?")


def pinyin_respell(syl: str) -> str:
    """Respell one pinyin syllable (any case) the way English TTS should say it.
    Returns '' if `syl` is not a valid pinyin syllable."""
    s = syl.lower()
    if s not in _PINYIN:
        return ""
    if s in _PY_OVERRIDES:
        out = _PY_OVERRIDES[s]
    elif s in _PY_FIXED:
        out = _PY_FIXED[s]
    else:
        ini = next((i for i in _PY_INITIALS if s.startswith(i)), "")
        fin = s[len(ini):]
        if fin == "ai":
            out = _PY_AI.get(ini, "") or ""
            return out.capitalize() if out else ""
        if fin == "i":
            body = "ur" if ini in ("zh", "ch", "sh", "r") else "uh" if ini in ("z", "c", "s") else "ee"
        elif ini in ("j", "q", "x") and fin in _PY_JQX:
            body = _PY_JQX[fin]
        else:
            body = _PY_FINALS.get(fin, "")
        if not body:
            return ""
        out = _PY_ONSET.get(ini, ini) + body
    return out[:1].upper() + out[1:]


def generate_lexicon(chapters, existing=None, progress=None,
                     min_syl: int = 3, min_phrase: int = 5,
                     min_share: float = 0.97, review_min: int = 15):
    """Scan `chapters` [(title, text), ...] and propose lexicon entries.

    Returns (entries, review, stats):
      entries  {"Zhao": "Jow", "Sun Yao": "Swun Yow", ...}   new keys only
      review   [(word, count), ...]  capitalised non-pinyin words, most frequent first
      stats    dict of counts for the status line
    `existing` is the current lexicon mapping (keys already present are skipped)."""
    from collections import Counter
    existing = existing or {}
    cap_mid, cap_any, lower, phrases = Counter(), Counter(), Counter(), Counter()
    ends = set(".!?\u2026:")
    n = len(chapters)

    for ci, (_title, text) in enumerate(chapters):
        if progress and ci % 25 == 0:
            progress(ci, n)
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            prev, start, run = 0, True, []
            for m in _LG_TOKEN.finditer(line):
                gap = line[prev:m.start()].strip()
                prev = m.end()
                if gap:
                    run = []
                    if any(c in ends for c in gap):
                        start = True
                w = m.group(0).replace("\u2019", "'")
                if w.endswith("'s"):
                    w = w[:-2]
                if w[0].isupper() and len(w) > 1 and not w.isupper():
                    cap_any[w] += 1
                    if not start:
                        cap_mid[w] += 1
                    if w.lower() in _PINYIN:
                        run.append(w)
                        for k in (2, 3, 4):
                            if len(run) >= k:
                                phrases[" ".join(run[-k:])] += 1
                        if len(run) > 4:
                            run = run[-4:]
                    else:
                        run = []
                else:
                    if w[0].islower():
                        lower[w] += 1
                    run = []        # (single capitals and ALL-CAPS words land here too)
                start = False
    if progress:
        progress(n, n)

    def share(w):
        return cap_mid[w] / (cap_mid[w] + lower.get(w.lower(), 0) or 1)

    accepted, ambiguous = set(), set()
    for w, c in cap_mid.items():
        if c < min_syl or w.lower() not in _PINYIN:
            continue
        if w in _LG_FORCE or share(w) >= min_share:
            accepted.add(w)
        elif w not in _LG_STOP:
            ambiguous.add(w)

    entries = {}
    for w in sorted(accepted):
        resp = pinyin_respell(w)
        if resp and resp != w and w not in existing:
            entries[w] = resp
    n_syl = len(entries)
    for p, c in sorted(phrases.items(), key=lambda t: -t[1]):
        if c < min_phrase or p in existing:
            continue
        words = p.split()
        if (any(w in ambiguous for w in words)
                and all(w in accepted or w in ambiguous for w in words)):
            entries[p] = " ".join(pinyin_respell(w) for w in words)
    n_phr = len(entries) - n_syl

    known = {w for k in existing for w in k.split()}
    review = sorted(((w, c) for w, c in cap_mid.items()
                     if c >= review_min and w.lower() not in _PINYIN
                     and w not in _LG_SKIP_REVIEW
                     and share(w) >= min_share and w not in known),
                    key=lambda t: -t[1])
    stats = {"chapters": n, "syllables": n_syl, "phrases": n_phr, "review": len(review)}
    return entries, review, stats


def merge_lexicon_file(entries: dict, label: str = "") -> int:
    """Add `entries` to LEXICON_PATH without touching what is already there
    (existing keys, values and _comment keys are kept).  Backs the old file up
    to lexicon.json.bak first.  Returns the number of entries added."""
    current: dict = {}
    if LEXICON_PATH.exists():
        current = json.loads(LEXICON_PATH.read_text(encoding="utf-8"))   # corrupt → raises, nothing overwritten
        if not isinstance(current, dict):
            raise ValueError("lexicon.json root is not an object")
    added = {k: v for k, v in entries.items() if k not in current}
    if not added:
        return 0
    if LEXICON_PATH.exists():
        shutil.copy2(LEXICON_PATH, LEXICON_PATH.with_suffix(".json.bak"))
    current[f"_generated from {label or 'a book'} ({time.strftime('%Y-%m-%d')})"] = f"{len(added)} entries below"
    current.update(added)
    tmp = LEXICON_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(current, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, LEXICON_PATH)
    return len(added)


def write_lexicon_review(review, stem: str) -> Optional[Path]:
    """Write the capitalised non-pinyin words (invented / Western names) to a
    text file next to the lexicon, for hand-editing.  Returns the path."""
    if not review:
        return None
    path = CONFIG_DIR / f"lexicon-review-{re.sub(r'[^A-Za-z0-9._-]+', '_', stem)[:60]}.txt"
    lines = [f"# Capitalised words in '{stem}' that are not pinyin: invented or Western",
             "# names (and English lore terms).  Add the ones TTS mispronounces to",
             "# lexicon.json as  \"Word\": \"respelling\".",
             "# word<TAB>mid-sentence count"]
    lines += [f"{w}\t{c}" for w, c in review[:400]]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def lexgen_cli(path: str) -> int:
    """`readaloud --gen-lexicon book.epub` — headless version of the L key."""
    if not os.path.exists(path):
        print(f"File not found: {path}"); return 1
    parser = _EXT_PARSER.get(Path(path).suffix.lower())
    if parser is None:
        print(f"Unsupported format: {Path(path).suffix}"); return 1
    print(f"Parsing {Path(path).name}…", flush=True)
    try:
        chapters = parser(path)
    except ImportError as e:
        print(f"Missing dependency: {e}"); return 1
    except Exception as e:
        print(f"Parse error: {e}"); log.exception("lexicon parse error"); return 1
    if not chapters:
        print("No readable chapters found."); return 1

    def prog(i, n):
        print(f"\rScanning… {i}/{n}", end="", flush=True)

    try:
        entries, review, stats = generate_lexicon(chapters, _lexicon()[1], prog)
        print()
        added = merge_lexicon_file(entries, Path(path).stem)
        rp = write_lexicon_review(review, Path(path).stem)
    except Exception as e:
        print(f"\nLexicon generation failed: {e}"); log.exception("lexicon generation failed"); return 1
    print(f"Added {added} entries ({stats['syllables']} syllables, {stats['phrases']} phrases) → {LEXICON_PATH}")
    if rp:
        print(f"{stats['review']} non-pinyin names for review → {rp}")
    return 0


# ─── Chapter synthesis (shared by live playback, preloading and export) ───────

class SynthError(Exception):
    """A chapter could not be synthesised; str(e) is a short human reason."""


def _merge_audio(files: List[str], out_path: str, ext: str):
    """Concatenate chunk files into ONE file (stream copy; re-encode if the
    chunks disagree).  One file is what makes seeking reliable — ffplay cannot
    seek a concat playlist.  Returns (ok, error_text)."""
    if len(files) == 1:
        try:
            shutil.move(files[0], out_path)
            return True, ""
        except OSError as e:
            return False, str(e)
    lst = out_path + ".list.txt"
    with open(lst, "w", encoding="utf-8") as f:
        for p in files:
            f.write("file '%s'\n" % p.replace("'", "'\\''"))
    reencode = ["-c:a", "pcm_s16le"] if ext == ".wav" else ["-c:a", "libmp3lame", "-q:a", "4"]
    err = "ffmpeg failed"
    for codec in (["-c", "copy"], reencode):
        try:
            r = subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0",
                 "-i", lst] + codec + [out_path],
                capture_output=True, text=True, timeout=300)
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            continue
        if r.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
            try: os.remove(lst)
            except OSError: pass
            return True, ""
        tail = [l for l in r.stderr.strip().splitlines() if l.strip()]
        err = tail[-1] if tail else err
    return False, err


def _silences(path: str) -> List[tuple]:
    """[(start, end), ...] of pauses in an audio file (ffmpeg silencedetect)."""
    try:
        r = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostats", "-i", path,
             "-af", "silencedetect=noise=-32dB:d=0.22", "-f", "null", "-"],
            capture_output=True, text=True, timeout=60)
    except Exception:
        return []
    out = []
    for line in r.stderr.splitlines():
        m = re.search(r"silence_end: ([\d.]+) \| silence_duration: ([\d.]+)", line)
        if m:
            end, d = float(m.group(1)), float(m.group(2))
            out.append((end - d, end))
    return out


def _prop_times(weights: List[float], t0: float, dur: float, sils: List[tuple]) -> List[float]:
    """Sentence start times inside one chunk when the engine gives no word
    events: spread `dur` by weight, then snap each boundary to the nearest real
    pause (<= 0.8 s away) so the estimate lands on the actual gap."""
    total = sum(weights) or 1.0
    rel, acc = [], 0.0
    for w in weights:
        rel.append(acc / total * dur); acc += w
    if sils and len(rel) > 1:
        ends = [e for _, e in sils if e < dur - 0.15]
        prev = 0.0
        for k in range(1, len(rel)):
            cand = [(abs(e - rel[k]), e) for e in ends
                    if abs(e - rel[k]) <= 0.8 and e > prev + 0.25]
            rel[k] = min(cand)[1] if cand else max(rel[k], prev + 0.05)
            prev = rel[k]
    return [t0 + t for t in rel]


class Timeline:
    """Sentence / word timing of one synthesised chapter.  All times are RAW
    seconds of the 1.0x audio; divide by the playback speed for wall-clock."""

    def __init__(self, spans: List[Tuple[int, int]], meta: dict):
        self.spans  = spans
        self.starts = [s for s, _ in spans]
        self.dur    = float(meta.get("dur") or 0.0)
        sent = list(meta.get("sent") or [])
        if len(sent) != len(spans):      # stale / foreign data: spread by position
            total = max(1, spans[-1][1] if spans else 1)
            sent = [self.dur * s / total for s in self.starts]
        self.sent   = sent
        self.words  = [tuple(w) for w in (meta.get("words") or [])]
        self.wtimes = [w[0] for w in self.words]

    def sentence_at(self, raw: float) -> int:
        return max(0, bisect.bisect_right(self.sent, raw) - 1)

    def word_at(self, raw: float) -> Optional[Tuple[int, int]]:
        if not self.words:
            return None
        k = bisect.bisect_right(self.wtimes, raw) - 1
        if k < 0:
            return None
        return (self.words[k][1], self.words[k][2])

    def time_for_char(self, pos: int) -> float:
        if not self.sent:
            return 0.0
        return self.sent[max(0, bisect.bisect_right(self.starts, pos) - 1)]

    def skip_target(self, raw: float, delta: int) -> Optional[float]:
        """Raw time to seek to for a skip of `delta` sentences, or None."""
        n = len(self.sent)
        if n == 0:
            return None
        cur = self.sentence_at(raw)
        if delta > 0:
            tgt = cur + delta
            return self.sent[tgt] if tgt < n else None
        back = -delta
        if raw - self.sent[cur] > 1.5:    # well into a sentence: first go to its start
            back -= 1
        return self.sent[max(0, cur - back)]


def synthesize_chapter(text: str, engine: str, voice: str, workdir: str,
                       cancel: threading.Event, progress=None):
    """Synthesise a whole chapter into ONE audio file inside `workdir`.
    Returns (audio_path, meta) — meta holds the sentence/word timing tables —
    or None when `cancel` was set.  Raises SynthError on failure."""
    mgr     = get_manager()
    backend = mgr._backends.get(engine)
    spans   = sentence_spans(text)
    if not spans:
        raise SynthError("chapter has no readable text")
    chunks  = plan_chunks(spans)
    ext     = mgr.output_ext(engine)
    is_edge = (engine == "edge-tts")
    files: List[str] = []
    sent  = [0.0] * len(spans)
    words: List[list] = []
    t_off = 0.0

    for ci, (cs, ce, i0, i1) in enumerate(chunks):
        if cancel.is_set():
            return None
        if progress:
            progress(ci, len(chunks))
        out = os.path.join(workdir, f"chunk_{ci:04d}{ext}")
        # same length as the source slice, so offsets stay valid
        raw = text[cs:ce].replace("\n", " ").replace("\r", " ")
        spoken, remap = apply_lexicon(raw)
        events: List[tuple] = []
        if is_edge:
            ok, events = backend.generate_chunk_with_timing(spoken, voice, 1.0, out)
        else:
            ok = mgr.synthesize(engine, spoken, voice, 1.0, out)
        if cancel.is_set():
            return None
        if not ok or not os.path.exists(out):
            raise SynthError(getattr(backend, "last_error", "")
                             or f"synthesis failed on chunk {ci + 1}/{len(chunks)}")
        dur = _audio_duration(out)
        if dur <= 0:
            dur = (events[-1][0] + 0.4) if events else max(0.5, len(raw.split()) / 2.3)

        if events:
            # Edge: real word-boundary events → exact word AND sentence times
            cstarts = [cs + remap(i) for (_, i, _) in events]
            for (t, i, wl) in events:
                a = cs + remap(i)
                b = cs + remap(i + max(wl, 1))
                words.append([round(t_off + t, 3), a, max(b, a + 1)])
            for si in range(i0, i1 + 1):
                if si == i0:
                    t = t_off
                else:
                    k = bisect.bisect_left(cstarts, spans[si][0])
                    t = t_off + (max(0.0, events[k][0] - 0.03) if k < len(events) else dur)
                sent[si] = round(max(t, sent[si - 1] if si else 0.0), 3)
        else:
            weights = [len(text[s:e].split()) + 1.5 for (s, e) in spans[i0:i1 + 1]]
            for k, t in enumerate(_prop_times(weights, t_off, dur, _silences(out))):
                si = i0 + k
                sent[si] = round(max(t, sent[si - 1] if si else 0.0), 3)
        files.append(out)
        t_off += dur

    merged = os.path.join(workdir, "chapter" + ext)
    ok, err = _merge_audio(files, merged, ext)
    if not ok:
        raise SynthError(f"could not merge audio: {err}")
    for f in files:
        try: os.remove(f)
        except OSError: pass
    total = _audio_duration(merged) or t_off
    meta = {"v": 2, "dur": round(total, 3), "sent": sent, "words": words,
            "chars": len(text), "file": os.path.basename(merged)}
    log.debug("synthesized %d chars → %d sentences, %d chunks, %.1fs (%d word events)",
              len(text), len(spans), len(chunks), total, len(words))
    return merged, meta


# ─── Audio backends: mpv (preferred) and ffplay (fallback) ────────────────────

def _kill_proc(proc):
    """Terminate an audio process, even one frozen by SIGSTOP (a stopped
    process never acts on SIGTERM until it is continued, so pausing and then
    quitting / changing chapter used to leave orphaned processes)."""
    if proc is None:
        return
    try:
        if proc.poll() is None:
            try: proc.send_signal(signal.SIGCONT)
            except Exception: pass
            proc.terminate()
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                proc.kill()
    except Exception:
        pass


PLAYER_PREF = "auto"          # "auto" | "mpv" | "ffplay"   (config "player")


def set_player_pref(value):
    global PLAYER_PREF
    PLAYER_PREF = str(value or "auto").strip().lower()


def _want_mpv() -> bool:
    pref = os.environ.get("READALOUD_PLAYER", PLAYER_PREF).strip().lower()
    return pref != "ffplay" and bool(shutil.which("mpv"))


def _atempo_chain(speed: float) -> str:
    tempo, chain = speed, []
    while tempo > 2.0:
        chain.append("atempo=2.0"); tempo /= 2.0
    chain.append(f"atempo={tempo:.3f}")
    return ",".join(chain)


class _FfplayAudio:
    """ffplay playing ONE file.  Fallback backend: ffplay has no control
    channel, so seek / speed respawn the process at the new position (cheap
    now that the chapter is a single seekable file) and the position is a
    wall-clock estimate.  Pause is SIGSTOP / SIGCONT."""
    name = "ffplay"

    def __init__(self, path: str, start_raw: float, speed: float, paused: bool = False):
        self.speed   = speed
        self._base   = start_raw
        self._t0     = time.time()
        self._paused = False
        self._frozen = start_raw
        self._proc = subprocess.Popen(
            ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet",
             "-ss", f"{start_raw:.3f}", "-i", path, "-af", _atempo_chain(speed)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        if paused:
            self.set_pause(True)

    def alive(self) -> bool:
        return self._proc.poll() is None

    def position(self) -> Optional[float]:
        if self._paused:
            return self._frozen
        return self._base + (time.time() - self._t0) * self.speed

    def set_pause(self, paused: bool):
        if paused == self._paused:
            return
        try:
            if paused:
                self._frozen = self.position()
                self._proc.send_signal(signal.SIGSTOP)
            else:
                self._base, self._t0 = self._frozen, time.time()
                self._proc.send_signal(signal.SIGCONT)
        except Exception:
            pass
        self._paused = paused

    def seek(self, raw: float) -> bool:      # no in-place seek → caller respawns
        return False

    def set_speed(self, speed: float) -> bool:
        return False

    def stop(self):
        _kill_proc(self._proc)


class _MpvAudio:
    """mpv driven over its JSON IPC socket: seek, pause and speed are commands
    (no restart, no gap, no SIGSTOP), speed is pitch-corrected, and `time-pos`
    is the REAL audio clock — the highlight follows the audio, not a guess."""
    name = "mpv"

    def __init__(self, path: str, start_raw: float, speed: float, paused: bool = False):
        self._lock = threading.Lock()
        self._rid  = 0
        self._buf  = b""
        self._sock_path = os.path.join(
            tempfile.gettempdir(), f"readaloud-mpv-{os.getpid()}-{id(self) & 0xffffff:x}.sock")
        args = ["mpv", "--no-config", "--no-video", "--no-terminal", "--really-quiet",
                "--force-window=no", "--audio-display=no", "--idle=no",
                "--keep-open=no", "--gapless-audio=no", "--audio-pitch-correction=yes",
                "--no-input-default-bindings",
                f"--input-ipc-server={self._sock_path}",
                f"--start={start_raw:.3f}", f"--speed={speed:.3f}",
                "--pause=yes" if paused else "--pause=no"]
        args += os.environ.get("READALOUD_MPV_ARGS", "").split()
        args.append(path)
        self._proc = subprocess.Popen(args, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self._s = None
        deadline = time.time() + 4.0
        while time.time() < deadline:
            if self._proc.poll() is not None:
                raise RuntimeError(f"mpv exited immediately (code {self._proc.returncode})")
            if os.path.exists(self._sock_path):
                try:
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s.settimeout(0.4)
                    s.connect(self._sock_path)
                    self._s = s
                    break
                except OSError:
                    pass
            time.sleep(0.03)
        if self._s is None:
            _kill_proc(self._proc)
            raise RuntimeError("mpv IPC socket did not appear")

    def _cmd(self, *args):
        with self._lock:
            self._rid += 1
            rid = self._rid
            self._s.sendall((json.dumps({"command": list(args), "request_id": rid}) + "\n").encode())
            deadline = time.time() + 1.0
            while time.time() < deadline:
                while b"\n" in self._buf:
                    line, self._buf = self._buf.split(b"\n", 1)
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    if msg.get("request_id") == rid:
                        if msg.get("error") != "success":
                            raise RuntimeError(str(msg.get("error")))
                        return msg.get("data")
                try:
                    chunk = self._s.recv(65536)
                except socket.timeout:
                    continue
                if not chunk:
                    raise ConnectionError("mpv closed the IPC socket")
                self._buf += chunk
            raise TimeoutError("mpv IPC timeout")

    def alive(self) -> bool:
        return self._proc.poll() is None

    def position(self) -> Optional[float]:
        try:
            v = self._cmd("get_property", "time-pos")
            return float(v) if v is not None else None
        except Exception:
            return None

    def set_pause(self, paused: bool):
        try: self._cmd("set_property", "pause", bool(paused))
        except Exception as e: log.warning("mpv pause failed: %s", e)

    def seek(self, raw: float) -> bool:
        try:
            self._cmd("seek", float(raw), "absolute+exact")
            return True
        except Exception as e:
            log.warning("mpv seek failed: %s", e)
            return False

    def set_speed(self, speed: float) -> bool:
        try:
            self._cmd("set_property", "speed", float(speed))
            return True
        except Exception as e:
            log.warning("mpv speed failed: %s", e)
            return False

    def stop(self):
        try:
            if self._proc.poll() is None and self._s is not None:
                self._s.settimeout(0.2)
                self._s.sendall(b'{"command": ["quit"]}\n')
        except Exception:
            pass
        _kill_proc(self._proc)
        try: self._s and self._s.close()
        except Exception: pass
        try: os.unlink(self._sock_path)
        except OSError: pass


# ─── Player ───────────────────────────────────────────────────────────────────

class _Run:
    """One playback attempt.  Threads of an abandoned run can never touch the
    player: every state write is guarded by `player._run_ctx is run`."""
    def __init__(self):
        self.stop = threading.Event()
        self.cmds: "queue.Queue[tuple]" = queue.Queue()


class Player:
    def __init__(self):
        self.state         = "idle"
        self.chunk_idx     = 0
        self.total_chunks  = 0
        self.error_msg     = ""
        self.notice        = ""      # transient info line (e.g. engine fallback)
        self.chapter_len   = 0
        self.raw_pos       = 0.0     # position in the 1.0x audio, seconds
        self.duration      = 0.0     # chapter length at 1.0x, seconds
        self.speed         = 1.0
        self.est_char_pos  = 0       # char currently being spoken (word, else sentence start)
        self.hl_sentence: Optional[Tuple[int, int]] = None
        self.hl_word:     Optional[Tuple[int, int]] = None
        self.timeline: Optional[Timeline] = None
        self.on_done       = None
        self._audio        = None
        self._audio_path   = ""
        self._thread       = None
        self._run_ctx: Optional[_Run] = None
        self._pause_want   = False
        self._paused       = False
        self._mpv_failed   = False
        # F5-TTS animation
        self._anim_idx     = 0
        self._anim_ts      = 0.0

    @property
    def anim_frame(self) -> str:
        return F5_ANIM[self._anim_idx % len(F5_ANIM)]

    def _tick_anim(self):
        now = time.time()
        if now - self._anim_ts > 0.25:
            self._anim_idx += 1
            self._anim_ts = now

    @property
    def backend_name(self) -> str:
        a = self._audio
        if a is not None:
            return a.name
        return "mpv" if (_want_mpv() and not self._mpv_failed) else "ffplay"

    # ── Public control ────────────────────────────────────────────────────────

    def play(self, text: str, voice: str, speed: float, engine: str, start_char: int = 0):
        """Synthesise `text` live, then play it."""
        self._begin()
        run = self._run_ctx
        self._thread = threading.Thread(
            target=self._run_live, args=(run, text, voice, speed, engine, start_char), daemon=True)
        self._thread.start()

    def play_cached(self, audio: str, meta: dict, text: str, speed: float, start_char: int = 0):
        """Play a pre-synthesised chapter (cache hit)."""
        self._begin()
        run = self._run_ctx
        self._thread = threading.Thread(
            target=self._playback, args=(run, audio, meta, text, speed, start_char, None), daemon=True)
        self._thread.start()

    def _begin(self):
        self.stop()
        self.notice = ""
        self.error_msg = ""
        self._run_ctx = _Run()
        self._pause_want = False
        self._paused = False
        self.chapter_len = 0
        self.raw_pos = 0.0
        self.duration = 0.0
        self.est_char_pos = 0
        self.hl_sentence = self.hl_word = None
        self.timeline = None

    def stop(self):
        run, self._run_ctx = self._run_ctx, None
        if run:
            run.stop.set()
        a = self._audio
        if a is not None:
            a.stop()
        th = self._thread
        if th and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=3)
        self._audio = None
        self._thread = None
        self.state = "idle"
        self.est_char_pos = 0
        self.raw_pos = 0.0
        self.hl_sentence = self.hl_word = None
        log.debug("player stopped")

    def toggle_pause(self):
        if self.state in ("playing", "paused"):
            self._pause_want = not self._pause_want

    def seek_raw(self, raw: float, snap: bool = False) -> bool:
        run, tl = self._run_ctx, self.timeline
        if run is None or tl is None or self.state not in ("playing", "paused"):
            return False
        if snap:
            raw = tl.sent[tl.sentence_at(raw)]
        run.cmds.put(("seek", raw))
        return True

    def skip(self, delta: int) -> bool:
        tl = self.timeline
        if tl is None or self.state not in ("playing", "paused"):
            return False
        tgt = tl.skip_target(self.raw_pos, delta)
        return self.seek_raw(tgt) if tgt is not None else False

    def set_speed(self, new_speed: float) -> bool:
        """Change the speed of the chapter that is already playing (or paused)
        — no re-synthesis, no re-billing.  Returns False when nothing is live
        (still loading, idle) so the caller can fall back to a restart."""
        run = self._run_ctx
        if run is None or self.state not in ("playing", "paused") or self._audio is None:
            return False
        run.cmds.put(("speed", new_speed))
        return True

    # ── Worker threads ────────────────────────────────────────────────────────

    def _mine(self, run: _Run) -> bool:
        return self._run_ctx is run and not run.stop.is_set()

    def _run_live(self, run: _Run, text: str, voice: str, speed: float,
                  engine: str, start_char: int):
        mgr = get_manager()
        is_f5 = (engine == "f5-tts")
        if not self._mine(run):
            return
        self.state = "generating" if is_f5 else "loading"
        self.error_msg = ""
        tmpdir = tempfile.mkdtemp(prefix="readaloud_")
        log.debug("Player live engine=%s voice=%s speed=%s len=%d", engine, voice, speed, len(text))

        def progress(i, n):
            if self._mine(run):
                self.chunk_idx, self.total_chunks = i, n
                if is_f5:
                    self._tick_anim()

        try:
            res = synthesize_chapter(text, engine, voice, tmpdir, run.stop, progress)
        except SynthError as e:
            detail = str(e)
            log.error("%s: %s", engine, detail)
            fb = None if not self._mine(run) else mgr.fallback_for(engine)
            if fb:
                # Redo the whole chapter on the offline engine — mixing mp3 and
                # wav chunks in one file is not safe.
                fb_engine, fb_voice = fb
                self.notice = (f"{ENGINE_META[engine]['label']}: {detail}"
                               f" — using {ENGINE_META[fb_engine]['label']}")
                log.warning("falling back %s -> %s (%s)", engine, fb_engine, fb_voice)
                self._cleanup(tmpdir)
                self._run_live(run, text, fb_voice, speed, fb_engine, start_char)
                return
            self._cleanup(tmpdir)
            if self._mine(run):
                self.state = "error"
                self.error_msg = f"{engine}: {detail}"
            return
        except Exception as e:
            log.exception("synthesis crashed")
            self._cleanup(tmpdir)
            if self._mine(run):
                self.state = "error"
                self.error_msg = f"{engine}: {type(e).__name__}: {e}"
            return
        if res is None or not self._mine(run):
            self._cleanup(tmpdir)
            if self._mine(run):
                self.state = "idle"
            return
        audio, meta = res
        self._playback(run, audio, meta, text, speed, start_char, tmpdir)

    def _make_audio(self, path: str, start_raw: float, speed: float, paused: bool = False):
        if _want_mpv() and not self._mpv_failed:
            try:
                return _MpvAudio(path, start_raw, speed, paused)
            except Exception as e:
                self._mpv_failed = True
                self.notice = f"mpv failed ({e}) — using ffplay"
                log.warning("mpv unavailable: %s", e)
        return _FfplayAudio(path, start_raw, speed, paused)

    def _update_hl(self, raw: float):
        tl = self.timeline
        if tl is None or not tl.spans:
            return
        sent = tl.spans[tl.sentence_at(raw)]
        word = tl.word_at(raw)
        if word and not (sent[0] <= word[0] < sent[1] + 1):
            word = None
        self.hl_sentence, self.hl_word = sent, word
        self.est_char_pos = word[0] if word else sent[0]

    def _respawn(self, run: _Run, start_raw: float, speed: float):
        old = self._audio
        if old is not None:
            old.stop()
        try:
            self._audio = self._make_audio(self._audio_path, start_raw, speed, self._paused)
        except Exception as e:
            log.exception("respawn failed")
            self._audio = None
            if self._mine(run):
                self.state = "error"
                self.error_msg = f"playback: {e}"
            run.stop.set()

    def _drain_cmds(self, run: _Run):
        while True:
            try:
                cmd, arg = run.cmds.get_nowait()
            except queue.Empty:
                return
            a = self._audio
            if a is None:
                return
            if cmd == "seek":
                raw = max(0.0, min(float(arg), max(0.0, self.duration - 0.2)))
                if not a.seek(raw):
                    self._respawn(run, raw, self.speed)
                self.raw_pos = raw
                self._update_hl(raw)
            elif cmd == "speed":
                new = float(arg)
                if not a.set_speed(new):
                    self._respawn(run, self.raw_pos, new)
                self.speed = new

    def _playback(self, run: _Run, audio: str, meta: dict, text: str, speed: float,
                  start_char: int, tmpdir: Optional[str]):
        if not self._mine(run):
            self._cleanup(tmpdir); return
        tl = Timeline(sentence_spans(text), meta)
        self.timeline    = tl
        self.duration    = float(meta.get("dur") or 0.0)
        self.chapter_len = len(text)
        self.speed       = speed
        self._audio_path = audio
        start_raw = tl.time_for_char(start_char) if start_char > 0 else 0.0
        self.raw_pos = start_raw
        self._update_hl(start_raw)
        try:
            self._audio = self._make_audio(audio, start_raw, speed)
        except Exception as e:
            log.exception("could not start playback")
            self._cleanup(tmpdir)
            if self._mine(run):
                self.state = "error"
                self.error_msg = f"playback: {e}"
            return
        self.state = "playing"
        log.debug("playback start via %s at %.1fs, dur=%.1fs", self._audio.name, start_raw, self.duration)
        try:
            while not run.stop.is_set():
                self._drain_cmds(run)
                a = self._audio
                if a is None:
                    break
                if self._pause_want != self._paused:
                    a.set_pause(self._pause_want)
                    self._paused = self._pause_want
                    self.state = "paused" if self._paused else "playing"
                if not a.alive():
                    break
                pos = a.position()
                if pos is not None:
                    self.raw_pos = max(0.0, min(pos, self.duration or pos))
                    self._update_hl(self.raw_pos)
                time.sleep(0.05)
        except Exception as e:
            log.exception("playback loop error")
            if self._mine(run):
                self.state = "error"
                self.error_msg = str(e)
        finally:
            a, self._audio = self._audio, None
            if a is not None:
                a.stop()
            self._cleanup(tmpdir)
        if not self._mine(run) or self.state == "error":
            return
        if self.duration and self.raw_pos < self.duration - 2.5:
            self.state = "error"
            self.error_msg = f"player exited early at {self.raw_pos:.0f}s of {self.duration:.0f}s"
            log.error(self.error_msg)
            return
        self.state = "done"
        log.debug("chapter done")
        if self.on_done:
            self.on_done()

    def _cleanup(self, tmpdir):
        if tmpdir:
            try: shutil.rmtree(tmpdir, ignore_errors=True)
            except Exception: pass


# ─── Preload cache ────────────────────────────────────────────────────────────

CACHE_DIR     = CONFIG_DIR / "cache"
PRELOAD_AHEAD = 2   # how many chapters ahead to pre-synthesize

class PreloadCache:
    """
    Pre-synthesizes the next PRELOAD_AHEAD chapters in background threads.
    Cache entries live on disk at CACHE_DIR/<key>/ and survive between
    engine/voice/speed changes only when the key still matches.

    Key format:  {ch_idx}_{engine}_{voice}
    Speed is NOT part of the key: no engine's audio depends on it (it is applied
    at playback), so changing speed reuses the cache — which matters for Azure,
    where every re-synthesis is billed.  All timings are stored at 1.0x.
    Each entry contains:
        chapter.{ext}  — the whole chapter as ONE seekable audio file
        meta.json      — duration + sentence / word timing tables
        .done          — sentinel written last (entry only usable when present)
    """

    def __init__(self):
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        self._lock     = threading.Lock()
        # Online engines (Edge / Azure) rate-limit parallel connections: preloads
        # for online engines run one chapter at a time.
        self._online_lock = threading.Lock()
        self._workers: Dict[int, threading.Thread] = {}   # ch_idx → thread
        self._cancel:  Dict[int, threading.Event]  = {}   # ch_idx → stop event
        self._gc()

    # ── Public API ────────────────────────────────────────────────────────────

    def key(self, ch_idx: int, engine: str, voice: str, speed: float) -> str:
        safe_voice = re.sub(r'[^\w.-]', '_', voice)
        safe_eng   = re.sub(r'[^\w.-]', '_', engine)
        return f"{ch_idx}_{safe_eng}_{safe_voice}"     # `speed` kept for call-site compat

    def warm(self, ch_idx: int, engine: str, voice: str, speed: float) -> bool:
        """True if a complete cached entry exists for this chapter."""
        entry = CACHE_DIR / self.key(ch_idx, engine, voice, speed)
        return (entry / ".done").exists() and (entry / "meta.json").exists()

    def get_entry(self, ch_idx: int, engine: str, voice: str,
                  speed: float) -> Optional[tuple]:
        """(audio_path, meta) if the cache is warm, else None."""
        entry = CACHE_DIR / self.key(ch_idx, engine, voice, speed)
        if not self.warm(ch_idx, engine, voice, speed):
            return None
        try:
            meta = json.loads((entry / "meta.json").read_text())
        except Exception as e:
            log.warning("preload: unreadable meta.json ch=%d: %s", ch_idx, e)
            return None
        audio = entry / str(meta.get("file", ""))
        if not audio.is_file():
            return None
        return str(audio), meta

    def prime(self, chapters: list, from_idx: int,
              engine: str, voice: str, speed: float):
        """Kick off background synthesis for the next PRELOAD_AHEAD chapters
        starting at from_idx.  Already-warm or already-running entries are
        skipped.  Entries for chapters we no longer need are cancelled."""
        wanted = set()
        for offset in range(1, PRELOAD_AHEAD + 1):
            ci = from_idx + offset
            if ci < len(chapters):
                wanted.add(ci)

        with self._lock:
            for ci in list(self._workers.keys()):
                if ci not in wanted:
                    evt = self._cancel.get(ci)
                    if evt:
                        evt.set()
                    self._workers.pop(ci, None)
                    self._cancel.pop(ci, None)

            for ci in wanted:
                if self.warm(ci, engine, voice, speed):
                    continue
                if ci in self._workers and self._workers[ci].is_alive():
                    continue
                _, text = chapters[ci]
                evt = threading.Event()
                self._cancel[ci] = evt
                t = threading.Thread(
                    target=self._synthesize,
                    args=(ci, text, engine, voice, speed, evt),
                    daemon=True)
                self._workers[ci] = t
                t.start()
                log.debug("preload: queued ch=%d engine=%s voice=%s", ci, engine, voice)

    def invalidate(self):
        """Cancel all running workers and wipe the cache directory."""
        with self._lock:
            for evt in self._cancel.values():
                evt.set()
            self._workers.clear()
            self._cancel.clear()
        try:
            shutil.rmtree(str(CACHE_DIR), ignore_errors=True)
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            log.debug("preload: cache invalidated")
        except Exception as e:
            log.warning("preload: invalidate error: %s", e)

    def invalidate_chapter(self, ch_idx: int):
        """Cancel and remove a single chapter's cache entry."""
        with self._lock:
            evt = self._cancel.pop(ch_idx, None)
            if evt:
                evt.set()
            self._workers.pop(ch_idx, None)
        prefix = f"{ch_idx}_"
        try:
            for entry in CACHE_DIR.iterdir():
                if entry.name.startswith(prefix):
                    shutil.rmtree(str(entry), ignore_errors=True)
        except Exception:
            pass

    def status(self, ch_idx: int, engine: str, voice: str, speed: float) -> str:
        """'warm'|'loading'|'idle' for debug display."""
        if self.warm(ch_idx, engine, voice, speed):
            return "warm"
        with self._lock:
            t = self._workers.get(ch_idx)
            if t and t.is_alive():
                return "loading"
        return "idle"

    # ── Background worker ─────────────────────────────────────────────────────

    def _synthesize(self, ch_idx: int, text: str, engine: str,
                    voice: str, speed: float, cancel: threading.Event):
        """Serialise online-engine preloads; offline engines run in parallel."""
        if ENGINE_META.get(engine, {}).get("type") != "online":
            self._synthesize_impl(ch_idx, text, engine, voice, speed, cancel)
            return
        while not self._online_lock.acquire(timeout=0.5):
            if cancel.is_set():
                return
        try:
            if not cancel.is_set():
                self._synthesize_impl(ch_idx, text, engine, voice, speed, cancel)
        finally:
            self._online_lock.release()

    def _synthesize_impl(self, ch_idx: int, text: str, engine: str,
                         voice: str, speed: float, cancel: threading.Event):
        k     = self.key(ch_idx, engine, voice, speed)
        entry = CACHE_DIR / k
        if self.warm(ch_idx, engine, voice, speed):
            log.debug("preload: ch=%d already warm, skipping", ch_idx)
            return

        # Build in a tmp dir, then rename, so a half-written entry is never read.
        tmp_entry = CACHE_DIR / (k + ".tmp")
        try:
            shutil.rmtree(str(tmp_entry), ignore_errors=True)
            tmp_entry.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            log.warning("preload: mkdir failed ch=%d: %s", ch_idx, e)
            return
        try:
            res = synthesize_chapter(text, engine, voice, str(tmp_entry), cancel)
        except SynthError as e:
            log.warning("preload: ch=%d synthesis failed (%s: %s)", ch_idx, engine, e)
            shutil.rmtree(str(tmp_entry), ignore_errors=True)
            return
        except Exception:
            log.exception("preload: ch=%d crashed", ch_idx)
            shutil.rmtree(str(tmp_entry), ignore_errors=True)
            return
        if res is None or cancel.is_set():
            shutil.rmtree(str(tmp_entry), ignore_errors=True)
            log.debug("preload: ch=%d cancelled", ch_idx)
            return
        audio, meta = res
        try:
            (tmp_entry / "meta.json").write_text(json.dumps(meta))
            if entry.exists():
                shutil.rmtree(str(entry), ignore_errors=True)
            tmp_entry.rename(entry)
            (entry / ".done").touch()
            log.info("preload: ch=%d warm (%.0fs audio, %d sentences, engine=%s)",
                     ch_idx, meta.get("dur", 0), len(meta.get("sent", [])), engine)
        except Exception as e:
            log.warning("preload: finalise failed ch=%d: %s", ch_idx, e)
            shutil.rmtree(str(tmp_entry), ignore_errors=True)

    def _gc(self):
        """Remove cache entries older than 2 hours to avoid stale disk use."""
        cutoff = time.time() - 7200
        try:
            for entry in CACHE_DIR.iterdir():
                if entry.is_dir():
                    try:
                        if entry.stat().st_mtime < cutoff:
                            shutil.rmtree(str(entry), ignore_errors=True)
                    except Exception:
                        pass
        except Exception:
            pass


# ─── Remote control: unix socket + MPRIS ──────────────────────────────────────
# `readaloud --ctl toggle` (or playerctl / media keys via MPRIS) drives a
# running instance without focusing the terminal — bind them in Hyprland.

CTL_COMMANDS = ("toggle", "play", "pause", "stop", "next", "prev",
                "skip-fwd", "skip-back", "speed-up", "speed-down",
                "sleep", "export", "status")


def ctl_socket_path() -> str:
    base = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    return os.path.join(base, "readaloud.sock")


class ControlServer(threading.Thread):
    """Line-based command socket.  Commands are queued and executed by the TUI's
    main loop (curses is not thread-safe); `status` answers JSON directly."""

    def __init__(self, tui):
        super().__init__(daemon=True)
        self.tui   = tui
        self.path  = ctl_socket_path()
        self.error = ""
        self._srv  = None
        self._halt = threading.Event()

    def start_server(self) -> bool:
        try:
            if os.path.exists(self.path):
                probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                probe.settimeout(0.5)
                try:
                    probe.connect(self.path)
                    live = True              # someone answers: another instance owns it
                except OSError:
                    live = False             # stale file left by a crashed run
                finally:
                    probe.close()
                if live:
                    self.error = "owned by another instance"
                    log.warning("control socket: %s", self.error)
                    return False
                os.unlink(self.path)
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.bind(self.path)
            os.chmod(self.path, 0o600)
            s.listen(4)
            s.settimeout(0.5)
            self._srv = s
            self.start()
            return True
        except OSError as e:
            self.error = str(e)
            log.warning("control socket unavailable: %s", e)
            return False

    def run(self):
        while not self._halt.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                self._handle(conn)
            except Exception:
                log.exception("control connection error")
            finally:
                try: conn.close()
                except OSError: pass

    def _handle(self, conn):
        conn.settimeout(2.0)
        data = b""
        while b"\n" not in data and len(data) < 4096:
            chunk = conn.recv(1024)
            if not chunk:
                break
            data += chunk
        cmd = data.decode("utf-8", "replace").strip()
        if not cmd:
            return
        name = cmd.split()[0].lower()
        if name == "status":
            reply = json.dumps(self.tui.ctl_status())
        elif name in CTL_COMMANDS:
            self.tui._ctl_q.put(cmd)
            reply = "ok"
        else:
            reply = "error: unknown command (" + ", ".join(CTL_COMMANDS) + ")"
        conn.sendall((reply + "\n").encode())

    def close(self):
        self._halt.set()
        try:
            if self._srv:
                self._srv.close()
        except OSError:
            pass
        if self._srv is not None:            # never delete another instance's socket
            try: os.unlink(self.path)
            except OSError: pass


def ctl_main(args: List[str]) -> int:
    """`readaloud --ctl <command>`: talk to a running instance."""
    if not args:
        print("usage: readaloud --ctl <command>\n  commands: " + ", ".join(CTL_COMMANDS)
              + "\n  sleep takes 15|30|45|60|chapter|off")
        return 2
    path = ctl_socket_path()
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(3.0)
        s.connect(path)
        s.sendall((" ".join(args) + "\n").encode())
        reply = b""
        while not reply.endswith(b"\n"):
            chunk = s.recv(4096)
            if not chunk:
                break
            reply += chunk
        print(reply.decode("utf-8", "replace").strip())
        return 0 if not reply.startswith(b"error") else 1
    except OSError as e:
        print(f"readaloud is not running (no control socket at {path}): {e}")
        return 1


class MprisService(threading.Thread):
    """Optional MPRIS2 player (needs `pip install dbus-next`): media keys,
    playerctl, Waybar / eww / hyprlock widgets.  Quietly stays off when
    dbus-next or a session bus is missing (see `.error`)."""

    def __init__(self, tui):
        super().__init__(daemon=True)
        self.tui    = tui
        self.error  = ""
        self.active = False
        self._halt  = False

    def stop(self):
        self._halt = True

    def run(self):
        if os.environ.get("READALOUD_MPRIS", "1").strip().lower() in ("0", "off", "false", "no"):
            self.error = "disabled"
            return
        try:
            import asyncio
            asyncio.run(self._main())
        except ImportError:
            self.error = "dbus-next not installed"
        except Exception as e:
            if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
                self.error = "no D-Bus session bus"
            else:
                self.error = f"{type(e).__name__}: {e}"[:60]
            log.warning("MPRIS stopped: %s (%s: %s)", self.error, type(e).__name__, e)

    async def _main(self):
        import asyncio
        from dbus_next.aio import MessageBus
        from dbus_next.service import ServiceInterface, method, dbus_property
        from dbus_next import Variant, PropertyAccess, RequestNameReply

        tui = self.tui

        def send(cmd):
            tui._ctl_q.put(cmd)

        def status():
            return tui.ctl_status()

        def metadata():
            st = status()
            md = {"mpris:trackid": Variant("o", f"/org/readaloud/track/{st['chapter']}"),
                  "xesam:title":   Variant("s", st["title"] or ""),
                  "xesam:album":   Variant("s", st["file"] or "")}
            if st["duration"] > 0:
                md["mpris:length"] = Variant("x", int(st["duration"] * 1_000_000))
            return md

        def playback_status():
            return {"playing": "Playing", "paused": "Paused"}.get(status()["state"], "Stopped")

        class Root(ServiceInterface):
            def __init__(self):
                super().__init__("org.mpris.MediaPlayer2")

            @method()
            def Raise(self): pass

            @method()
            def Quit(self): pass

            @dbus_property(access=PropertyAccess.READ)
            def CanQuit(self) -> "b": return False

            @dbus_property(access=PropertyAccess.READ)
            def CanRaise(self) -> "b": return False

            @dbus_property(access=PropertyAccess.READ)
            def HasTrackList(self) -> "b": return False

            @dbus_property(access=PropertyAccess.READ)
            def Identity(self) -> "s": return "readaloud"

            @dbus_property(access=PropertyAccess.READ)
            def SupportedUriSchemes(self) -> "as": return []

            @dbus_property(access=PropertyAccess.READ)
            def SupportedMimeTypes(self) -> "as": return []

        class PlayerIface(ServiceInterface):
            def __init__(self):
                super().__init__("org.mpris.MediaPlayer2.Player")

            @method()
            def Next(self): send("next")

            @method()
            def Previous(self): send("prev")

            @method()
            def Pause(self): send("pause")

            @method()
            def PlayPause(self): send("toggle")

            @method()
            def Play(self): send("play")

            @method()
            def Stop(self): send("stop")

            @method()
            def Seek(self, offset: "x"): send("skip-fwd" if offset > 0 else "skip-back")

            @method()
            def SetPosition(self, track_id: "o", position: "x"): pass

            @dbus_property(access=PropertyAccess.READ)
            def PlaybackStatus(self) -> "s": return playback_status()

            @dbus_property(access=PropertyAccess.READ)
            def Metadata(self) -> "a{sv}": return metadata()

            @dbus_property(access=PropertyAccess.READ)
            def Position(self) -> "x": return int(status()["position"] * 1_000_000)

            @dbus_property(access=PropertyAccess.READ)
            def Rate(self) -> "d": return float(status()["speed"])

            @dbus_property(access=PropertyAccess.READ)
            def MinimumRate(self) -> "d": return 0.75

            @dbus_property(access=PropertyAccess.READ)
            def MaximumRate(self) -> "d": return 2.0

            @dbus_property(access=PropertyAccess.READ)
            def Volume(self) -> "d": return 1.0

            @dbus_property(access=PropertyAccess.READ)
            def CanGoNext(self) -> "b": return True

            @dbus_property(access=PropertyAccess.READ)
            def CanGoPrevious(self) -> "b": return True

            @dbus_property(access=PropertyAccess.READ)
            def CanPlay(self) -> "b": return True

            @dbus_property(access=PropertyAccess.READ)
            def CanPause(self) -> "b": return True

            @dbus_property(access=PropertyAccess.READ)
            def CanSeek(self) -> "b": return False

            @dbus_property(access=PropertyAccess.READ)
            def CanControl(self) -> "b": return True

        bus = await MessageBus().connect()
        root, player = Root(), PlayerIface()
        bus.export("/org/mpris/MediaPlayer2", root)
        bus.export("/org/mpris/MediaPlayer2", player)
        reply = await bus.request_name("org.mpris.MediaPlayer2.readaloud")
        if reply != RequestNameReply.PRIMARY_OWNER:   # otherwise another instance has the name
            self.error = "owned by another instance"
            log.warning("MPRIS: %s", self.error)
            bus.disconnect()
            return
        self.active = True
        log.info("MPRIS: org.mpris.MediaPlayer2.readaloud on the session bus")
        last = None
        try:
            while not self._halt:
                await asyncio.sleep(0.5)
                now = (playback_status(), status()["title"], status()["chapter"])
                if now != last:
                    last = now
                    try:
                        player.emit_properties_changed(
                            {"PlaybackStatus": now[0], "Metadata": metadata()})
                    except Exception as e:
                        log.debug("MPRIS emit failed: %s", e)
        finally:
            self.active = False
            bus.disconnect()


# ─── TUI ──────────────────────────────────────────────────────────────────────

RP_WIDTH = 28   # right panel width when visible (slightly wider for engine labels)

class TUI:
    def __init__(self, stdscr, chapters, filename, cfg, start_debug=False):
        self.scr          = stdscr
        self.chapters     = chapters
        self.filename     = Path(filename).name
        self.cfg          = cfg
        self.ch_idx       = 0
        self.ch_scroll    = 0
        self.view_scroll  = 0
        self.focus        = "chapters"
        self.nav_visible  = True
        self.rpanel       = None         # None | "voices" | "bookmarks"
        self.rp_sel       = 0
        self.rp_scroll    = 0
        # Voices panel has two sub-sections: engine row (0..3) and voice row
        self._rp_section  = "engine"     # "engine" | "voice"
        self._engine_sel  = ENGINE_ORDER.index(cfg.get("engine", "edge-tts"))
        self._voice_sel   = cfg.get("voice_index", 0)
        self.player       = Player()
        self.player.on_done = self._on_chapter_done
        self.running      = True
        self._lock        = threading.Lock()
        self._tlines      = []
        self._t_ch        = -1
        self._t_align     = None
        self._t_width     = -1
        self._autoscroll  = "page"   # "off" | "creep" | "page"
        self._highlight   = True
        self._debug       = start_debug
        self._last_key    = ""
        self._last_mouse  = ""
        self._bm_key      = self.filename
        self.cfg.setdefault("bookmarks", {}).setdefault(self._bm_key, [])
        self.cfg.setdefault("quotes",    {}).setdefault(self._bm_key, [])
        self.cfg.setdefault("engine", "edge-tts")
        self.cfg.setdefault("keybinds", {})
        self._search_query = ""
        # Progress bar geometry (set during draw; used by mouse handler)
        self._bar_y  = 0
        self._bar_x0 = 6
        self._bar_x1 = 34
        self._bar_bw = 28
        # Resolve keybindings: merge user overrides onto defaults
        _merged_kb = {**DEFAULT_KEYBINDS, **self.cfg.get("keybinds", {})}
        self._kb   = {action: _key_code(ks) for action, ks in _merged_kb.items()}
        self._mgr         = get_manager()
        self._preload     = PreloadCache()
        self._kb_strings = _merged_kb
        # Multi-page snake scroll: total line offset across all columns
        self._snake_scroll = 0
        # Sub-line highlight: per-line (src_start, lead, clen) from wrap_text_map
        self._tmeta: List[tuple] = []
        self._tl_starts: List[int] = []
        self._tl_lineidx: List[int] = []
        self._hl_spans: List[tuple] = []       # [(start, end, pair_name)] for this frame
        # Footer extras
        self._toast_msg   = ""
        self._toast_until = 0.0
        self._narrow_warned = False
        self._cbar_y, self._cbar_x0, self._cbar_bw = -1, 0, 1
        self._cum_chars   = list(accumulate(len(t) for _, t in chapters))
        # Overlays, timers, queues
        self._help        = False
        self._help_scroll = 0
        self._sleep       = None               # None | {"mode": "time", "until": ts} | {"mode": "chapter"}
        self._sleep_spec  = None
        self._skip_pending = 0
        self._skip_ts     = 0.0
        self._skip_first  = 0.0
        self._lower: Optional[List[str]] = None
        self._exporting   = False
        self._lexgen_running = False
        self._ctl_q: "queue.Queue[str]" = queue.Queue()
        self._ctl         = None
        self._ctl_err     = ""
        self._mpris       = None
        # Resume: where we stopped last time in this book
        self._resume_ch, self._resume_pos, self._resume_saved = -1, 0, time.time()
        try:
            _r = self.cfg.setdefault("resume", {}).get(self._bm_key)
            if isinstance(_r, dict) and 0 <= int(_r.get("chapter", -1)) < len(chapters):
                self.ch_idx = self._resume_ch = int(_r["chapter"])
                self._resume_pos = max(0, int(_r.get("pos", 0) or 0))
        except (TypeError, ValueError):
            pass
        self._setup_colors()
        log.info("TUI init: %s  %d chapters  engine=%s",
                 self.filename, len(chapters), cfg.get("engine"))

    # ── Colors ────────────────────────────────────────────────────────────────

    def _setup_colors(self):
        curses.start_color()
        curses.use_default_colors()
        tn    = self.cfg.get("theme", "terminal")
        theme = THEMES.get(tn, THEMES["terminal"])
        use256 = (curses.COLORS >= 256
                  and curses.can_change_color()
                  and "256" in theme)
        if use256:
            cd = theme["256"]
            defs = [(16,"fg"),(17,"bg"),(18,"accent"),(19,"yellow"),
                    (20,"green"),(21,"red"),(22,"dim"),
                    (23,"hdr_bg"),(24,"hl_bg"),(25,"rp_bg")]
            for idx, key in defs:
                if key in cd:
                    try: curses.init_color(idx, *cd[key])
                    except curses.error: pass
            pairs = theme["pairs"]
        else:
            pairs = THEMES["terminal"]["pairs"]
        for name, pidx in PAIR_IDX.items():
            fg, bg = pairs.get(name, (curses.COLOR_WHITE, -1))
            try: curses.init_pair(pidx, fg, bg)
            except curses.error: pass
        # Paint the ENTIRE window with the theme background so empty cells
        # (gaps, padding, footer, panel margins) match the text cells instead
        # of showing the terminal's own background.  The Terminal theme (and
        # any 8-colour fallback) keeps the default background so your
        # kitty colours / transparency / wallpaper still show through.
        try:
            if use256:
                self.scr.bkgd(" ", self._cp("normal"))
            else:
                self.scr.bkgd(" ", curses.color_pair(0))
        except curses.error:
            pass
        log.debug("colors set theme=%s use256=%s", tn, use256)

    def _cp(self, name, bold=False, dim=False):
        a = curses.color_pair(PAIR_IDX.get(name, 1))
        if bold: a |= curses.A_BOLD
        if dim:  a |= curses.A_DIM
        return a

    # ── Callbacks ─────────────────────────────────────────────────────────────

    def _on_chapter_done(self):
        # Must not call _play()/_stop() directly — this fires from inside
        # player._thread; calling stop() there causes a self-join deadlock.
        # Defer to a fresh daemon thread so we're safely outside _thread.
        def _deferred():
            with self._lock:
                if self._sleep and self._sleep.get("mode") == "chapter":
                    self._sleep = None
                    self._sleep_spec = None
                    self.player.state = "idle"
                    if self.ch_idx < len(self.chapters) - 1:
                        self.ch_idx += 1          # ready for Space, but don't play on
                        self._invalidate()
                    self._toast("Sleep timer: stopped at the end of the chapter", 8)
                elif self.ch_idx < len(self.chapters) - 1:
                    self.ch_idx += 1
                    self._invalidate()
                    self._play()
                else:
                    # Last chapter finished — settle to idle cleanly, forget the resume spot
                    self.player.state = "idle"
                    self.cfg.setdefault("resume", {}).pop(self._bm_key, None)
                    save_config(self.cfg)
        threading.Thread(target=_deferred, daemon=True).start()

    def _resolve_engine(self):
        """(engine, voice) actually used for synthesis right now.
        Normally the configured pair; while an online engine is paused after a hard
        failure (403 / network) this is the offline fallback, so cache keys,
        preloading and the header all agree with what is really playing."""
        engine = self.cfg.get("engine", "edge-tts")
        voice  = current_voice_id(self.cfg)
        if self._mgr.pause_remaining(engine) > 0:
            fb = self._mgr.fallback_for(engine)
            if fb:
                return fb
        return engine, voice

    def _play(self, start_char: int = 0):
        cfg_engine = self.cfg.get("engine", "edge-tts")
        engine, voice = self._resolve_engine()
        speed  = SPEEDS[self.cfg["speed_index"]]
        _, text = self.chapters[self.ch_idx]
        note = ""
        if engine != cfg_engine:
            note = (f"{ENGINE_META[cfg_engine]['label']} paused "
                    f"{self._mgr.pause_remaining(cfg_engine)}s after a failure — "
                    f"using {ENGINE_META[engine]['label']}")
        log.info("play ch=%d engine=%s voice=%s speed=%s from=%d",
                 self.ch_idx, engine, voice, speed, start_char)

        cached = self._preload.get_entry(self.ch_idx, engine, voice, speed)
        if cached:
            audio, meta = cached
            log.info("preload: cache HIT ch=%d (%.0fs)", self.ch_idx, meta.get("dur", 0))
            self.player.play_cached(audio, meta, text, speed, start_char)
        else:
            log.info("preload: cache MISS ch=%d — synthesizing live", self.ch_idx)
            self.player.play(text, voice, speed, engine, start_char)

        if note:
            self.player.notice = note

        # Prime the next PRELOAD_AHEAD chapters in background
        self._preload.prime(self.chapters, self.ch_idx, engine, voice, speed)

    # ── Actions (shared by keys, mouse, the control socket and MPRIS) ─────────

    def _toast(self, msg: str, secs: float = 4.0):
        home = str(Path.home())
        self._toast_msg   = msg.replace(home, "~")
        self._toast_until = time.time() + secs

    def _toggle_play(self):
        if self.player.state in ("playing", "paused"):
            self.player.toggle_pause()
            return
        if self.player.state in ("loading", "generating"):
            return                      # already starting: don't restart / lose the resume spot
        start = self._resume_pos if self._resume_ch == self.ch_idx else 0
        self._resume_pos, self._resume_ch = 0, -1
        self._play(start)

    def _change_chapter(self, delta: int):
        t = self.ch_idx + delta
        if 0 <= t < len(self.chapters):
            self.player.stop()
            self.ch_idx = t
            self._invalidate()
            self._play()

    def _set_speed_index(self, idx: int):
        idx = max(0, min(len(SPEEDS) - 1, idx))
        was = self.player.state in ("playing", "paused", "loading", "generating")
        self.cfg["speed_index"] = idx
        save_config(self.cfg)
        # Live retime: the audio is already synthesised, so mpv just changes
        # speed (ffplay respawns at the same spot) — no re-synthesis, no re-billing.
        # Only a chapter that is still loading is restarted.
        if not self.player.set_speed(SPEEDS[idx]):
            if was:
                self.player.stop(); self._play()

    def _skip(self, delta: int):
        """Queue a sentence skip.  Rapid presses are coalesced (see _tick) so
        holding the key doesn't spawn a seek per key-repeat."""
        if self.player.state not in ("playing", "paused"):
            return
        if not self._skip_pending:
            self._skip_first = time.time()
        self._skip_pending += delta
        self._skip_ts = time.time()

    def _apply_skip(self):
        d, self._skip_pending = self._skip_pending, 0
        if d:
            self.player.skip(d)

    SLEEP_STEPS = (None, 15, 30, 45, 60, "chapter")

    def _apply_sleep(self, spec):
        self._sleep_spec = spec
        if spec is None:
            self._sleep = None
            self._toast("Sleep timer off")
        elif spec == "chapter":
            self._sleep = {"mode": "chapter"}
            self._toast("Sleep timer: stop at the end of this chapter")
        else:
            self._sleep = {"mode": "time", "until": time.time() + spec * 60}
            self._toast(f"Sleep timer: {spec} min")

    def _cycle_sleep(self):
        steps = self.SLEEP_STEPS
        i = steps.index(self._sleep_spec) if self._sleep_spec in steps else 0
        self._apply_sleep(steps[(i + 1) % len(steps)])

    def _sleep_label(self) -> str:
        s = self._sleep
        if not s:
            return ""
        if s["mode"] == "chapter":
            return "☾ end of chapter"
        left = max(0, int(s["until"] - time.time()))
        return f"☾ {left // 60}:{left % 60:02d}"

    def _save_resume(self):
        p = self.player
        if p.state in ("playing", "paused") and p.hl_sentence:
            self.cfg.setdefault("resume", {})[self._bm_key] = {
                "chapter": self.ch_idx, "pos": int(p.hl_sentence[0])}
            save_config(self.cfg)
        self._resume_saved = time.time()

    @staticmethod
    def _fmt_clock(secs: float) -> str:
        s = max(0, int(secs + 0.5))
        return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"

    @staticmethod
    def _fmt_left(secs: float) -> str:
        m = max(0, int(secs / 60 + 0.5))
        if m == 0:
            return "<1m"
        return f"{m // 60}h {m % 60:02d}m" if m >= 60 else f"{m}m"

    def _book_eta(self) -> float:
        """Estimated wall-clock seconds left in the whole book at the current
        speed, from this chapter's measured chars-per-second (0 = unknown)."""
        p = self.player
        if p.state not in ("playing", "paused") or p.duration <= 0 or p.chapter_len <= 0:
            return 0.0
        cps  = p.chapter_len / p.duration
        done = (self._cum_chars[self.ch_idx - 1] if self.ch_idx > 0 else 0) + int(p.est_char_pos)
        return max(0.0, (self._cum_chars[-1] - done) / cps / max(0.01, p.speed))

    def _kb_label(self, action: str) -> str:
        return _key_label(self._kb_strings.get(action, ""))

    # ── Remote control ───────────────────────────────────────────────────────

    def ctl_status(self) -> dict:
        p = self.player
        spd = max(0.01, p.speed)
        title = self.chapters[self.ch_idx][0] if 0 <= self.ch_idx < len(self.chapters) else ""
        return {"state": p.state, "chapter": self.ch_idx + 1, "chapters": len(self.chapters),
                "title": title, "file": self.filename,
                "position": round(p.raw_pos / spd, 1), "duration": round(p.duration / spd, 1),
                "speed": SPEEDS[self.cfg["speed_index"]], "engine": self.cfg.get("engine"),
                "player": p.backend_name, "sleep": self._sleep_label()}

    def _exec_ctl(self, cmd: str):
        parts = cmd.strip().split()
        if not parts:
            return
        name, arg = parts[0].lower(), (parts[1].lower() if len(parts) > 1 else "")
        p = self.player
        log.info("ctl: %s", cmd)
        if name == "toggle":
            self._toggle_play()
        elif name == "play":
            if p.state == "paused":
                p.toggle_pause()
            elif p.state != "playing":
                self._toggle_play()
        elif name == "pause":
            if p.state == "playing":
                p.toggle_pause()
        elif name == "stop":
            p.stop()
        elif name == "next":
            self._change_chapter(+1)
        elif name == "prev":
            self._change_chapter(-1)
        elif name == "skip-fwd":
            self._skip(+1)
        elif name == "skip-back":
            self._skip(-1)
        elif name == "speed-up":
            self._set_speed_index(self.cfg["speed_index"] + 1)
        elif name == "speed-down":
            self._set_speed_index(self.cfg["speed_index"] - 1)
        elif name == "sleep":
            if arg in ("", "off"):
                self._apply_sleep(None)
            elif arg == "chapter":
                self._apply_sleep("chapter")
            elif arg.isdigit() and int(arg) > 0:
                self._apply_sleep(int(arg))
        elif name == "export":
            self._export_chapter()

    def _start_services(self):
        try:
            c = ControlServer(self)
            if c.start_server():
                self._ctl = c
            else:
                self._ctl_err = c.error
        except Exception:
            log.exception("control socket failed")
        try:
            m = MprisService(self)
            m.start()
            self._mpris = m
        except Exception:
            log.exception("MPRIS failed")

    def _stop_services(self):
        try:
            if self._ctl:
                self._ctl.close()
            if self._mpris:
                self._mpris.stop()
        except Exception:
            log.exception("service shutdown")

    def _tick(self):
        """Per-iteration housekeeping: coalesced skips, remote commands,
        sleep timer, resume position, toast expiry."""
        now = time.time()
        if self._skip_pending and (now - self._skip_ts > 0.15 or now - self._skip_first > 0.4):
            self._apply_skip()
        while True:
            try:
                cmd = self._ctl_q.get_nowait()
            except queue.Empty:
                break
            self._exec_ctl(cmd)
        if self._sleep and self._sleep["mode"] == "time" and now >= self._sleep["until"]:
            st = self.player.state
            if st in ("loading", "generating"):
                pass                    # next chapter still synthesising: pause once it starts
            else:
                self._sleep = None
                self._sleep_spec = None
                if st == "playing":
                    self.player.toggle_pause()
                self._toast("Sleep timer: paused" if st == "playing" else "Sleep timer ended", 10)
        if self.player.state in ("playing", "paused") and now - self._resume_saved > 15:
            self._save_resume()
        if self._toast_msg and now > self._toast_until:
            self._toast_msg = ""

    # ── Export ───────────────────────────────────────────────────────────────

    def _export_dir(self) -> Path:
        d = self.cfg.get("export_dir") or str(Path.home() / "Music" / "readaloud")
        return Path(os.path.expanduser(d))

    @staticmethod
    def _safe_name(s: str) -> str:
        return re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", s).strip() or "untitled"

    def _export_chapter(self):
        """Save the current chapter as an mp3 (uses the cached synthesis when warm)."""
        if self._exporting:
            self._toast("An export is already running…"); return
        ch = self.ch_idx
        title, text = self.chapters[ch]
        engine, voice = self._resolve_engine()
        stem = Path(self.filename).stem
        self._exporting = True
        self._toast(f"Exporting chapter {ch + 1}…", 600)

        def work():
            tmp = None
            try:
                got = self._preload.get_entry(ch, engine, voice, 1.0)
                if got:
                    srcf = got[0]
                else:
                    tmp = tempfile.mkdtemp(prefix="readaloud_export_")
                    res = synthesize_chapter(text, engine, voice, tmp, threading.Event())
                    srcf = res[0]
                d = self._export_dir() / self._safe_name(stem)
                d.mkdir(parents=True, exist_ok=True)
                dest = d / f"{ch + 1:04d} - {self._safe_name(title)[:80]}.mp3"
                meta = ["-metadata", f"title={title}", "-metadata", f"album={stem}",
                        "-metadata", f"track={ch + 1}"]
                codec = ["-c", "copy"] if srcf.endswith(".mp3") else ["-c:a", "libmp3lame", "-q:a", "4"]
                r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", srcf] + codec + meta + [str(dest)],
                                   capture_output=True, timeout=600)
                if r.returncode != 0:                       # no mp3 encoder: keep the wav
                    dest = dest.with_suffix(Path(srcf).suffix)
                    shutil.copy(srcf, dest)
                self._toast(f"Exported → {dest}", 10)
            except Exception as e:
                log.exception("export failed")
                self._toast(f"Export failed: {e}", 10)
            finally:
                self._exporting = False
                if tmp:
                    shutil.rmtree(tmp, ignore_errors=True)

        threading.Thread(target=work, daemon=True).start()

    def _export_lexicon(self):
        """Scan the whole open book for names and merge pronunciation entries
        into lexicon.json (existing entries are never changed)."""
        if self._lexgen_running:
            self._toast("Lexicon scan already running…"); return
        self._lexgen_running = True
        chapters = list(self.chapters)
        stem = Path(self.filename).stem
        self._toast("Scanning book for names…", 600)

        def work():
            try:
                def prog(i, n):
                    self._toast(f"Scanning for names… {i}/{n}", 600)
                entries, review, stats = generate_lexicon(chapters, _lexicon()[1], prog)
                added = merge_lexicon_file(entries, stem)
                rp = write_lexicon_review(review, stem)
                if added and self.player.state in ("idle", "done", "error"):
                    self._preload.invalidate()      # warm chapters were spoken with the old lexicon
                msg = f"Lexicon: +{added} entries → {LEXICON_PATH}"
                if rp:
                    msg += f"   {stats['review']} names to review → {rp}"
                self._toast(msg, 20)
            except Exception as e:
                log.exception("lexicon generation failed")
                self._toast(f"Lexicon failed: {e}", 10)
            finally:
                self._lexgen_running = False

        threading.Thread(target=work, daemon=True).start()

    def _export_quotes(self):
        quotes = self.cfg.get("quotes", {}).get(self._bm_key, [])
        if not quotes:
            self._toast("No quotes to export"); return
        stem = Path(self.filename).stem
        try:
            d = self._export_dir()
            d.mkdir(parents=True, exist_ok=True)
            path = d / f"{self._safe_name(stem)} - quotes.md"
            lines = [f"# Quotes — {stem}", ""]
            for q in quotes:
                lines += [f"> {q['text']}", f"> — *{q.get('title', '')}*", ""]
            path.write_text("\n".join(lines), encoding="utf-8")
            self._toast(f"Quotes exported → {path}", 10)
        except OSError as e:
            self._toast(f"Export failed: {e}", 10)

    # ── Text helpers ──────────────────────────────────────────────────────────

    def _invalidate(self):
        self._t_ch = -1
        self._snake_scroll = 0

    def _get_lines(self, width):
        align = self.cfg.get("align", "left")
        if (self._t_ch != self.ch_idx
                or self._t_align != align
                or self._t_width != width):
            _, text = self.chapters[self.ch_idx]
            self._tlines, self._tmeta = wrap_text_map(text, max(4, width - 2), align)
            starts, idxs = [], []
            for i, (s, _lead, _clen) in enumerate(self._tmeta):
                if s >= 0:
                    starts.append(s); idxs.append(i)
            self._tl_starts, self._tl_lineidx = starts, idxs
            self._t_ch    = self.ch_idx
            self._t_align = align
            self._t_width = width
            self.view_scroll = 0
            self._snake_scroll = 0
        return self._tlines

    def _pos_to_line(self, pos: int) -> int:
        """Index of the wrapped line that contains source offset `pos`."""
        if not self._tl_starts:
            return 0
        k = max(0, bisect.bisect_right(self._tl_starts, pos) - 1)
        return self._tl_lineidx[k]

    def _compute_hl(self) -> int:
        """Fill self._hl_spans for this frame and return the line to keep in
        view (-1 when nothing is highlighted).  Edge TTS has real word events:
        the sentence is tinted and the spoken WORD gets the solid highlight.
        Other engines highlight the sentence itself."""
        self._hl_spans = []
        p = self.player
        if not (self._highlight and p.state in ("playing", "paused") and self._tlines):
            return -1
        sent, word = p.hl_sentence, p.hl_word
        if not sent:
            return -1
        if word:
            self._hl_spans = [(sent[0], sent[1], "sent"), (word[0], word[1], "hl")]
            return self._pos_to_line(word[0])
        self._hl_spans = [(sent[0], sent[1], "hl")]
        return self._pos_to_line(sent[0])

    def _paint_line(self, y: int, x: int, w: int, lidx: int):
        """Draw wrapped line `lidx`, then overlay the highlight on exactly the
        part of it that is being spoken."""
        line = self._tlines[lidx]
        if not line:
            return
        lines   = self._tlines
        is_head = (lidx == 0 or not lines[lidx - 1].strip())
        self._sa(y, x, line[:w],
                 self._cp("accent", bold=True) if is_head else self._cp("normal"))
        if not self._hl_spans:
            return
        src, lead, clen = self._tmeta[lidx]
        if src < 0:
            return
        lend = src + clen
        for (s, e, name) in self._hl_spans:
            a, b = max(s, src), min(e, lend)
            if b > a:
                seg = line[lead + (a - src): lead + (b - src)]
                self._sa(y, x + lead + (a - src), seg, self._cp(name, bold=True))

    # ── Reading scenario detection ────────────────────────────────────────────

    def _reading_scenario(self) -> int:
        """
        1 → both panels visible    (1 bordered column — tight space between panels)
        2 → exactly one panel      (2 snake columns)
        3 → neither panel visible  (3 snake columns — maximum space)
        """
        panels = (1 if self.nav_visible else 0) + (1 if self.rpanel else 0)
        if panels == 2:
            return 1
        elif panels == 1:
            return 2
        else:
            return 3

    # ── Layout geometry ───────────────────────────────────────────────────────

    def _layout(self, H, W):
        header_h  = 3
        footer_h  = 6
        content_h = H - header_h - footer_h
        nav_w     = max(20, W // 4) if self.nav_visible else 0
        rp_w      = RP_WIDTH if self.rpanel else 0
        div_l     = 1 if self.nav_visible else 0
        div_r     = 1 if self.rpanel else 0
        text_left = nav_w + div_l
        text_w    = W - text_left - rp_w - div_r
        rp_left   = W - rp_w
        return nav_w, text_left, text_w, rp_left, rp_w, header_h, footer_h, content_h

    # ── Main loop ─────────────────────────────────────────────────────────────

    def run(self):
        curses.curs_set(0)
        self.scr.timeout(120)
        curses.mousemask(curses.ALL_MOUSE_EVENTS | curses.REPORT_MOUSE_POSITION)
        self._start_services()
        if self._resume_pos > 0:
            self._toast(f"Resume: chapter {self.ch_idx + 1} — {self._kb_label('play_pause')} "
                        f"continues, {self._kb_label('play_chapter')} restarts it", 12)
        try:
            while self.running:
                try:
                    self._draw()
                except Exception:
                    log.exception("draw error")
                self.scr.timeout(50 if self._skip_pending else 120)
                key = self.scr.getch()
                try:
                    if key == curses.KEY_MOUSE:
                        self._handle_mouse()
                    else:
                        self._handle_key(key)
                except Exception:
                    log.exception("key error key=%d", key)
                try:
                    self._tick()
                except Exception:
                    log.exception("tick error")
        finally:
            self._stop_services()
            try:
                self.player.stop()
            except Exception:
                pass

    # ── Draw dispatcher ───────────────────────────────────────────────────────

    def _draw(self):
        self.scr.erase()
        H, W = self.scr.getmaxyx()
        if H < 14 or W < 50:
            self._sa(0, 0, "Terminal too small (need 50×14)", self._cp("err", bold=True))
            self.scr.refresh(); return

        nav_w, tl, tw, rpl, rpw, hh, fh, ch = self._layout(H, W)
        scenario = self._reading_scenario()

        self._draw_header(W)

        if self.nav_visible:
            self._draw_nav(nav_w, hh, ch)
            for r in range(ch):
                self._sa(hh+r, nav_w, BOX["v"], self._cp("accent"))

        # Route to correct reading scenario renderer
        if scenario == 1:
            self._draw_text_scenario1(tl, tw, hh, ch)
        elif scenario == 2:
            self._draw_text_scenario2(tl, tw, hh, ch, W)
        else:
            self._draw_text_scenario3(tl, tw, hh, ch, W)

        if self.rpanel:
            for r in range(ch):
                self._sa(hh+r, rpl-1, BOX["v"], self._cp("accent"))
            if self.rpanel == "voices":
                self._draw_rp_voices(rpl, rpw, hh, ch)
            elif self.rpanel == "bookmarks":
                self._draw_rp_bookmarks(rpl, rpw, hh, ch)
            elif self.rpanel == "quotes":
                self._draw_rp_quotes(rpl, rpw, hh, ch)

        self._draw_footer(W, H, fh)
        if self._help:
            self._draw_help(H, W)
        if self._debug:
            self._draw_debug(H, W)
        self.scr.refresh()

    def _sa(self, y, x, text, attr=0):
        H, W = self.scr.getmaxyx()
        if y < 0 or y >= H or x < 0 or x >= W: return
        ml = W - x - 1
        if ml <= 0: return
        try:
            self.scr.addstr(y, x, text[:ml], attr)
        except curses.error:
            pass

    # ── Header ────────────────────────────────────────────────────────────────

    def _draw_header(self, W):
        bar = " " * (W-1)
        try: self.scr.addstr(0, 0, bar, self._cp("hdr", bold=True))
        except curses.error: pass

        tn      = THEMES.get(self.cfg.get("theme","terminal"),{}).get("name","")
        engine, _eff_voice = self._resolve_engine()
        elabel  = ENGINE_META.get(engine,{}).get("label", engine)
        if engine != self.cfg.get("engine","edge-tts"):
            elabel += "*"     # fallback engine active
        title = f"  📜 readaloud  ─  {self.filename}"
        nav_ind = "◀▶" if self.nav_visible else "▶▶"
        rp_ind  = ("V" if self.rpanel=="voices" else
                   "B" if self.rpanel=="bookmarks" else
                   "Q" if self.rpanel=="quotes" else "·")
        right   = f"[{rp_ind}] {nav_ind}  {tn}  {self.ch_idx+1}/{len(self.chapters)}  "
        self._sa(0, 0,                              title, self._cp("hdr", bold=True))
        self._sa(0, max(len(title)+2, W-len(right)-1), right, self._cp("hdr", bold=True))
        # ── Rows 1-2: centred status tab ─────────────────────────────────────
        #   row 1 :        ╭──────────────────────────────╮
        #   row 2 : ───────╯  ▶ PLAYING │ [Edge TTS] voice │ Speed │ Align │ Z · PAGE · HL · S1  ╰───────
        # The tab sits in the middle of the window whatever the panels / scenario,
        # and row 2 doubles as the rule that separates the header from the
        # chapter list, the reading window and the right panel.
        ac, dim, nrm = self._cp("accent"), self._cp("dim"), self._cp("normal")
        state = self.player.state
        if state == "generating":
            self.player._tick_anim()
            glyph = self.player.anim_frame.split()[0]
        else:
            glyph = STATE_ICONS.get(state, "○")
        pill = (f" {glyph} {state.upper()} ",
                {"playing":    self._cp("sel", bold=True),
                 "paused":     self._cp("hl",  bold=True),
                 "loading":    self._cp("dim", bold=True),
                 "generating": self._cp("dim", bold=True),
                 "error":      self._cp("err", bold=True) | curses.A_REVERSE,
                 "done":       self._cp("ok",  bold=True)}.get(state, dim))

        zi = self.cfg.get("zoom", ZOOM_DEFAULT)
        auto_lbl, auto_attr = {"off":   ("AUTO off", dim),
                               "creep": ("CREEP↓", self._cp("accent", bold=True)),
                               "page":  ("PAGE↓",  self._cp("accent", bold=True))}.get(
                                   self._autoscroll, ("AUTO off", dim))
        disp = [(f"Z{zi+1}/{len(ZOOM_LEVELS)}", nrm), (" · ", dim), (auto_lbl, auto_attr),
                (" · ", dim),
                ("HL" if self._highlight else "hl",
                 self._cp("ok", bold=True) if self._highlight else dim),
                (" · ", dim), (f"S{self._reading_scenario()}", dim)]
        if self._debug:
            disp += [(" · ", dim), ("DBG", self._cp("playing", bold=True))]

        vname = _eff_voice or "—"
        speed = SPEEDS[self.cfg["speed_index"]]
        albl  = self.cfg.get("align", "left").capitalize()
        eng_attr = self._cp("online" if ENGINE_META.get(engine, {}).get("type") == "online"
                            else "offline", bold=True)
        g_pill  = [pill]
        g_eng   = [(f"[{elabel}]", eng_attr)]
        g_engv  = g_eng + [(" ", nrm), (vname, nrm)]
        g_speed = [("Speed ", dim), (f"{speed:.2f}×", self._cp("playing", bold=True))]
        g_align = [("Align ", dim), (albl, nrm)]
        sep = (" │ ", dim)

        def gw(g):
            return sum(len(t) for t, _ in g)

        def tw(gs):
            return sum(gw(g) for g in gs) + len(sep[0]) * (len(gs) - 1)

        # richest set that fits; narrow terminals drop the display toggles first,
        # then alignment, speed, the voice name, the engine
        cands = [[g_pill, g_engv, g_speed, g_align, disp],
                 [g_pill, g_engv, g_speed, g_align],
                 [g_pill, g_engv, g_speed],
                 [g_pill, g_eng, g_speed],
                 [g_pill, g_eng],
                 [g_pill]]
        groups = cands[-1]
        for c in cands:
            if tw(c) + 4 <= W - 3:
                groups = c
                break
        inner = min(tw(groups), max(4, W - 7))
        total = inner + 4
        x0    = max(0, (W - 1 - total) // 2)
        self._sa(1, x0, BOX["tl"] + BOX["h"] * (total - 2) + BOX["tr"], ac)
        self._sa(2, 0, BOX["h"] * (W - 1), ac)
        self._sa(2, x0, "╯" + " " * (total - 2) + "╰", ac)
        x = x0 + 2
        room = x0 + total - 2
        for gi, g in enumerate(groups):
            if gi:
                self._sa(2, x, sep[0], sep[1]); x += len(sep[0])
            for t, a_ in g:
                t = t[:max(0, room - x)]
                if t:
                    self._sa(2, x, t, a_)
                x += len(t)

    # ── Left nav (chapters) ───────────────────────────────────────────────────

    def _draw_nav(self, width, top, height):
        focused = self.focus == "chapters"
        lattr   = self._cp("accent", bold=True) if focused else self._cp("dim")
        bms     = self.cfg["bookmarks"].get(self._bm_key, [])
        bm_ch   = {bm["chapter"] for bm in bms}
        hdr = " CHAPTERS"
        if bms:
            hdr += f"   ♥ {len(bms)}"
        self._sa(top, 0, hdr, lattr)
        visible = height - 1
        if self.ch_idx < self.ch_scroll:
            self.ch_scroll = self.ch_idx
        elif self.ch_idx >= self.ch_scroll + visible:
            self.ch_scroll = self.ch_idx - visible + 1
        for row in range(visible):
            idx = self.ch_scroll + row
            y   = top + 1 + row
            if idx >= len(self.chapters): break
            title, _ = self.chapters[idx]
            is_bm    = idx in bm_ch
            engine, voice = self._resolve_engine()
            speed  = SPEEDS[self.cfg["speed_index"]]
            is_warm = (idx != self.ch_idx
                       and self._preload.warm(idx, engine, voice, speed))
            suffix  = " ♥" if is_bm else ""
            # inner_w is the space available for the body text
            inner_w = width - 1 - len(suffix)
            if idx == self.ch_idx and self.player.state in ("playing","loading","paused","generating"):
                icon = STATE_ICONS.get(self.player.state, "▶")
                if self.player.state == "generating":
                    icon = "◐"
                disp = title[:max(1, inner_w - 3)]
                body = f"{icon} {disp}"
                attr = self._cp("playing", bold=True)
            elif idx == self.ch_idx and focused:
                disp = title[:max(1, inner_w - 2)]
                body = f"› {disp}"
                attr = self._cp("sel", bold=True)
            elif idx == self.ch_idx:
                disp = title[:max(1, inner_w - 2)]
                body = f"› {disp}"
                attr = self._cp("accent", bold=True)
            elif is_warm:
                disp = title[:max(1, inner_w - 3)]
                body = f"⚡ {disp}"
                attr = self._cp("ok")
            else:
                prefix = f"{idx+1:>3}. "
                disp   = title[:max(1, inner_w - len(prefix))]
                body   = f"{prefix}{disp}"
                attr   = self._cp("bm") if is_bm else self._cp("normal")
            # Pad body to inner_w so the selection highlight floods the full
            # row width; suffix is drawn separately so it never clips the body.
            padded_body = body[:inner_w].ljust(inner_w)
            self._sa(y, 0, padded_body, attr)
            if suffix:
                self._sa(y, inner_w, suffix, self._cp("dim"))

    # ── Auto-scroll (shared by all three scenarios) ───────────────────────────

    def _autoscroll_to(self, hl: int, scroll: int, vis: int, maxs: int) -> int:
        """New scroll offset keeping line `hl` comfortably in view."""
        if hl < 0 or self._autoscroll == "off":
            return scroll
        mg = 3
        if self._autoscroll == "creep":
            if hl < scroll + mg:
                return max(0, hl - mg)
            if hl >= scroll + vis - mg:
                return min(maxs, scroll + 1)
        elif self._autoscroll == "page":
            if hl < scroll + mg:
                return max(0, hl - mg)
            if hl >= scroll + vis - mg:
                return min(maxs, hl - mg)
        return scroll

    # ── SCENARIO 1: Single bordered reading column ────────────────────────────
    # Triggered when BOTH panels are visible (tight space sandwiched between them).
    # Draws a rounded box around the text area with symmetric padding.

    def _draw_text_scenario1(self, left: int, width: int, top: int, height: int):
        """1-page: bordered reading box, symmetric padding, full content area."""
        if width < 12:
            if not self._narrow_warned:
                self._narrow_warned = True
                self._toast(f"No room for text — hide the chapter list ({self._kb_label('toggle_nav')}) "
                            f"or close the panel ({self._kb_label('close_panel')})", 10)
            return
        self._narrow_warned = False

        zm     = ZOOM_LEVELS[self.cfg.get("zoom", ZOOM_DEFAULT)]
        pad_x  = zm + 2
        pad_y  = 1
        box_x  = left + zm
        box_w  = max(8, width - zm * 2)
        box_h  = height

        ac = self._cp("accent", bold=True)
        ch_title, _ = self.chapters[self.ch_idx]
        title_str = f" {ch_title} "
        border_top = BOX["tl"] + BOX["h"] * (box_w - 2) + BOX["tr"]
        if len(title_str) < box_w - 4:
            mid = (box_w - len(title_str)) // 2
            border_top = (BOX["tl"] + BOX["h"] * (mid - 1) +
                          title_str +
                          BOX["h"] * (box_w - 2 - mid - len(title_str) + 1) +
                          BOX["tr"])
        self._sa(top,          box_x, border_top[:box_w],  ac)
        self._sa(top + box_h - 1, box_x,
                 BOX["bl"] + BOX["h"] * (box_w - 2) + BOX["br"], ac)
        for r in range(1, box_h - 1):
            self._sa(top + r, box_x,           BOX["v"], ac)
            self._sa(top + r, box_x + box_w - 1, BOX["v"], ac)

        inner_x = box_x + pad_x
        inner_w = max(4, box_w - pad_x * 2)
        inner_h = box_h - 2
        inner_top = top + pad_y + 1

        lines = self._get_lines(inner_w)
        vis   = inner_h - pad_y
        maxs  = max(0, len(lines) - vis)
        self.view_scroll = min(self.view_scroll, maxs)

        hl = self._compute_hl()
        self.view_scroll = self._autoscroll_to(hl, self.view_scroll, vis, maxs)

        for row in range(vis):
            lidx = self.view_scroll + row
            y    = inner_top + row
            if y >= top + box_h - 1: break
            if lidx >= len(lines): break
            self._paint_line(y, inner_x, inner_w, lidx)

        if len(lines) > vis:
            pct = int(self.view_scroll / max(1, maxs) * 100)
            self._sa(top + box_h - 1, box_x + box_w - 6,
                     f"{pct:3d}%", self._cp("dim"))

    # ── SCENARIO 2: Two snake-flow columns ────────────────────────────────────
    # Triggered when exactly ONE panel is visible.

    def _draw_text_scenario2(self, left: int, width: int, top: int, height: int, W: int):
        """2-page snake layout: text flows left col → right col."""
        if width < 16: return

        zm     = ZOOM_LEVELS[self.cfg.get("zoom", ZOOM_DEFAULT)]
        col_w  = (width - 1) // 2
        col_pad = max(0, zm)
        inner_w = max(4, col_w - col_pad * 2 - 1)

        col1_x = left + col_pad
        col2_x = left + col_w + 1 + col_pad
        div_x  = left + col_w

        lines = self._get_lines(inner_w)
        vis_rows = height - 1

        ch_title, _ = self.chapters[self.ch_idx]
        self._sa(top, left, f" ── {ch_title} "[:width-1], self._cp("accent", bold=True))
        for r in range(vis_rows):
            self._sa(top + 1 + r, div_x, BOX["v"], self._cp("accent"))

        self._sa(top, col1_x, "① ", self._cp("dim"))
        self._sa(top, col2_x, "② ", self._cp("dim"))

        total_vis  = vis_rows * 2
        maxs       = max(0, len(lines) - total_vis)
        self._snake_scroll = min(self._snake_scroll, maxs)

        hl = self._compute_hl()
        self._snake_scroll = self._autoscroll_to(hl, self._snake_scroll, total_vis, maxs)

        self._render_snake_columns(
            top + 1, vis_rows,
            [(col1_x, inner_w), (col2_x, inner_w)],
            self._snake_scroll)

        if len(lines) > total_vis:
            pct = int(self._snake_scroll / max(1, maxs) * 100)
            self._sa(top, left + width - 6, f"{pct:3d}%", self._cp("dim"))

    # ── SCENARIO 3: Three snake-flow columns ──────────────────────────────────
    # Triggered when NEITHER panel is visible (maximum available width).

    def _draw_text_scenario3(self, left: int, width: int, top: int, height: int, W: int):
        """3-page snake layout: text flows across 3 equal columns."""
        if width < 24: return

        zm     = ZOOM_LEVELS[self.cfg.get("zoom", ZOOM_DEFAULT)]
        col_w   = (width - 2) // 3
        col_pad = max(0, zm // 2)
        inner_w = max(4, col_w - col_pad * 2 - 1)

        col1_x  = left + col_pad
        div1_x  = left + col_w
        col2_x  = div1_x + 1 + col_pad
        div2_x  = left + col_w * 2 + 1
        col3_x  = div2_x + 1 + col_pad

        lines = self._get_lines(inner_w)
        vis_rows = height - 1

        ch_title, _ = self.chapters[self.ch_idx]
        self._sa(top, left, f" ── {ch_title} "[:width-1], self._cp("accent", bold=True))

        for r in range(vis_rows):
            self._sa(top + 1 + r, div1_x, BOX["v"], self._cp("accent"))
            self._sa(top + 1 + r, div2_x, BOX["v"], self._cp("accent"))

        self._sa(top, col1_x, "① ", self._cp("dim"))
        self._sa(top, col2_x, "② ", self._cp("dim"))
        self._sa(top, col3_x, "③ ", self._cp("dim"))

        total_vis  = vis_rows * 3
        maxs       = max(0, len(lines) - total_vis)
        self._snake_scroll = min(self._snake_scroll, maxs)

        hl = self._compute_hl()
        self._snake_scroll = self._autoscroll_to(hl, self._snake_scroll, total_vis, maxs)

        self._render_snake_columns(
            top + 1, vis_rows,
            [(col1_x, inner_w), (col2_x, inner_w), (col3_x, inner_w)],
            self._snake_scroll)

        if len(lines) > total_vis:
            pct = int(self._snake_scroll / max(1, maxs) * 100)
            self._sa(top, left + width - 6, f"{pct:3d}%", self._cp("dim"))

    # ── Snake column renderer (shared by S2 and S3) ───────────────────────────

    def _render_snake_columns(self, top: int, vis_rows: int, columns: list, scroll: int):
        """Render lines into N columns sequentially (snake-flow).
        columns: list of (x_pos, inner_width) tuples; scroll: first line index."""
        n = len(self._tlines)
        for col_idx, (cx, cw) in enumerate(columns):
            for row in range(vis_rows):
                lidx = scroll + col_idx * vis_rows + row
                if lidx >= n:
                    break
                self._paint_line(top + row, cx, cw, lidx)

    # ── Right panel: voices (engine + voice sub-sections) ────────────────────

    def _draw_rp_voices(self, left, width, top, height):
        focused = self.focus == "rpanel"

        # ── Header ───────────────────────────────────────────────────────────
        label = " ENGINES & VOICES" + (" ←" if focused else "")
        self._sa(top,   left, label[:width],     self._cp("rpanel", bold=True))
        self._sa(top+1, left, BOX["h"]*width,    self._cp("accent"))

        row = 2
        # ── Engine section ────────────────────────────────────────────────────
        self._sa(top+row, left, " ENGINE", self._cp("accent", bold=True))
        row += 1
        active_engine = self.cfg.get("engine", "edge-tts")

        for ei, eng_id in enumerate(ENGINE_ORDER):
            if top+row >= top+height-2: break
            meta    = ENGINE_META[eng_id]
            avail   = self._mgr.is_available(eng_id)
            is_sel  = (eng_id == active_engine)
            is_cur  = (ei == self._engine_sel)
            tick    = "✓" if is_sel else " "
            badge   = "○" if meta["type"] == "online" else "◉"
            label   = meta["label"]
            line    = f" {tick}{badge} {label:<12}"

            if not avail:
                attr = self._cp("dim")
                line = f"  {badge} {label:<12} ✗"
            elif is_cur and focused and self._rp_section == "engine":
                attr = self._cp("sel", bold=True)
            elif is_sel:
                attr = self._cp("ok", bold=True)
            elif meta["type"] == "online":
                attr = self._cp("online")
            else:
                attr = self._cp("offline")

            self._sa(top+row, left, line[:width], attr)
            row += 1

        # divider between engine and voice sections
        if top+row < top+height-2:
            self._sa(top+row, left, BOX["h"]*width, self._cp("dim"))
            row += 1

        # ── Voice section ─────────────────────────────────────────────────────
        if top+row < top+height-2:
            eng_for_voices = ENGINE_ORDER[self._engine_sel] if self._engine_sel < len(ENGINE_ORDER) else active_engine
            voices = get_voices_for_engine(eng_for_voices)

            self._sa(top+row, left,
                     f" VOICES ({eng_for_voices})"[:width],
                     self._cp("accent", bold=True))
            row += 1

            visible_voices = height - row - 2
            cur_vidx       = self.cfg.get("voice_index", 0)

            # Scroll rp_scroll in voice sub-section
            if self._rp_section == "voice":
                if self._voice_sel < self.rp_scroll:
                    self.rp_scroll = self._voice_sel
                elif self._voice_sel >= self.rp_scroll + visible_voices:
                    self.rp_scroll = self._voice_sel - visible_voices + 1
            else:
                self.rp_scroll = 0

            for vr in range(visible_voices):
                vidx = self.rp_scroll + vr
                y    = top + row + vr
                if y >= top+height-1 or vidx >= len(voices): break
                vname, vcountry, vgender, _ = voices[vidx]
                sym  = "♀" if vgender == "F" else "♂" if vgender == "M" else " "
                tick = "✓" if (vidx == cur_vidx and eng_for_voices == active_engine) else " "
                line = f" {tick}{sym} {vname:<14} {vcountry}"

                if vidx == self._voice_sel and focused and self._rp_section == "voice":
                    self._sa(y, left, line.ljust(width)[:width], self._cp("sel", bold=True))
                elif vidx == cur_vidx and eng_for_voices == active_engine:
                    self._sa(y, left, line[:width], self._cp("ok", bold=True))
                else:
                    self._sa(y, left, line[:width], self._cp("normal"))

        # Hint line
        hint = " ↑↓:nav  Tab:section  Enter:pick"
        self._sa(top+height-1, left, hint[:width], self._cp("dim"))

    # ── Right panel: bookmarks ────────────────────────────────────────────────

    def _draw_rp_bookmarks(self, left, width, top, height):
        focused = self.focus == "rpanel"
        hattr   = self._cp("accent", bold=True)
        bms     = self.cfg["bookmarks"].get(self._bm_key, [])
        label = f" BOOKMARKS ({len(bms)})"
        if focused:
            label += " ←"
        self._sa(top,   left, label[:width],  hattr)
        self._sa(top+1, left, BOX["h"]*width, self._cp("accent"))

        if not bms:
            self._sa(top+2, left+1, "No bookmarks yet.", self._cp("dim"))
            self._sa(top+3, left+1, "Press b to add.",   self._cp("dim"))
        else:
            visible = height - 4
            if self.rp_sel < self.rp_scroll:
                self.rp_scroll = self.rp_sel
            elif self.rp_sel >= self.rp_scroll + visible:
                self.rp_scroll = self.rp_sel - visible + 1

            for row in range(visible):
                idx = self.rp_scroll + row
                y   = top + 2 + row
                if idx >= len(bms): break
                bm     = bms[idx]
                chi    = bm["chapter"]
                ctitle = self.chapters[chi][0] if chi < len(self.chapters) else "?"
                disp   = ctitle[:max(1, width-2)]
                line   = f" {disp}"
                if idx == self.rp_sel and focused:
                    self._sa(y, left, line.ljust(width)[:width], self._cp("sel", bold=True))
                else:
                    self._sa(y, left, line[:width], self._cp("bm"))

        hint = " Enter=go  d=del  b=add"
        self._sa(top+height-1, left, hint[:width], self._cp("dim"))

    # ── Footer ────────────────────────────────────────────────────────────────

    def _key_hints(self) -> list:
        """The keys worth a permanent slot, most important first, laid out in
        columns of three (column-major); the full reference is one keypress
        away (help overlay)."""
        lab = self._kb_label
        return [(lab("play_pause"),   "play / pause"),
                (lab("help"),         "all keys"),
                (f"{lab('next_chapter')}/{lab('prev_chapter')}", "next / prev chapter"),
                (f"{lab('skip_back')} / {lab('skip_fwd')}",      "skip sentence"),
                (lab("goto_chapter"), "goto chapter"),
                (lab("search"),       "find chapter"),
                (lab("cycle_speed"),  "cycle speed"),
                (lab("panel_voices"), "voices"),
                (lab("play_chapter"), "play chapter"),
                (lab("text_search"),  "search text"),
                (lab("sleep_timer"),  "sleep timer"),
                (lab("export"),       "export mp3")]

    @staticmethod
    def _wrap_w(msg: str, w: int, max_lines: int) -> list:
        w = max(8, w)
        return [seg for seg in (msg[i * w:(i + 1) * w] for i in range(max_lines)) if seg]

    @staticmethod
    def _ell(msg: str, w: int) -> str:
        w = max(4, w)
        return msg if len(msg) <= w else msg[:w - 1] + "…"

    # Footer left block variants, widest first: (bar width, detail level).
    # Level 2 = full text, 1 = shortened text, 0 = minimal.
    _FOOT_VARIANTS = ((24, 2), (20, 2), (16, 2), (14, 1), (12, 1), (10, 0), (8, 0))
    _FOOT_TXT      = {2: 24, 1: 16, 0: 10}      # width of the free-text rows
    _FOOT_LABELS   = {True:  ("Book", "Progress", "Chapter", "Time Elapsed"),
                      False: ("Book", "Left",     "Chapter", "Time")}

    def _footer_layout(self, W: int, fh: int) -> dict:
        """Decide how the footer shares its width.  The labelled progress block
        on the left is laid out first and the key box takes what is left, so the
        two can never overlap: prefer the debug/ESC button, then at least two key
        columns, then the widest progress bars.  Leftover room is spread over the
        key columns so the box is centred and fills its space."""
        wide   = W >= 100
        labw   = 12 if wide else 7
        sep    = " : " if wide else ": "
        blk    = labw + len(sep)
        hints  = self._key_hints()
        rows_k = max(1, min(3, fh - 3))
        groups = [hints[i:i + rows_k] for i in range(0, len(hints), rows_k)]
        cw     = [max(len(f"[{k}] {t}") for k, t in g) + 1 for g in groups]
        btn_w  = 11

        def cols_fit(avail: int) -> int:
            n, used = 0, 1
            for w in cw:
                if used + w + 1 > avail:
                    break
                used += w + 1
                n += 1
            return n

        def lw_of(bw, lvl):
            return 2 + blk + max(bw + 13, self._FOOT_TXT[lvl])

        pick = None
        for want in (min(2, len(cw)), 1):
            for btn in (True, False):
                for bw, lvl in self._FOOT_VARIANTS:
                    lw    = lw_of(bw, lvl)
                    avail = W - lw - 2 - (btn_w + 3 if btn else 1)
                    n     = cols_fit(avail)
                    if n >= want:
                        pick = (bw, lvl, lw, n, btn, avail)
                        break
                if pick:
                    break
            if pick:
                break
        widths = list(cw)
        if pick is None:                           # very narrow: smallest bars, squeeze one column
            bw, lvl = self._FOOT_VARIANTS[-1]
            lw    = lw_of(bw, lvl)
            avail = W - lw - 3
            if avail >= 14:
                n, widths[0] = 1, avail - 2
            else:
                n = 0
            pick = (bw, lvl, lw, n, False, avail)
        bw, lvl, lw, n, btn, avail = pick
        lb     = lw + 2
        rb     = W - (btn_w + 3 if btn else 1)
        box_w  = (sum(widths[:n]) + n + 1) if n else 0
        slack  = (rb - lb) - box_w - 8
        if n and slack > 0:
            add = min(slack // n, 8)
            for i in range(n):
                widths[i] += add
            box_w = sum(widths[:n]) + n + 1
        bx = lb + max(0, (rb - lb - box_w) // 2) if n else W
        return {"rows": rows_k, "groups": groups[:n], "widths": widths[:n], "box_w": box_w,
                "bx": bx, "bw": bw, "lvl": lvl, "lw": lw, "btn": btn, "btn_w": btn_w,
                "wide": wide, "labw": labw, "sep": sep,
                "left_w": (bx - 4) if n else (W - 4)}

    def _draw_footer(self, W, H, fh):
        y = H - fh
        ac, di, nrm = self._cp("accent"), self._cp("dim"), self._cp("normal")
        self._sa(y, 0, BOX["h"]*(W-1), ac)

        # Azure quota warning rides on the footer's top border so it can never
        # collide with the status / error / notice text or the key box below.
        ql = self._quota_label(W)
        if ql:
            self._sa(y, 2, f" {ql[0]} ", ql[1])

        L = self._footer_layout(W, fh)
        bx, left_w, bw, lvl = L["bx"], max(8, L["left_w"]), L["bw"], L["lvl"]
        labs, labw, sep = self._FOOT_LABELS[L["wide"]], L["labw"], L["sep"]
        cx0 = 2 + labw + len(sep)                  # x of the "[" that opens a bar
        cw  = max(bw + 13, self._FOOT_TXT[lvl])    # width of the value column
        pl, st = self.player, self.player.state
        total_ch = len(self.chapters)
        self._cbar_y = -1
        self._bar_y = -1

        def label(row, name):
            self._sa(y + row, 2, f"{name:<{labw}}{sep}", di)

        # ── Left block — four labelled rows ──────────────────────────────────
        #   Book          : [████░░░] 406/2336
        #   Progress      : ≈ 380h 27m left in book
        #   Chapter       : [██░░░░░]
        #   Time Elapsed  : 8:11 / 11:37  −3:26
        label(1, labs[0])
        filled = int(self.ch_idx / max(1, total_ch - 1) * bw)
        suf = f"] {self.ch_idx+1}/{total_ch}"
        self._sa(y+1, cx0, "[" + "█"*filled + "░"*(bw-filled) + suf[:cw-bw-1], self._cp("playing"))
        self._bar_y, self._bar_x0, self._bar_x1, self._bar_bw = y + 1, cx0 + 1, cx0 + 1 + bw, bw

        label(2, labs[1])
        parts = []
        eta = self._book_eta()
        if eta > 0:
            parts.append({2: f"≈ {self._fmt_left(eta)} left in book",
                          1: f"≈ {self._fmt_left(eta)} left",
                          0: self._fmt_left(eta)}[lvl])
        sl = self._sleep_label()
        if sl:
            parts.append(sl)
        txt = "   ".join(parts)
        if len(txt) > cw and parts:
            txt = sl or parts[0]       # no room for both: the running timer wins
        self._sa(y+2, cx0, txt[:left_w - cx0 + 2], di)

        if st == "error" and pl.error_msg:
            for li, seg in enumerate(self._wrap_w(f"✗ {pl.error_msg}", left_w, 3)):
                self._sa(y + 3 + li, 2, seg, self._cp("err", bold=True))
        elif st in ("loading", "generating"):
            label(3, "Loading")
            total = max(1, pl.total_chunks)
            done  = pl.chunk_idx
            lbw   = max(6, min(bw, left_w - cx0 - 8))
            f2    = int(done / total * lbw)
            self._sa(y+3, cx0, f"[{'█'*f2}{'░'*(lbw-f2)}] {done}/{total}", self._cp("dim", bold=True))
            if st == "generating":
                self._sa(y+4, cx0, pl.anim_frame, self._cp("dim", bold=True))
        else:
            label(3, labs[2])
            label(4, labs[3])
            active = pl.duration > 0 and st in ("playing", "paused")
            spd  = max(0.01, pl.speed)
            cur, dur = (pl.raw_pos / spd, pl.duration / spd) if active else (0.0, 0.0)
            cfill = int(min(1.0, cur / dur) * bw) if dur else 0
            self._sa(y+3, cx0, "[" + "█"*cfill + "░"*(bw-cfill) + "]", nrm)
            if active:
                c1, d1, r1 = self._fmt_clock(cur), self._fmt_clock(dur), self._fmt_clock(dur - cur)
                self._sa(y+4, cx0, {2: f"{c1} / {d1}  −{r1}", 1: f"{c1} / {d1}",
                                    0: f"−{r1}"}[lvl][:cw], nrm)
                self._cbar_y, self._cbar_x0, self._cbar_bw = y + 3, cx0 + 1, bw

        if not (st == "error" and pl.error_msg):
            msg, mattr = "", nrm
            if self._toast_msg:
                msg, mattr = self._toast_msg, self._cp("accent", bold=True)
            elif pl.notice and st in ("loading", "generating", "playing", "paused"):
                msg, mattr = "⚠ " + pl.notice, self._cp("playing", bold=True)
            if msg:
                self._sa(y + 5, 2, self._ell(msg, left_w), mattr)

        # ── Key box (only when it fits next to the progress block) ───────────
        if L["widths"]:
            box_w, rows_k = L["box_w"], L["rows"]
            box_h, by = rows_k + 2, y + 1
            self._sa(by,          bx, BOX["tl"] + BOX["h"]*(box_w-2) + BOX["tr"], ac)
            self._sa(by+box_h-1,  bx, BOX["bl"] + BOX["h"]*(box_w-2) + BOX["br"], ac)
            for r in range(1, box_h-1):
                self._sa(by+r, bx,           BOX["v"], ac)
                self._sa(by+r, bx+1,         " " * (box_w-2), 0)     # clear: no stray text
                self._sa(by+r, bx+box_w-1,   BOX["v"], ac)
            cx = bx + 1
            for grp, cwid in zip(L["groups"], L["widths"]):
                for r, (k, action) in enumerate(grp):
                    ry = by + 1 + r
                    key_lbl = f"[{k}]"
                    self._sa(ry, cx, key_lbl[:cwid], ac | curses.A_BOLD)
                    room = cwid - len(key_lbl) - 1
                    if room > 0:
                        self._sa(ry, cx + len(key_lbl) + 1, action[:room], di)
                cx += cwid + 1

        if L["btn"]:
            btn_w = L["btn_w"]
            rx, by = W - btn_w - 2, y + 1
            dbg_attr = self._cp("playing", bold=True) if self._debug else self._cp("accent", bold=True)
            dbg_lbl  = "? debug" if not self._debug else "? DEBUG"
            self._sa(by,          rx, BOX["tl"] + BOX["h"]*(btn_w-2) + BOX["tr"], ac)
            self._sa(by+1,        rx, BOX["v"], ac)
            self._sa(by+1,        rx+1, f" {dbg_lbl} ".center(btn_w-2)[:btn_w-2], dbg_attr)
            self._sa(by+1,        rx+btn_w-1, BOX["v"], ac)
            self._sa(by+2,        rx, BOX["ml"] + BOX["h"]*(btn_w-2) + BOX["mr"], ac)
            self._sa(by+3,        rx, BOX["v"], ac)
            self._sa(by+3,        rx+1, "[ ESC ]".center(btn_w-2)[:btn_w-2], self._cp("err", bold=True))
            self._sa(by+3,        rx+btn_w-1, BOX["v"], ac)
            self._sa(by+4,        rx, BOX["bl"] + BOX["h"]*(btn_w-2) + BOX["br"], ac)

    def _quota_label(self, W: int):
        """(text, attr) for the footer quota warning, or None to stay hidden.
        Shown only while Azure is the configured engine and the local monthly
        counter is at or past AZURE_WARN_FRAC of the quota."""
        if self.cfg.get("engine") != "azure":
            return None
        used, quota = get_azure_usage().snapshot()
        if quota <= 0:
            return None
        frac = used / quota
        if frac < AZURE_WARN_FRAC:
            return None
        if frac >= 1.0:
            full  = f"✗ Azure quota reached: {used:,}/{quota:,} chars — resets {_next_month_label()} (UTC)"
            short = "✗ Azure quota reached"
            attr  = self._cp("err", bold=True)
        else:
            pct   = int(frac * 100)
            full  = f"⚠ Azure quota {pct}%: {used:,}/{quota:,} chars this month"
            short = f"⚠ Azure {pct}%"
            attr  = self._cp("err" if frac >= AZURE_CRIT_FRAC else "playing", bold=True)
        return (full if len(full) + 8 < W else short), attr

    # ── Floating prev/next ────────────────────────────────────────────────────

#    def _draw_float_btns(self, W, H, fh):
#        y = H - fh - 2
#        prev = " ◀ prev "
#        nxt  = " next ▶ "
#        x    = W - len(prev) - len(nxt) - 3
#        if x < 2: return
#        pa = self._cp("btn", bold=True) if self.ch_idx > 0                    else self._cp("dim")
#        na = self._cp("btn", bold=True) if self.ch_idx < len(self.chapters)-1 else self._cp("dim")
#        self._sa(y, x,               prev, pa)
#        self._sa(y, x+len(prev)+1,   nxt,  na)

    # ── Debug overlay ─────────────────────────────────────────────────────────

    def _draw_debug(self, H, W):
        p      = self.player
        bms    = self.cfg["bookmarks"].get(self._bm_key, [])
        H2, W2 = self.scr.getmaxyx()
        dh     = min(21, max(6, H2 - 4))
        dy     = max(3, H2 - dh - 4)
        dw     = min(86, W2 - 4)
        dx     = max(0, (W2 - dw) // 2)

        # Flood-fill interior with solid hdr background so nothing bleeds through
        bg_attr = self._cp("hdr")
        for r in range(dh):
            try: self.scr.addstr(dy+r, dx, " "*dw, bg_attr)
            except curses.error: pass
        self._sa(dy,      dx, BOX["tl"]+BOX["h"]*(dw-2)+BOX["tr"], self._cp("playing", bold=True))
        self._sa(dy+dh-1, dx, BOX["bl"]+BOX["h"]*(dw-2)+BOX["br"], self._cp("playing", bold=True))
        for r in range(1, dh-1):
            self._sa(dy+r, dx,      BOX["v"], self._cp("playing", bold=True))
            self._sa(dy+r, dx+dw-1, BOX["v"], self._cp("playing", bold=True))
        self._sa(dy, dx+2, " DEBUG  (? or Bksp to close) ", self._cp("playing", bold=True))

        eng_avail = "  ".join(
            f"{ENGINE_META[k]['label']} {'✓' if self._mgr.availability.get(k) else '✗'}"
            for k in ENGINE_ORDER)
        cfg_engine = self.cfg.get('engine', 'edge-tts')
        engine, voice = self._resolve_engine()
        pause  = self._mgr.pause_remaining(cfg_engine)
        speed  = SPEEDS[self.cfg['speed_index']]
        pl_status = "  ".join(
            f"ch{self.ch_idx+1+i}:{self._preload.status(self.ch_idx+i, engine, voice, speed)}"
            for i in range(1, PRELOAD_AHEAD+1)
            if self.ch_idx+i < len(self.chapters)
        )
        _au, _aq = get_azure_usage().snapshot()
        az_dbg = (f"{_au:,}/{_aq:,} chars ({_au * 100 // _aq}%)" if _aq
                  else f"{_au:,} chars (no limit)")
        ctl = (self._ctl.path if self._ctl else f"off ({self._ctl_err or 'unavailable'})")
        mp  = ("active" if (self._mpris and self._mpris.active)
               else f"off ({(self._mpris.error if self._mpris else '') or 'starting'})")
        rows = [
            f"  File       : {self.filename}",
            f"  Chapter    : {self.ch_idx+1}/{len(self.chapters)}  scroll={self.view_scroll}  snake={self._snake_scroll}",
            f"  Scenario   : {self._reading_scenario()}  nav={self.nav_visible}  rpanel={self.rpanel}",
            f"  Player     : state={p.state}  backend={p.backend_name}  chunk={p.chunk_idx}/{p.total_chunks}",
            f"  Playback   : raw={p.raw_pos:.1f}/{p.duration:.1f}s  speed={p.speed:.2f}×  char={p.est_char_pos}/{p.chapter_len}",
            f"  Highlight  : sentence={p.hl_sentence}  word={p.hl_word}",
            f"  Engine     : {cfg_engine} → {engine}/{voice}  pause={pause}s",
            f"  Engines    : {eng_avail}",
            f"  Preload    : {pl_status or 'n/a'}",
            f"  Azure quota: {az_dbg}",
            f"  Config     : speed={speed}×  align={self.cfg.get('align')}  "
                           f"zoom={self.cfg.get('zoom')}  theme={self.cfg.get('theme')}",
            f"  Services   : ctl={ctl}  mpris={mp}",
            f"  Sleep      : {self._sleep_label() or 'off'}   resume={self._resume_ch}:{self._resume_pos}",
            f"  Nav        : nav_vis={self.nav_visible}  rpanel={self.rpanel}  focus={self.focus}",
            f"  RP section : {self._rp_section}  engine_sel={self._engine_sel}  voice_sel={self._voice_sel}",
            f"  Autoscroll : {self._autoscroll}  Highlight: {self._highlight}",
            f"  Bookmarks  : {len(bms)} for this file",
            f"  Last key   : {self._last_key}",
            f"  Log        : {LOG_PATH}",
        ]
        for i, row in enumerate(rows[:dh-2]):
            self._sa(dy+1+i, dx+1, row[:dw-2], self._cp("hdr"))

    # ── Help overlay ──────────────────────────────────────────────────────────

    def _help_blocks(self) -> list:
        blocks = []
        for title, items in HELP_SECTIONS:
            rows = []
            for it in items:
                if it[0] is None:
                    rows.append((it[1], it[2]))
                else:
                    rows.append((self._kb_label(it[0]), it[1]))
            blocks.append((title, rows))
        return blocks

    def _draw_help(self, H, W):
        blocks = self._help_blocks()
        dw, dh = min(W - 4, 108), H - 4
        if dw < 30 or dh < 6:
            return
        dx, dy = (W - dw) // 2, 2
        inner_w = dw - 4
        two  = inner_w >= 84
        colw = (inner_w - 3) // 2 if two else inner_w
        keyw = min(15, max(len(k) for _, rows in blocks for k, _ in rows))

        def col_lines(bs):
            out = []
            for title, rows in bs:
                out.append(("h", title, ""))
                for k, lbl in rows:
                    out.append(("r", k, lbl))
                out.append(("b", "", ""))
            return out

        if two:
            total = sum(len(r) + 2 for _, r in blocks)
            left, right, acc = [], [], 0
            for b in blocks:
                (left if acc < total / 2 else right).append(b)
                acc += len(b[1]) + 2
            cols = [col_lines(left), col_lines(right)]
        else:
            cols = [col_lines(blocks)]

        vis  = dh - 4
        maxs = max(0, max(len(c) for c in cols) - vis)
        self._help_scroll = max(0, min(self._help_scroll, maxs))

        ac = self._cp("accent", bold=True)
        for r in range(dh):
            self._sa(dy + r, dx, " " * dw, self._cp("normal"))
        self._sa(dy,        dx, BOX["tl"] + BOX["h"] * (dw - 2) + BOX["tr"], ac)
        self._sa(dy + dh-1, dx, BOX["bl"] + BOX["h"] * (dw - 2) + BOX["br"], ac)
        for r in range(1, dh - 1):
            self._sa(dy + r, dx,          BOX["v"], ac)
            self._sa(dy + r, dx + dw - 1, BOX["v"], ac)
        self._sa(dy, dx + 3, " KEYS — readaloud ", self._cp("playing", bold=True))

        for ci, lines in enumerate(cols):
            cx = dx + 2 + ci * (colw + 3)
            for r in range(vis):
                li = self._help_scroll + r
                if li >= len(lines):
                    break
                kind, a, b = lines[li]
                y = dy + 2 + r
                if kind == "h":
                    self._sa(y, cx, a, self._cp("playing", bold=True))
                elif kind == "r":
                    self._sa(y, cx, f"{a:<{keyw}}", ac)
                    self._sa(y, cx + keyw + 2, b[:max(0, colw - keyw - 2)], self._cp("normal"))
        hint = " ↑↓ PgUp PgDn scroll   " + self._kb_label("help") + " / Esc close "
        self._sa(dy + dh - 1, dx + max(2, dw - len(hint) - 3), hint, self._cp("dim"))

    def _handle_help_key(self, key):
        if (key in self._kb.get("help", []) or key in (27, curses.KEY_BACKSPACE, 127, 8)
                or key in self._kb.get("close_panel", [])):
            self._help = False
        elif key == curses.KEY_UP:
            self._help_scroll = max(0, self._help_scroll - 1)
        elif key == curses.KEY_DOWN:
            self._help_scroll += 1
        elif key == curses.KEY_PPAGE:
            self._help_scroll = max(0, self._help_scroll - 10)
        elif key == curses.KEY_NPAGE:
            self._help_scroll += 10

    # ── Mouse ─────────────────────────────────────────────────────────────────

    def _handle_mouse(self):
        try:
            _, mx, my, _, bstate = curses.getmouse()
        except curses.error:
            return
        H, W = self.scr.getmaxyx()

        ctrl_scroll_up   = (bstate & curses.BUTTON4_PRESSED) and (bstate & curses.BUTTON_CTRL)
        ctrl_scroll_down = (bstate & curses.BUTTON5_PRESSED) and (bstate & curses.BUTTON_CTRL)
        plain_up         = (bstate & curses.BUTTON4_PRESSED) and not (bstate & curses.BUTTON_CTRL)
        plain_down       = (bstate & curses.BUTTON5_PRESSED) and not (bstate & curses.BUTTON_CTRL)

        self._last_mouse = (f"x={mx} y={my} "
                            f"cu={bool(ctrl_scroll_up)} cd={bool(ctrl_scroll_down)} "
                            f"pu={bool(plain_up)} pd={bool(plain_down)}")

        if self._help:                       # help overlay swallows the mouse; wheel scrolls it
            if plain_up:
                self._help_scroll = max(0, self._help_scroll - 3)
            elif plain_down:
                self._help_scroll += 3
            return

        if ctrl_scroll_up:
            zi = self.cfg.get("zoom", ZOOM_DEFAULT)
            if zi > 0:
                self.cfg["zoom"] = zi - 1
                save_config(self.cfg)
                self._invalidate()
            _kitty_font(_KITTY_INC)
            return
        if ctrl_scroll_down:
            zi = self.cfg.get("zoom", ZOOM_DEFAULT)
            if zi < len(ZOOM_LEVELS) - 1:
                self.cfg["zoom"] = zi + 1
                save_config(self.cfg)
                self._invalidate()
            _kitty_font(_KITTY_DEC)
            return

        nav_w, tl, tw, rpl, rpw, hh, fh, ch = self._layout(H, W)
        scenario = self._reading_scenario()

        # ── Progress bar: scroll wheel to step chapters ───────────────────────
        if (plain_up or plain_down) and my == self._bar_y and self._bar_x0 <= mx <= self._bar_x1 + 10:
            step = -1 if plain_up else 1
            target = max(0, min(len(self.chapters)-1, self.ch_idx + step))
            if target != self.ch_idx:
                was = self.player.state in ("playing", "paused", "loading", "generating")
                self.player.stop()
                self.ch_idx = target
                self._invalidate()
                if was:
                    self._play()
            return

        # ── Progress bar: left-click to jump chapter ─────────────────────────
        left_click = bool(bstate & curses.BUTTON1_PRESSED)
        if left_click and my == self._bar_y and self._bar_x0 <= mx <= self._bar_x1 + 10:
            total_ch = len(self.chapters)
            if total_ch > 1:
                # Map click position within the bar to a chapter index
                bar_pos = mx - self._bar_x0
                ratio   = max(0.0, min(1.0, bar_pos / max(1, self._bar_bw - 1)))
                target  = int(round(ratio * (total_ch - 1)))
                if target != self.ch_idx:
                    was = self.player.state in ("playing", "paused", "loading", "generating")
                    self.player.stop()
                    self.ch_idx = target
                    self._invalidate()
                    if was:
                        self._play()
            return

        # ── Chapter bar: left-click seeks inside the chapter (snaps to a sentence) ──
        if (left_click and my == self._cbar_y
                and self._cbar_x0 <= mx <= self._cbar_x0 + self._cbar_bw
                and self.player.duration > 0):
            ratio = max(0.0, min(1.0, (mx - self._cbar_x0) / max(1, self._cbar_bw - 1)))
            self.player.seek_raw(ratio * self.player.duration, snap=True)
            return

        if plain_up or plain_down:
            delta = -3 if plain_up else 3
            if self.rpanel and mx >= rpl:
                if self.rpanel == "voices":
                    if self._rp_section == "voice":
                        nv = len(get_voices_for_engine(ENGINE_ORDER[self._engine_sel]))
                        self._voice_sel = max(0, min(max(0, nv-1), self._voice_sel + delta))
                    else:
                        step = -1 if delta < 0 else 1
                        self._engine_sel = max(0, min(len(ENGINE_ORDER)-1, self._engine_sel + step))
                else:
                    if self.rpanel == "quotes":
                        n_items = len(self.cfg.get("quotes", {}).get(self._bm_key, []))
                    else:
                        n_items = len(self.cfg["bookmarks"].get(self._bm_key, []))
                    self.rp_sel = max(0, min(max(0, n_items-1), self.rp_sel + delta))
            elif self.nav_visible and mx < nav_w:
                self.ch_idx = max(0, min(len(self.chapters)-1, self.ch_idx + delta))
                self._invalidate()
            else:
                # Text area scroll — scenario-aware
                if scenario == 1:
                    lines = self._tlines if self._tlines else []
                    maxs  = max(0, len(lines)-5)
                    self.view_scroll = max(0, min(maxs, self.view_scroll + delta))
                else:
                    lines = self._tlines if self._tlines else []
                    n_cols = 2 if scenario == 2 else 3
                    H2, W2 = self.scr.getmaxyx()
                    vis_rows = ch - 1
                    total_vis = vis_rows * n_cols
                    maxs = max(0, len(lines) - total_vis)
                    self._snake_scroll = max(0, min(maxs, self._snake_scroll + delta))

    # ── Keyboard ──────────────────────────────────────────────────────────────

    def _kb_match(self, key: int, action: str) -> bool:
        """Return True if key matches the resolved codes for action."""
        return key in self._kb.get(action, [])

    def _handle_key(self, key):
        if key == -1: return
        try:
            self._last_key = f"{key} ({chr(key) if 32<=key<127 else '?'})"
        except Exception:
            self._last_key = str(key)

        if self._help:                       # help overlay owns the keyboard
            self._handle_help_key(key)
            return

        if self.focus == "rpanel" and self.rpanel:
            if self._handle_rp_key(key):
                return

        kb = self._kb_match

        # ── Quit (Esc by default; user can remap via keybinds) — confirm first ──
        if kb(key, "quit"):
            if self._confirm_quit():
                self._save_resume()
                self._preload.invalidate()
                self.player.stop(); self.running = False
            return

        # ── Meta ───────────────────────────────────────────────────────────────
        if kb(key, "toggle_debug"):
            self._debug = not self._debug; return

        # ── Display ────────────────────────────────────────────────────────────
        if kb(key, "toggle_hl"):
            self._highlight = not self._highlight; return

        if kb(key, "cycle_align"):
            cur = self.cfg.get("align","left")
            self.cfg["align"] = ALIGN_ORDER[(ALIGN_ORDER.index(cur)+1) % len(ALIGN_ORDER)]
            save_config(self.cfg); self._invalidate(); return

        if kb(key, "cycle_theme"):
            cur = self.cfg.get("theme","terminal")
            idx = THEME_ORDER.index(cur) if cur in THEME_ORDER else 0
            self.cfg["theme"] = THEME_ORDER[(idx+1) % len(THEME_ORDER)]
            save_config(self.cfg); self._setup_colors(); return

        if kb(key, "toggle_auto"):
            cycle = {"off": "creep", "creep": "page", "page": "off"}
            self._autoscroll = cycle.get(self._autoscroll, "page"); return

        # ── Playback ───────────────────────────────────────────────────────────
        if kb(key, "play_pause"):
            self._toggle_play(); return

        if kb(key, "play_chapter"):
            self._resume_pos, self._resume_ch = 0, -1
            self.player.stop(); self._play(); return

        if kb(key, "next_chapter"):
            self._change_chapter(+1); return

        if kb(key, "prev_chapter"):
            self._change_chapter(-1); return

        if kb(key, "skip_fwd"):
            self._skip(+1); return

        if kb(key, "skip_back"):
            self._skip(-1); return

        if kb(key, "cycle_speed"):
            self._set_speed_index((self.cfg["speed_index"] + 1) % len(SPEEDS)); return

        if kb(key, "sleep_timer"):
            self._cycle_sleep(); return

        if kb(key, "help"):
            self._help, self._help_scroll = True, 0; return

        if kb(key, "export"):
            self._export_chapter(); return

        if kb(key, "export_lexicon"):
            self._export_lexicon(); return

        if kb(key, "text_search"):
            self._search_text(); return

        # ── Navigation ─────────────────────────────────────────────────────────
        if kb(key, "toggle_nav"):
            self.nav_visible = not self.nav_visible
            self._invalidate(); return

        if kb(key, "cycle_focus"):
            order = ["chapters","text"]
            if self.rpanel: order.append("rpanel")
            cur = self.focus if self.focus in order else "chapters"
            self.focus = order[(order.index(cur)+1) % len(order)]
            return

        if kb(key, "goto_chapter"):
            self._goto_chapter(); return

        if kb(key, "search"):
            self._search_chapters(); return

        # ── Panels ─────────────────────────────────────────────────────────────
        if kb(key, "panel_voices"):
            if self.rpanel == "voices":
                self.rpanel = None; self.focus = "text"
            else:
                self.rpanel = "voices"
                self._rp_section = "engine"
                self._engine_sel = ENGINE_ORDER.index(self.cfg.get("engine","edge-tts"))
                self._voice_sel  = self.cfg.get("voice_index", 0)
                self.rp_scroll   = 0
                self.focus       = "rpanel"
            self._invalidate(); return

        if kb(key, "panel_bmarks"):
            if self.rpanel == "bookmarks":
                self.rpanel = None; self.focus = "text"
            else:
                self.rpanel = "bookmarks"
                self.rp_sel = 0; self.rp_scroll = 0
                self.focus  = "rpanel"
            self._invalidate(); return

        if kb(key, "panel_quotes"):
            if self.rpanel == "quotes":
                self.rpanel = None; self.focus = "text"
            else:
                self.rpanel = "quotes"
                self.rp_sel = 0; self.rp_scroll = 0
                self.focus  = "rpanel"
            self._invalidate(); return

        if kb(key, "close_panel"):
            if self.rpanel:
                self.rpanel = None; self.focus = "text"
                self._invalidate()
            elif self._debug:
                self._debug = False
            return

        # ── Content ────────────────────────────────────────────────────────────
        if kb(key, "add_bookmark"):
            bms = self.cfg["bookmarks"].setdefault(self._bm_key, [])
            if not any(bm["chapter"] == self.ch_idx for bm in bms):
                bms.append({"chapter": self.ch_idx, "note": ""})
                save_config(self.cfg)
                log.info("bookmark added ch=%d", self.ch_idx)
            return

        if kb(key, "save_quote"):
            self._save_quote(); return

        # Arrow keys — scenario-aware scrolling
        scenario = self._reading_scenario()

        if self.focus == "chapters":
            if key == curses.KEY_UP and self.ch_idx > 0:
                self.ch_idx -= 1; self._invalidate()
            elif key == curses.KEY_DOWN and self.ch_idx < len(self.chapters)-1:
                self.ch_idx += 1; self._invalidate()
        elif self.focus == "rpanel" and self.rpanel:
            self._handle_rp_key(key)
        else:
            if scenario == 1:
                # Single-column scroll
                lines = self._tlines if self._tlines else []
                maxs  = max(0, len(lines)-5)
                if key == curses.KEY_UP:
                    self.view_scroll = max(0, self.view_scroll-1)
                elif key == curses.KEY_DOWN:
                    self.view_scroll = min(maxs, self.view_scroll+1)
                elif key == curses.KEY_PPAGE:
                    self.view_scroll = max(0, self.view_scroll-20)
                elif key == curses.KEY_NPAGE:
                    self.view_scroll = min(maxs, self.view_scroll+20)
            else:
                # Multi-column snake scroll
                H, W = self.scr.getmaxyx()
                _, _, _, _, _, hh, fh, ch_h = self._layout(H, W)
                vis_rows  = ch_h - 1
                n_cols    = 2 if scenario == 2 else 3
                lines     = self._tlines if self._tlines else []
                total_vis = vis_rows * n_cols
                maxs      = max(0, len(lines) - total_vis)
                step      = vis_rows  # one full column page
                if key == curses.KEY_UP:
                    self._snake_scroll = max(0, self._snake_scroll - 1)
                elif key == curses.KEY_DOWN:
                    self._snake_scroll = min(maxs, self._snake_scroll + 1)
                elif key == curses.KEY_PPAGE:
                    self._snake_scroll = max(0, self._snake_scroll - step)
                elif key == curses.KEY_NPAGE:
                    self._snake_scroll = min(maxs, self._snake_scroll + step)

    def _handle_rp_key(self, key) -> bool:
        """Handle key when right panel is focused. Returns True if consumed."""
        # Backspace closes the panel (Esc is now quit; backspace is close_panel)
        if key in self._kb.get("close_panel", []):
            self.rpanel = None; self.focus = "text"
            self._invalidate()
            return True

        if self.rpanel == "voices":
            num_engines = len(ENGINE_ORDER)

            if self._rp_section == "engine":
                if key == curses.KEY_UP:
                    self._engine_sel = max(0, self._engine_sel - 1); return True
                if key == curses.KEY_DOWN:
                    self._engine_sel = min(num_engines-1, self._engine_sel + 1); return True
                if key == ord('\t') or key == curses.KEY_RIGHT:
                    # Switch to voice sub-section
                    self._rp_section = "voice"
                    self._voice_sel  = self.cfg.get("voice_index", 0)
                    self.rp_scroll   = 0
                    return True
                if key in (curses.KEY_ENTER, 10, 13):
                    # Select engine
                    eng = ENGINE_ORDER[self._engine_sel]
                    if self._mgr.is_available(eng):
                        was = self.player.state in ("playing","paused","loading","generating")
                        self.cfg["engine"]      = eng
                        self.cfg["voice_index"] = 0
                        self._voice_sel         = 0
                        self.rp_scroll          = 0
                        save_config(self.cfg)
                        self._preload.invalidate()
                        log.info("engine changed to %s", eng)
                        if was: self.player.stop(); self._play()
                    return True

            elif self._rp_section == "voice":
                eng_for_voices = ENGINE_ORDER[self._engine_sel]
                voices         = get_voices_for_engine(eng_for_voices)
                if key == curses.KEY_UP:
                    self._voice_sel = max(0, self._voice_sel - 1); return True
                if key == curses.KEY_DOWN:
                    self._voice_sel = min(max(0,len(voices)-1), self._voice_sel + 1); return True
                if key == ord('\t') or key == curses.KEY_LEFT:
                    # Switch back to engine section
                    self._rp_section = "engine"; return True
                if key in (curses.KEY_ENTER, 10, 13):
                    # Unavailable engines (✗) can be browsed but not activated —
                    # otherwise synthesis silently falls back to Edge TTS while
                    # the header still claims the unavailable engine.
                    if (voices and self._voice_sel < len(voices) and voices[0][3] != ""
                            and self._mgr.is_available(eng_for_voices)):
                        was = self.player.state in ("playing","paused","loading","generating")
                        self.cfg["engine"]      = eng_for_voices
                        self.cfg["voice_index"] = self._voice_sel
                        save_config(self.cfg)
                        self._preload.invalidate()
                        log.info("voice changed: engine=%s voice=%s",
                                 eng_for_voices, voices[self._voice_sel][0])
                        if was: self.player.stop(); self._play()
                    return True

        elif self.rpanel == "bookmarks":
            bms = self.cfg["bookmarks"].get(self._bm_key, [])
            if key == curses.KEY_UP:
                self.rp_sel = max(0, self.rp_sel-1); return True
            if key == curses.KEY_DOWN:
                self.rp_sel = min(max(0,len(bms)-1), self.rp_sel+1); return True
            if key in (curses.KEY_ENTER, 10, 13):
                if bms and self.rp_sel < len(bms):
                    target = bms[self.rp_sel]["chapter"]
                    self.player.stop()
                    self.ch_idx = target
                    self._invalidate()
                    self.rpanel = None; self.focus = "text"
                    self._play()
                return True
            if key in (ord('d'), ord('D')):
                if bms and self.rp_sel < len(bms):
                    bms.pop(self.rp_sel)
                    self.rp_sel = max(0, self.rp_sel-1)
                    self.cfg["bookmarks"][self._bm_key] = bms
                    save_config(self.cfg)
                    log.info("bookmark deleted idx=%d", self.rp_sel)
                return True

        elif self.rpanel == "quotes":
            quotes = self.cfg.get("quotes", {}).get(self._bm_key, [])
            if key == curses.KEY_UP:
                self.rp_sel = max(0, self.rp_sel-1); return True
            if key == curses.KEY_DOWN:
                self.rp_sel = min(max(0, len(quotes)-1), self.rp_sel+1); return True
            if key in (ord('d'), ord('D')):
                if quotes and self.rp_sel < len(quotes):
                    quotes.pop(self.rp_sel)
                    self.rp_sel = max(0, self.rp_sel-1)
                    self.cfg.setdefault("quotes", {})[self._bm_key] = quotes
                    save_config(self.cfg)
                    log.info("quote deleted idx=%d", self.rp_sel)
                return True
            if key in (ord('e'), ord('E')):
                self._export_quotes(); return True
            if key in self._kb.get("save_quote", []):
                self._save_quote(); return True

        return False

    # ── Quit confirmation prompt ────────────────────────────────────────────

    def _confirm_quit(self) -> bool:
        """Show a one-line confirmation bar. Returns True if user confirms."""
        H, W = self.scr.getmaxyx()
        prompt = " Quit readaloud? [y] yes  [n / Esc] no "
        self._sa(H-2, 0, " "*(W-1), self._cp("err"))
        self._sa(H-2, max(0, (W - len(prompt)) // 2), prompt, self._cp("err", bold=True))
        self.scr.refresh()
        while True:
            k = self.scr.getch()
            if k in (ord('y'), ord('Y')):
                return True
            if k in (ord('n'), ord('N'), 27):
                return False

    # ── Goto chapter inline prompt ────────────────────────────────────────────

    def _goto_chapter(self):
        H, W = self.scr.getmaxyx()
        curses.curs_set(1)
        prompt = f" Go to chapter (1–{len(self.chapters)}): "
        self._sa(H-2, 0, " "*(W-1), self._cp("ftr"))
        self._sa(H-2, 0, prompt, self._cp("ftr", bold=True))
        self.scr.refresh()
        buf = ""
        while True:
            k = self.scr.getch()
            if k in (curses.KEY_ENTER, 10, 13): break
            elif k == 27: buf = ""; break
            elif k in (curses.KEY_BACKSPACE, 127): buf = buf[:-1]
            elif ord('0') <= k <= ord('9'): buf += chr(k)
            self._sa(H-2, len(prompt), buf.ljust(6), self._cp("ftr", bold=True))
            self.scr.refresh()
        curses.curs_set(0)
        if buf:
            try:
                n = int(buf)-1
                if 0 <= n < len(self.chapters):
                    self.player.stop(); self.ch_idx = n
                    self._invalidate(); self._play()
            except ValueError:
                pass


    # ── Chapter search inline prompt ─────────────────────────────────────────

    def _search_chapters(self):
        """Fuzzy-search chapter titles; navigate to result on Enter."""
        H, W = self.scr.getmaxyx()
        curses.curs_set(1)
        prompt = " Search chapters: "
        buf = self._search_query

        def _matches(query):
            q = query.lower()
            return [(i, t) for i, (t, _) in enumerate(self.chapters)
                    if q in t.lower()] if q else []

        sel = 0
        while True:
            matches = _matches(buf)
            self._sa(H-2, 0, " "*(W-1), self._cp("ftr"))
            self._sa(H-2, 0, prompt + buf, self._cp("ftr", bold=True))
            max_res = min(6, len(matches))
            for ri in range(max_res):
                idx, title = matches[ri]
                ry = H - 3 - (max_res - 1 - ri)
                attr = self._cp("sel", bold=True) if ri == sel else self._cp("normal")
                line = f"  {title}"
                self._sa(ry, 0, " "*(W-1), attr)
                self._sa(ry, 0, line[:W-1], attr)
            self.scr.move(H-2, len(prompt)+len(buf))
            self.scr.refresh()

            k = self.scr.getch()
            if k in (curses.KEY_ENTER, 10, 13):
                if matches and sel < len(matches):
                    target, _ = matches[sel]
                    self._search_query = buf
                    curses.curs_set(0)
                    self.player.stop()
                    self.ch_idx = target
                    self._invalidate()
                    self._play()
                    return
                break
            elif k == 27:
                break
            elif k == curses.KEY_UP:
                sel = max(0, sel - 1)
            elif k == curses.KEY_DOWN:
                sel = min(max(0, len(matches)-1), sel + 1)
            elif k in (curses.KEY_BACKSPACE, 127, 8):
                buf = buf[:-1]; sel = 0
            elif 32 <= k < 127:
                buf += chr(k); sel = 0
        self._search_query = buf
        curses.curs_set(0)

    # ── Full-text search inline prompt ───────────────────────────────────────

    def _search_text(self):
        """Search the TEXT of the whole book (from the current chapter onward,
        wrapping round); Enter jumps there and plays from that sentence."""
        H, W = self.scr.getmaxyx()
        if self._lower is None:
            self._lower = [t.lower() for _, t in self.chapters]
        curses.curs_set(1)
        prompt = " Search text: "
        buf, sel = "", 0
        n = len(self.chapters)
        order = list(range(self.ch_idx, n)) + list(range(0, self.ch_idx))

        def _hits(query):
            q = query.lower()
            out = []
            if len(q) < 3:
                return out
            for ci in order:
                low = self._lower[ci]
                p, cnt = low.find(q), 0
                while p != -1 and cnt < 3:
                    out.append((ci, p)); cnt += 1
                    p = low.find(q, p + len(q))
                if len(out) >= 200:
                    break
            return out

        hits = []
        while True:
            hits = _hits(buf)
            self._sa(H-2, 0, " "*(W-1), self._cp("ftr"))
            note = "" if len(buf) >= 3 else "  (3+ letters)"
            self._sa(H-2, 0, prompt + buf + note, self._cp("ftr", bold=True))
            max_res = min(6, len(hits))
            for ri in range(max_res):
                ci, p = hits[ri]
                t = self.chapters[ci][1]
                snip = " ".join(t[max(0, p - 24): p + len(buf) + 40].split())
                title = self.chapters[ci][0][:22]
                attr = self._cp("sel", bold=True) if ri == sel else self._cp("normal")
                ry = H - 3 - (max_res - 1 - ri)
                self._sa(ry, 0, " "*(W-1), attr)
                self._sa(ry, 0, f"  {title:<22}  …{snip}…"[:W-1], attr)
            self.scr.move(H-2, min(W-2, len(prompt) + len(buf)))
            self.scr.refresh()

            k = self.scr.getch()
            if k in (curses.KEY_ENTER, 10, 13):
                if hits and sel < len(hits):
                    ci, p = hits[sel]
                    curses.curs_set(0)
                    self.player.stop()
                    self.ch_idx = ci
                    self._invalidate()
                    self._play(start_char=p)
                    return
                break
            elif k == 27:
                break
            elif k == curses.KEY_UP:
                sel = max(0, sel - 1)
            elif k == curses.KEY_DOWN:
                sel = min(max(0, len(hits)-1), sel + 1)
            elif k in (curses.KEY_BACKSPACE, 127, 8):
                buf = buf[:-1]; sel = 0
            elif 32 <= k < 127:
                buf += chr(k); sel = 0
        curses.curs_set(0)

    # ── Save highlighted sentence as quote ────────────────────────────────────

    def _save_quote(self):
        """Save the sentence being read to the quotes list."""
        p = self.player
        if p.state not in ("playing", "paused") or not p.hl_sentence:
            return
        _, text = self.chapters[self.ch_idx]
        s, e = p.hl_sentence
        quote_text = " ".join(text[s:e].split())
        if not quote_text:
            return
        ch_title, _ = self.chapters[self.ch_idx]
        quotes = self.cfg.setdefault("quotes", {}).setdefault(self._bm_key, [])
        if not any(q["text"] == quote_text for q in quotes):
            quotes.append({"text": quote_text, "chapter": self.ch_idx, "title": ch_title})
            save_config(self.cfg)
            self._toast("Quote saved")
            log.info("quote saved ch=%d: %s…", self.ch_idx, quote_text[:40])

    # ── Right panel: quotes ───────────────────────────────────────────────────

    def _draw_rp_quotes(self, left, width, top, height):
        focused = self.focus == "rpanel"
        quotes  = self.cfg.get("quotes", {}).get(self._bm_key, [])
        label   = f" QUOTES ({len(quotes)})" + (" ←" if focused else "")
        self._sa(top,   left, label,          self._cp("accent", bold=True))
        self._sa(top,   left+width-6, "Bksp", self._cp("dim"))
        self._sa(top+1, left, BOX["h"]*width, self._cp("accent"))

        if not quotes:
            self._sa(top+2, left+1, "No quotes yet.",          self._cp("dim"))
            self._sa(top+3, left+1, "While playing press c",   self._cp("dim"))
            self._sa(top+4, left+1, "to capture a sentence.",  self._cp("dim"))
        else:
            visible = max(1, height - 9)
            if self.rp_sel < self.rp_scroll:
                self.rp_scroll = self.rp_sel
            elif self.rp_sel >= self.rp_scroll + visible:
                self.rp_scroll = self.rp_sel - visible + 1
            for row in range(visible):
                idx = self.rp_scroll + row
                y   = top + 2 + row
                if idx >= len(quotes):
                    break
                snippet = quotes[idx]["text"][:max(1, width-2)]
                is_sel  = (idx == self.rp_sel and focused)
                attr    = self._cp("sel", bold=True) if is_sel else self._cp("normal")
                self._sa(y, left, f" {snippet}".ljust(width)[:width], attr)
            # Preview of the selected quote: its chapter title, then the full text
            if quotes and self.rp_sel < len(quotes):
                q      = quotes[self.rp_sel]
                wrap_w = max(8, width - 2)
                full   = q["text"]
                wlines = []
                while len(full) > wrap_w:
                    cut = full.rfind(" ", 0, wrap_w)
                    if cut == -1: cut = wrap_w
                    wlines.append(full[:cut])
                    full = full[cut:].lstrip()
                wlines.append(full)
                py = top + 2 + min(visible, len(quotes))
                self._sa(py, left, BOX["h"]*width, self._cp("dim"))
                self._sa(py+1, left+1, str(q.get("title", ""))[:wrap_w], self._cp("accent", bold=True))
                for li, wl in enumerate(wlines[:4]):
                    if py + 2 + li < top + height - 1:
                        self._sa(py+2+li, left+1, wl[:wrap_w], self._cp("playing"))

        hint = " ↑↓:nav  d=del  e=export"
        self._sa(top+height-1, left, hint[:width], self._cp("dim"))


# ─── File picker ─────────────────────────────────────────────────────────────

def pick_file(stdscr):
    curses.curs_set(0)
    curses.start_color(); curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_WHITE, -1)
    curses.init_pair(2, curses.COLOR_CYAN,  -1)
    curses.init_pair(3, curses.COLOR_BLACK,  curses.COLOR_CYAN)
    curses.init_pair(8, curses.COLOR_WHITE,  curses.COLOR_BLUE)
    cwd, sel, scroll = Path.home(), 0, 0

    def entries(d):
        out = []
        try:
            if d != d.parent: out.append(("..", True, d.parent))
            for p in sorted(d.iterdir(), key=lambda p:(not p.is_dir(), p.name.lower())):
                if not p.name.startswith(".") and (p.is_dir() or p.suffix.lower() in SUPPORTED_EXTS):
                    out.append((p.name, p.is_dir(), p))
        except PermissionError: pass
        return out

    elist = entries(cwd)
    while True:
        stdscr.erase()
        H, W = stdscr.getmaxyx()
        try:
            stdscr.addstr(0, 0, " "*(W-1), curses.color_pair(8)|curses.A_BOLD)
            stdscr.addstr(0, 0, f"  📜 readaloud — {cwd}"[:W-1], curses.color_pair(8)|curses.A_BOLD)
            stdscr.addstr(1, 0, "─"*(W-1), curses.color_pair(2))
        except curses.error: pass
        vis = H-5
        if sel < scroll: scroll = sel
        elif sel >= scroll+vis: scroll = sel-vis+1
        for row in range(vis):
            idx = scroll+row
            if idx >= len(elist): break
            name, is_dir, _ = elist[idx]
            pre  = "📁 " if is_dir else "📄 "
            line = f"  {pre}{name}"
            attr = (curses.color_pair(3)|curses.A_BOLD if idx==sel
                    else curses.color_pair(2) if is_dir
                    else curses.color_pair(1))
            try:
                stdscr.addstr(2+row, 0,
                    line[:W-1].ljust(W-1) if idx==sel else line[:W-1], attr)
            except curses.error: pass
        try:
            stdscr.addstr(H-2, 0, "  ↑↓:nav  Enter:open  q:quit"[:W-1], curses.color_pair(2))
        except curses.error: pass
        stdscr.refresh()
        k = stdscr.getch()
        if k in (ord('q'), 27): return None
        elif k == curses.KEY_UP:   sel = max(0, sel-1)
        elif k == curses.KEY_DOWN: sel = min(max(0, len(elist)-1), sel+1)
        elif k in (curses.KEY_ENTER, 10, 13) and elist:
            name, is_dir, path = elist[sel]
            if is_dir: cwd=path; elist=entries(cwd); sel=scroll=0
            else: return str(path)


# ─── Main ─────────────────────────────────────────────────────────────────────

def main():
    # Esc is the quit key — without this curses waits ~1s after Esc for an escape sequence
    os.environ.setdefault("ESCDELAY", "25")
    if "--ctl" in sys.argv:                       # remote-control a running instance
        sys.exit(ctl_main([a for a in sys.argv[1:] if a != "--ctl"]))
    if "--gen-lexicon" in sys.argv:              # headless: build lexicon.json from a book
        files = [a for a in sys.argv[1:] if not a.startswith("--")]
        if not files:
            print("Usage: readaloud --gen-lexicon book.epub"); sys.exit(2)
        sys.exit(lexgen_cli(files[0]))
    check_deps()
    cfg = load_config()
    set_player_pref(cfg.get("player", "auto"))

    # Initialise the backend manager early so scan happens before curses starts
    mgr = get_manager()
    log.info("Available engines: %s  player: %s", mgr.available_engines(),
             "mpv" if _want_mpv() else "ffplay")
    if not mgr.available_engines():
        print("\033[1;31m✗ No TTS engine available.\033[0m  Install at least one "
              "(edge-tts, azure, kokoro/pykokoro, piper) in the readaloud venv — see README.")
        sys.exit(1)

    # Ensure configured engine is actually available; fall back to edge-tts
    if not mgr.is_available(cfg.get("engine", "edge-tts")):
        available = mgr.available_engines()
        cfg["engine"] = available[0] if available else "edge-tts"
        log.warning("Configured engine unavailable, using: %s", cfg["engine"])

    start_debug = "--debug" in sys.argv
    args = [a for a in sys.argv[1:] if not a.startswith("--")]

    if args:
        filepath = args[0]
    else:
        filepath = curses.wrapper(pick_file)
        if not filepath:
            print("No file selected."); sys.exit(0)

    if not os.path.exists(filepath):
        print(f"File not found: {filepath}"); sys.exit(1)

    ext = Path(filepath).suffix.lower()
    print(f"Parsing {Path(filepath).name}…", end="", flush=True)
    parser = _EXT_PARSER.get(ext)
    if parser is None:
        supported = "  ".join(sorted(SUPPORTED_EXTS))
        print(f"\nUnsupported format: {ext}\nSupported: {supported}")
        sys.exit(1)
    try:
        chapters = parser(filepath)
    except ImportError as e:
        print(f"\nMissing dependency: {e}")
        log.exception("parse error")
        sys.exit(1)
    except Exception as e:
        print(f"\nParse error: {e}")
        log.exception("parse error")
        sys.exit(1)

    if not chapters:
        print("\nNo readable chapters found."); sys.exit(1)
    print(f" {len(chapters)} chapters.")
    cfg["last_file"] = filepath
    save_config(cfg)
    log.info("starting TUI: %s  %d chapters  debug=%s", filepath, len(chapters), start_debug)

    def _run(s):
        TUI(s, chapters, filepath, cfg, start_debug=start_debug).run()

    curses.wrapper(_run)

if __name__ == "__main__":
    main()
