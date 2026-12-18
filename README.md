# readaloud

A terminal EPUB/TXT reader with multi-backend neural TTS, built for Linux. A fast curses TUI, natural-sounding voices via online or offline TTS engines, and gapless playback through `mpv` (with `ffplay` as the fallback). Skip by sentence, set a sleep timer, search the whole book, export chapters to mp3, and drive it from your window manager with media keys, `playerctl` or a one-line `--ctl` command.

Follows your terminal colour scheme out of the box. Tiling-friendly — resize the window and the layout reflows.

---

## Showcase

**Reading scenario 1 — both panels visible, single focused reading column**

![Both panels open, single reading column](S1.png)

**Reading scenario 2 — one panel visible, two-column snake layout**

![One panel open, two-column snake flow](S2.png)

**Reading scenario 3 — both panels hidden, three-column snake layout**

![Both panels hidden, three-column snake flow](S3.png)

---

## Features

- **Multi-backend TTS** — online (Edge TTS, Azure TTS) and offline (Kokoro, Piper, F5-TTS) engines; auto-detected at startup
- **mpv playback with ffplay fallback** — mpv is driven over its IPC socket, so pause, seek and speed changes are instant, gapless and pitch-corrected, and the highlight follows the real audio clock; without mpv (or if it fails) readaloud falls back to `ffplay` automatically
- **Sentence skip** — `]` jumps to the next sentence, `[` restarts the current one and then steps back; rapid presses are coalesced
- **Resume where you stopped** — the sentence you were on is remembered per book; `Space` continues from there, `Enter` restarts the chapter
- **Sleep timer** — `T` cycles 15 / 30 / 45 / 60 minutes / end of chapter; the countdown shows in the footer
- **Full-text search** — `/` searches the text of the whole book and plays from the hit; `f` still searches chapter titles
- **Pronunciation lexicon** — a small `lexicon.json` rewrites names and odd words for the TTS engine only; the screen text and the highlight are untouched; `L` (or `readaloud --gen-lexicon book.epub`) scans the open book and generates entries for pinyin names automatically
- **Export** — `E` saves the current chapter as a tagged mp3; `e` in the quotes panel exports your quotes to Markdown
- **Remote control and MPRIS** — `readaloud --ctl toggle` (or media keys / `playerctl` / Waybar via MPRIS) drives a running instance without focusing the terminal; ready-made Hyprland binds below
- **Automatic online fallback** — if Edge TTS or Azure TTS is refused (HTTP 401/403/429) or unreachable, readaloud pauses that engine for about two minutes, switches to Kokoro (or Piper if a model is present), and shows the real reason in the footer; the header marks the fallback engine with `*` (e.g. `[Kokoro*]`)
- **Azure quota warning** — while Azure TTS is active, the footer's top border warns at 80% (red at 95%, "quota reached" at 100%) of your monthly character quota; see [Azure TTS](#azure-tts-online-your-own-key)
- **12 neural voices for Edge TTS and Azure TTS** — US/GB/AU/CA English via Microsoft's neural APIs; 7 Kokoro voices included; Piper uses your own ONNX models; F5-TTS clones any voice from a reference WAV
- **Wide format support** — EPUB, TXT, PDF, DOCX, HTML, RTF, and Markdown; EPUB chapter titles come from the book's real table of contents, other formats are split by headings, page groups or content length
- **Adaptive reading layout** — 3 scenarios auto-selected by panel visibility: single focused column (both panels open), two-column snake (one panel), three-column snake (both panels hidden)
- **Rice-friendly** — `Terminal` theme uses your kitty/terminal colours as-is; 4 additional themes (Dark Navy, Gruvbox, Nord, Solarized Dark) for 256-colour terminals
- **Tiling-friendly** — layout reflows on any resize; works in any window size ≥50×14
- **Exact text highlight** — Edge TTS highlights the spoken word inside a tinted sentence; every other engine (Azure included) highlights the sentence; toggle on/off with `h`
- **Auto-scroll** — reading area follows playback; three modes (off / creep / page), cycle with `z`
- **Progress at a glance** — book bar, chapter bar, elapsed / remaining time and a "time left in book" estimate; click the bars to jump
- **Bookmarks and quotes** — add, browse, jump; stored per-file
- **Text zoom** — `Ctrl+scroll` sends kitty OSC font-size sequences for real terminal zoom
- **Variable speed** — 0.75× to 2.0× in 8 steps; changes apply live to the chapter that is playing (same spot, no re-synthesis, no extra Azure billing)
- **Text alignment** — left, centre, right
- **Remappable keys** — every action can be rebound in `config.json`; `F1` shows the live key reference
- **Debug overlay** — live player state, engine availability, timing, services (control socket / MPRIS), config dump, log path
- **Persistent config** — all settings, active engine, bookmarks, quotes and resume positions saved across sessions

---

## TTS Engines

| Engine | Type | Quality | Notes |
|--------|------|---------|-------|
| **Edge TTS** | Online | ★★★★★ | Microsoft neural voices; no API key; needs internet; word-level highlight |
| **Azure TTS** | Online | ★★★★★ | Azure AI Speech neural voices; needs your own key + region; free tier is 500k chars/month |
| **Kokoro** | Offline | ★★★★☆ | Fast, high-quality CPU inference; best offline choice |
| **Piper** | Offline | ★★★☆☆ | Ultra-lightweight ONNX runtime; drop in `.onnx` model files |
| **F5-TTS** | Offline | ★★★★★ | Flow-matching voice cloner; slow on CPU, GPU recommended |

Engines are auto-detected at startup. Only available engines appear as selectable in the voices panel. The active engine label is always shown in the header tab.

---

## Requirements

### Host system (always required)

| Dependency | Purpose | Install |
|---|---|---|
| Python 3.10+ | Runtime | pre-installed on most distros |
| `ffmpeg` + `ffplay` | Merging chapter audio, pause detection, mp3 export; `ffplay` is the fallback player | `sudo pacman -S ffmpeg` |
| `pipx` | Method 2 install; Edge TTS CLI fallback | `sudo pacman -S python-pipx` |

### Recommended / optional

| Dependency | Purpose | Install |
|---|---|---|
| `mpv` | **Preferred player** — instant seek / pause / speed, real audio clock for the highlight | `sudo pacman -S mpv` |
| `dbus-next` (Python) | MPRIS (media keys, `playerctl`, Waybar) | `pip install dbus-next` in the venv, or `pipx install ".[mpris]"` |
| `playerctl` | Command-line MPRIS client for binds and scripts | `sudo pacman -S playerctl` |

Everything else (Python packages, engine binaries) is handled automatically by `install.sh` inside an isolated venv. No `--break-system-packages` needed. `install.sh` installs `mpv` and `dbus-next` on a best-effort basis; if either fails, readaloud still works (ffplay playback, no MPRIS).

### What the installer handles automatically

| Engine | What gets installed |
|--------|---------------------|
| **Edge TTS** | `edge-tts` package in venv, used as a Python library (word-level highlight); `pipx run edge-tts` is only a CLI fallback |
| **Azure TTS** | Nothing to install — plain HTTPS from the standard library; the installer drops an empty `azure.json` template (chmod 600) in `~/.config/readaloud/` |
| **Kokoro** | native `kokoro` on Python <3.13, otherwise `pykokoro` + `onnxruntime`, plus the spaCy `en_core_web_sm` model, all in the venv; ONNX model weights (~800 MB) downloaded from HuggingFace on first use |
| **Piper** | `piper-tts` in venv; binary symlinked to `~/.local/bin/piper` |
| **F5-TTS** | `f5-tts` in venv (skipped gracefully if torch/CUDA missing); binary symlinked to `~/.local/bin/f5-tts_infer-cli` |

| Format | Parser | What gets installed |
|--------|--------|---------------------|
| EPUB | `ebooklib` | installed as core dependency |
| TXT | built-in | no extra package |
| PDF | `pdfminer.six` | installed by `install.sh` |
| DOCX | `python-docx` | installed by `install.sh` |
| HTML / HTM | built-in `HTMLParser` | no extra package |
| RTF | `striprtf` | installed by `install.sh` |
| MD / Markdown | `markdown2` | installed by `install.sh` |

### What you must provide manually (post-install)

#### Azure TTS (online, your own key)

Azure AI Speech needs a Speech resource of your own — nothing is shipped with readaloud. Put the key and region in `~/.config/readaloud/azure.json` (the installer creates an empty template) or in environment variables (these win over the file). Credentials are never written to `config.json`, the log, or the repo.

```bash
cat > ~/.config/readaloud/azure.json << 'EOF'
{"key": "YOUR_KEY", "region": "eastus", "quota": 500000}
EOF
chmod 600 ~/.config/readaloud/azure.json

# or, instead of the file:
export AZURE_SPEECH_KEY="YOUR_KEY"
export AZURE_SPEECH_REGION="eastus"
```

The region must be the plain id of your resource's region (e.g. `eastus`, `southafricanorth`). Azure shows as available in the voices panel once both values are set.

**Quota warning.** The free (F0) tier allows 500,000 neural characters per month. Azure's REST API cannot report what is left, so readaloud counts every character it sends — including chapters pre-synthesised in the background — in `~/.config/readaloud/azure_usage.json`, and resets the counter when the UTC month changes. While Azure is the active engine, the footer's top border shows:

| Usage | Footer |
|-------|--------|
| below 80% | nothing |
| 80–94% | `⚠ Azure quota 82%: 410,000/500,000 chars this month` |
| 95–99% | same text, in red |
| 100%+ | `✗ Azure quota reached: … — resets 1 Nov (UTC)` |

The counter is local: it cannot see usage from other apps or machines sharing the same key, and the warning is advisory — readaloud keeps trying Azure, and if Azure itself refuses (HTTP 401/403/429) it pauses the engine and falls back to an offline one. Set `"quota"` in `azure.json` (or `AZURE_SPEECH_QUOTA`) to match your tier; `0` turns the warning off (e.g. pay-as-you-go S0). Changing voice or engine clears the preload cache, so chapters are synthesised — and billed — again; changing speed does not, because speed is applied at playback.

#### Offline engines

**Kokoro** works out of the box after `install.sh`, but on first use it downloads ~800 MB of ONNX model weights from HuggingFace into `~/.cache/pykokoro/`. This happens automatically in the background — expect a 30–60 second delay before the first chapter starts playing. Subsequent chapters and sessions are instant.

On **Python 3.13+** the installer uses `pykokoro` (pure-Python ONNX wrapper) instead of the native `kokoro` package. The voices and quality are identical. The `install.sh` handles the correct variant automatically.

**Piper** requires model files — the binary alone is not enough:

```bash
# Download a model — you need BOTH the .onnx and .onnx.json files
wget -P ~/.config/readaloud/models \
  https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium/en_US-lessac-medium.onnx
wget -P ~/.config/readaloud/models \
  https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium/en_US-lessac-medium.onnx.json
```

Any `.onnx` + `.onnx.json` pair in `~/.config/readaloud/models/` is auto-detected and listed in the voices panel.

**F5-TTS** requires a reference voice clip:

```bash
# Place 3–10 seconds of clean, single-speaker audio here
cp your_voice.wav ~/.config/readaloud/voices/ref.wav

# Optional: transcript of the clip (improves synthesis alignment)
echo "Your reference text here." > ~/.config/readaloud/voices/ref.txt
```

GPU (CUDA) is strongly recommended for F5-TTS; CPU generation works but is slow.

---

## Installation

### Method 1 — install.sh (recommended)

Installs everything into an isolated venv at `~/.local/share/readaloud/venv/` and places a launcher at `~/.local/bin/readaloud`. No host Python pollution.

```bash
git clone https://github.com/YareyareSenpai/readaloud.git
cd readaloud
chmod +x install.sh && ./install.sh
```

The script auto-detects your distro (Arch / Debian / Fedora), installs host packages (`ffmpeg`, `python-pipx`) via the appropriate package manager, tries to add `mpv` (best effort), then builds the venv and installs all engines plus `dbus-next` for MPRIS (best effort).

### Method 2 — pipx (single-command, portable)

Installs `readaloud` as a fully isolated pipx app with the core set (Edge TTS + Azure TTS; the offline engines, format parsers and MPRIS are extras):

```bash
pipx install .
```

Install with specific offline engines, format parsers or MPRIS:

```bash
pipx install ".[kokoro]"     # + Kokoro (pykokoro on Python 3.13+)
pipx install ".[piper]"      # + Piper
pipx install ".[f5]"         # + F5-TTS (needs torch)
pipx install ".[formats]"    # + PDF, DOCX, RTF, Markdown parsers
pipx install ".[mpris]"      # + MPRIS (dbus-next) for media keys / playerctl
pipx install ".[all]"        # everything
```

`mpv` is a system package and is not installed by pipx — install it with your package manager.

After installing the Kokoro extra with pipx, fetch the spaCy model once (`install.sh` does this for you):

```bash
"$(pipx environment --value PIPX_LOCAL_VENVS)/readaloud/bin/python" -m spacy download en_core_web_sm
```

### Method 3 — manual (no script)

```bash
cp readaloud.py ~/.local/bin/readaloud
chmod +x ~/.local/bin/readaloud
```

You are responsible for installing all dependencies yourself in this case. See the engine table above.

### PATH

Make sure `~/.local/bin` is in your `PATH` (required for all methods):

```bash
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.zshrc
source ~/.zshrc
```

---

## Verifying the Install

```bash
# Confirm the launcher is reachable
which readaloud

# Confirm audio playback works (mpv preferred, ffplay is the fallback)
which mpv ffplay

# Confirm Piper binary is linked (if using Piper)
which piper

# Run with debug overlay to see engine availability at startup
readaloud --debug somebook.epub
```

In the TUI, press `v` to open the voices panel. Each engine shows either a check mark (available) or `✗` (not detected). Engines greyed with `✗` need either a missing binary, a missing model file, or a missing `ref.wav` — the debug overlay (`?`) will show the exact availability map, the active player (`backend=mpv` or `ffplay`) and the state of the control socket and MPRIS.

To clean up and reinstall from scratch:

```bash
rm -rf ~/.local/share/readaloud
rm -f ~/.local/bin/readaloud ~/.local/bin/piper ~/.local/bin/f5-tts_infer-cli
# Then re-run: ./install.sh
```

---

## Usage

```bash
readaloud                   # open file browser
readaloud book.epub         # EPUB
readaloud chapter.txt       # plain text
readaloud paper.pdf         # PDF
readaloud report.docx       # Word document
readaloud article.html      # HTML
readaloud notes.rtf         # RTF
readaloud README.md         # Markdown
readaloud book.epub --debug # start with debug overlay

readaloud --ctl toggle      # control a running instance (see Remote Control)
readaloud --gen-lexicon book.epub   # build lexicon entries from a book, no TUI (see Pronunciation Lexicon)
```

Reopening a book puts you back on the chapter you left; press `Space` to continue from the sentence you stopped on.

---

## Key Bindings

Press `F1` in the app for this list. Every key can be remapped (see [Remapping keys](#remapping-keys)).

### Playback

| Key | Action |
|-----|--------|
| `Space` | Play / Pause — when stopped, continues from where you left off |
| `Enter` | Play selected chapter from the start |
| `n` / `p` | Next / previous chapter |
| `]` | Skip forward one sentence |
| `[` | Skip back: restart the current sentence, press again to go to the previous one |
| `s` | Cycle speed (0.75× → 0.9 → 1.0 → 1.1 → 1.25 → 1.5 → 1.75 → 2.0×) — applies instantly, even mid-chapter or while paused |
| `T` | Sleep timer: off → 15 → 30 → 45 → 60 min → end of chapter → off |

### Navigation

| Key | Action |
|-----|--------|
| `↑ ↓` | Move chapter list or scroll text (depends on focus) |
| `PgUp / PgDn` | Scroll text by page |
| `Tab` | Cycle focus: chapters → text → right panel |
| `g` | Go to chapter by number |
| `f` | Search chapter titles |
| `/` | Search the text of the whole book (3+ letters, `Enter` plays from the hit) |
| `\` | Toggle chapter nav panel |

### Right Panels

| Key | Action |
|-----|--------|
| `v` | Toggle voices panel |
| `B` | Toggle bookmarks panel |
| `b` | Add bookmark at current chapter |
| `Backspace` | Close right panel (or the debug overlay) |
| `q` | Toggle quotes panel |
| `c` | Save the current sentence as a quote (while playing) |
| `e` (quotes focused) | Export quotes to Markdown |
| `↑ ↓` (panel focused) | Navigate engine list or voice list |
| `Tab` / `→` (voices panel) | Switch from engine section to voice section |
| `Tab` / `←` (voices panel) | Switch from voice section back to engine section |
| `Enter` (engine focused) | Select active engine |
| `Enter` (voice focused) | Select voice and apply immediately |
| `Enter` (bookmarks focused) | Jump to bookmarked chapter |
| `d` (bookmarks / quotes focused) | Delete bookmark / quote |

### Display

| Key | Action |
|-----|--------|
| `a` | Cycle text alignment (left → centre → right) |
| `t` | Cycle theme |
| `h` | Toggle TTS highlight |
| `z` | Toggle auto-scroll (off / creep / page) |
| `Ctrl + scroll ↑` | Zoom in |
| `Ctrl + scroll ↓` | Zoom out |

### Content

| Key | Action |
|-----|--------|
| `E` | Export the current chapter as an mp3 |
| `L` | Generate pronunciation lexicon entries from this book (see [Pronunciation Lexicon](#pronunciation-lexicon)) |

### Other

| Key | Action |
|-----|--------|
| `F1` | Key reference overlay |
| `?` | Toggle debug overlay |
| `Esc` | Quit (asks for confirmation; saves your resume position) |

### Mouse

| Action | Effect |
|--------|--------|
| Click the **Book** bar | Jump to that chapter |
| Wheel over the **Book** bar | Step through chapters |
| Click the **Chapter** bar | Seek inside the chapter (snaps to a sentence) |
| Wheel over text / lists / panels | Scroll |
| `Ctrl` + wheel | Zoom |

### Remapping keys

Add a `"keybinds"` object to `config.json`; only the actions you list change. Values are a single character (`"Q"`, `"?"`) or a special name: `esc`, `enter`, `space`, `tab`, `backspace`, `up`, `down`, `left`, `right`, `pgup`, `pgdn`, `delete`, `home`, `end`, `f1`…`f12`.

```json
"keybinds": { "quit": "q", "panel_quotes": "Q", "skip_fwd": ".", "skip_back": "," }
```

Actions: `play_pause`, `play_chapter`, `next_chapter`, `prev_chapter`, `cycle_speed`, `skip_fwd`, `skip_back`, `sleep_timer`, `toggle_nav`, `goto_chapter`, `search`, `text_search`, `cycle_focus`, `cycle_align`, `cycle_theme`, `toggle_hl`, `toggle_auto`, `panel_voices`, `panel_bmarks`, `panel_quotes`, `close_panel`, `save_quote`, `add_bookmark`, `export`, `export_lexicon`, `help`, `toggle_debug`, `quit`.

---

## Sleep Timer

`T` cycles **off → 15 → 30 → 45 → 60 minutes → end of chapter → off**. The countdown (`☾ 14:32`, or `☾ end of chapter`) appears on the Progress row of the footer.

- A timed sleep **pauses** playback when it expires (it does not quit), so `Space` carries on if you are still awake. If the next chapter is still being synthesised at that moment, it pauses as soon as it starts.
- *End of chapter* lets the current chapter finish, then stops with the next chapter selected and ready for `Space`.
- From outside: `readaloud --ctl sleep 30`, `readaloud --ctl sleep chapter`, `readaloud --ctl sleep off`.

---

## Search

- **`f` — chapter titles.** Type part of a title; `↑ ↓` pick, `Enter` plays that chapter.
- **`/` — the text of the whole book.** Needs 3+ letters, starts at the current chapter and wraps around, shows up to 3 hits per chapter (200 in total) with a snippet. `Enter` jumps to the hit and starts playing from that sentence. `Esc` closes the prompt, `Backspace` edits it.

---

## Pronunciation Lexicon

Names and made-up words are often mispronounced. Create `~/.config/readaloud/lexicon.json`:

```json
{
  "Fang Yuan": "Fong Yoo-en",
  "Gu": "Goo",
  "_comment": "keys starting with an underscore are ignored"
}
```

- Replacements are **whole-word and case-sensitive**, longest key first.
- They are applied to the text sent to the TTS engine only. The text on screen, the highlight, quotes and search all keep using the original words — timing is mapped back to the original offsets.
### Generating entries from a book (`L` / `--gen-lexicon`)

Press `L` in the reader, or run it headless:

```bash
readaloud --gen-lexicon "Reverend Insanity.epub"
```

The whole book is scanned for Chinese (pinyin) names and the entries are **merged into `lexicon.json`**: existing keys and values are never changed, the previous file is saved as `lexicon.json.bak`, and new entries sit under a `_generated from <book>` comment key.

- Names are respelled **syllable by syllable** (`Zhao` → `Jow`, `Qing` → `Ching`), so one entry covers every name built from that syllable. A syllable needs 3+ mid-sentence appearances.
- A syllable that is also a common English word (`Song`, `Pan`, `Sun`, `Long`) is never respelled on its own — only the multi-syllable phrases it appears in (`Song Zi`, `Sun Yao`, 5+ times) get entries, so the plain word keeps its normal pronunciation. A word counts as a name only if at least 97% of its mid-sentence uses are capitalised.
- Capitalised words that are **not** pinyin (invented or Western names) are not guessed; the frequent ones go to `lexicon-review-<book>.txt` for hand-editing.
- Korean romanization is not covered. The respelling table is the `_PY_*` block in `readaloud.py` if a syllable sounds wrong.
- Chapters already in the preload cache keep their old pronunciation; `L` clears the cache when nothing is playing, otherwise change voice/engine afterwards.

- The file is re-read whenever it changes (no restart needed). It affects chapters synthesised *after* the change; audio already in the preload cache is not re-spoken — switch voice/engine (which clears the cache) or wait for the 2-hour cache clean-up.

---

## Export

- **`E`** exports the current chapter as an mp3 to `~/Music/readaloud/<book>/NNNN - <chapter title>.mp3`, tagged with title, album (the book) and track (the chapter number). It reuses the preloaded audio when the chapter is already warm, otherwise it synthesises the chapter first (billed as usual for Azure). The footer toast shows the full path when it is done. If your ffmpeg has no mp3 encoder, the original `.wav` is kept instead.
- **`e`** in the quotes panel writes all quotes of the book to `<book> - quotes.md` in the same folder (blockquotes with the chapter title).
- Change the folder with `"export_dir"` in `config.json` (empty = `~/Music/readaloud`; `~` is expanded).

---

## Remote Control (`--ctl`)

While readaloud is running, another terminal, a Hyprland bind or a script can control it through a Unix socket (`$XDG_RUNTIME_DIR/readaloud.sock`, permissions `0600`, removed on quit; a stale socket left by a crashed run is replaced automatically, a socket owned by another running instance is left alone):

```bash
readaloud --ctl toggle        # play / pause (starts playing from the resume spot when stopped)
readaloud --ctl play          # play or resume
readaloud --ctl pause
readaloud --ctl stop
readaloud --ctl next          # next chapter
readaloud --ctl prev          # previous chapter
readaloud --ctl skip-fwd      # next sentence
readaloud --ctl skip-back     # restart sentence / previous sentence
readaloud --ctl speed-up      # one speed step faster
readaloud --ctl speed-down
readaloud --ctl sleep 30      # 15 | 30 | 45 | 60 | chapter | off
readaloud --ctl export        # export the current chapter as mp3
readaloud --ctl status        # JSON, for bars and scripts
```

`status` prints one line of JSON (positions in seconds at the current speed):

```json
{"state": "playing", "chapter": 24, "chapters": 1413, "title": "Penny-pincher", "file": "book.epub", "position": 112.4, "duration": 417.0, "speed": 1.0, "engine": "edge-tts", "player": "mpv", "sleep": "☾ 14:32"}
```

`readaloud --ctl` exits 0 on success, 1 when no instance is running or the command is unknown, 2 when no command is given.

### Hyprland binds

```ini
# ~/.config/hypr/hyprland.conf   (bindl = also works on the lock screen)
bindl = , XF86AudioPlay,         exec, readaloud --ctl toggle
bindl = , XF86AudioNext,         exec, readaloud --ctl next
bindl = , XF86AudioPrev,         exec, readaloud --ctl prev
bind  = SUPER, bracketright,     exec, readaloud --ctl skip-fwd
bind  = SUPER, bracketleft,      exec, readaloud --ctl skip-back
bind  = SUPER, equal,            exec, readaloud --ctl speed-up
bind  = SUPER, minus,            exec, readaloud --ctl speed-down
bind  = SUPER SHIFT, S,          exec, readaloud --ctl sleep 30
```

A Waybar custom module can show the state with `readaloud --ctl status | jq -r '.title'`.

---

## MPRIS (media keys, playerctl, widgets)

With `dbus-next` installed (`install.sh` does this; with pipx use the `mpris` extra) and a D-Bus session bus (any normal desktop session), readaloud registers `org.mpris.MediaPlayer2.readaloud`. Anything that speaks MPRIS then works with no extra setup:

```bash
playerctl -p readaloud play-pause
playerctl -p readaloud next                  # next chapter
playerctl -p readaloud previous
playerctl -p readaloud status                # Playing / Paused / Stopped
playerctl -p readaloud metadata title        # chapter title (album = book file)
```

Supported: `Play`, `Pause`, `PlayPause`, `Stop`, `Next`, `Previous` (chapters), `Seek` (a forward / backward offset skips one sentence), and the read-only `PlaybackStatus`, `Metadata` (title, album, length), `Position` and `Rate`. Generic media-key daemons, Waybar's `mpris` module (`"player": "readaloud"`) and lock-screen widgets pick it up automatically.

MPRIS is optional and never gets in the way: with no `dbus-next`, no session bus, or when another readaloud already owns the name, it just stays off. The reason is shown on the `Services` row of the debug overlay (`?`). Disable it explicitly with `READALOUD_MPRIS=0`.

---

## Voices Panel

The voices panel (`v`) has two sub-sections navigated with `Tab` or arrow keys:

**Engine section** — lists all five TTS backends with availability status:
- `✓` marks the currently active engine
- `○` = online engine, `◉` = offline engine
- `✗` suffix = engine not detected / unavailable
- Press `Enter` to switch to the highlighted engine

**Voice section** — lists voices for whichever engine is highlighted in the engine section (even before committing to it, so you can browse):
- `✓` marks the current voice for the active engine
- ♀ / ♂ gender indicators where applicable
- Press `Enter` to activate both the engine and the highlighted voice simultaneously

Switching engine or voice while audio is playing restarts playback from the current chapter with the new settings.

---

## Themes

| Theme | Description |
|-------|-------------|
| `Terminal` | Uses your terminal/kitty colours — default, follows your rice |
| `Dark Navy` | Deep blue-grey |
| `Gruvbox` | Warm retro palette |
| `Nord` | Arctic blue-grey |
| `Solarized Dark` | Ethan Schoonover's classic |

Cycle with `t`. 256-colour terminals get full palette control; 8-colour terminals fall back to Terminal theme.

The four non-Terminal themes paint the whole window with their background colour (no see-through gaps); `Terminal` leaves the background untouched so transparency and wallpapers still show.

---

## Available Voices

### Edge TTS (online)

| Name | Region | Gender |
|------|--------|--------|
| Aria | US | ♀ |
| Jenny | US | ♀ |
| Michelle | US | ♀ |
| Guy | US | ♂ |
| Davis | US | ♂ |
| Sonia | GB | ♀ |
| Maisie | GB | ♀ |
| Ryan | GB | ♂ |
| Natasha | AU | ♀ |
| William | AU | ♂ |
| Clara | CA | ♀ |
| Liam | CA | ♂ |

### Kokoro (offline)

The 7 voices below are the curated default set shown in the voices panel. The full `pykokoro` library ships 54 voices — additional voices (e.g. `af_sarah`, `am_echo`, `bm_daniel`, multilingual) can be used by editing `KOKORO_VOICES` in `readaloud.py`.

| Name | Region | Gender |
|------|--------|--------|
| af_heart | US | ♀ |
| af_bella | US | ♀ |
| af_nicole | US | ♀ |
| am_adam | US | ♂ |
| am_michael | US | ♂ |
| bf_emma | GB | ♀ |
| bm_george | GB | ♂ |

### Piper (offline)

Voices are loaded automatically from any `.onnx` files in `~/.config/readaloud/models/`. The filename stem (e.g. `en_US-lessac-medium`) becomes the voice label. Download models from [rhasspy/piper-voices](https://huggingface.co/rhasspy/piper-voices) on Hugging Face.

### F5-TTS (offline)

One voice per reference clip: every `*.wav` in `~/.config/readaloud/voices/` is listed (`ref.wav` shows as `ref`, `ref_ryan.wav` as `ryan`), with an optional matching `.txt` transcript. Provide 3–10 seconds of clean, single-speaker audio for best results.

---

## Layout

```
  📜 readaloud  ─  book.epub                                     [·] ◀▶  Terminal  24/1413
                ╭────────────────────────────────────────────────────────────────────╮
────────────────╯ ▶ PLAYING │ [Edge TTS] Jenny │ Speed 1.00× │ Align Left │ Z1/7 · PAGE↓ · HL · S1 ╰────────────
 CHAPTERS        │  ╭──────────── Chapter 24: Penny-pincher ─────────────╮  │ ENGINES & VOICES
  22. Ch 19      │  │                                                     │  │  ✓○ Edge TTS
  23. Ch 20      │  │  "Melissa, this isn't a waste of salary..."         │  │   ◉ Kokoro
 ›24. Ch 24      │  │                                                     │  │   ◉ Piper  ✗
  25. Ch 25      │  │  He coughed lightly twice…                          │  │ ── VOICES ──
  ...            │  ╰─────────────────────────────────────────────────────╯  │  ✓♀ Jenny
──────────────────────────────────────────────────────────────────────────────────────────────
Book         : [████░░░░░░░░░░░░░░░░] 24/1413   ╭─[Space] play / pause  [F1] all keys ─ … ─╮  ╭─────────╮
Progress     : ≈ 380h 27m left in book  ☾ 14:32 │ [n/p] next / prev     [/] search text    │  │ ? debug │
Chapter      : [██████░░░░░░░░░░░░░░]           │ [ [ / ] ] skip        [T] sleep timer    │  ├─────────┤
Time Elapsed : 8:11 / 11:37  −3:26              ╰──────────────────────────────────────────╯  │ [ ESC ] │
                                                                                          ╰─────────╯
```

- **Header tab** — the state pill, engine + voice, speed, alignment and the display toggles (Z = zoom level, auto-scroll mode, `HL`, `S1`–`S3` = reading scenario) sit in a centred tab on rows 1–2, whatever the layout. On narrow terminals the toggles go first, then alignment, speed, the voice name and the engine, so the state is always visible. Row 2 doubles as the rule above the chapter list, the reading window and the panels.
- **Footer** — four labelled rows on the left: *Book* (chapter position), *Progress* (time left in the book + the sleep timer), *Chapter* and *Time Elapsed* (this chapter, elapsed / total / remaining). Below 100 columns the labels shorten to *Book / Left / Chapter / Time*. While a chapter is synthesising the lower rows show a loading bar; errors, fallback notices and short messages ("Quote saved", the export path, "Resume: chapter …") use the last row. The key box fills the remaining width, always leaving room for the progress block.

---

## Configuration

Stored at `~/.config/readaloud/config.json`. Edited automatically on every settings change.

```json
{
  "voice_index": 1,
  "speed_index": 2,
  "theme": "terminal",
  "align": "center",
  "zoom": 0,
  "engine": "edge-tts",
  "player": "auto",
  "export_dir": "",
  "keybinds": {},
  "last_file": "/home/user/books/lotm.epub",
  "bookmarks": {
    "Lord of the Mysteries (Complete).epub": [
      { "chapter": 9, "note": "" }
    ]
  },
  "quotes": {},
  "resume": {
    "Lord of the Mysteries (Complete).epub": { "chapter": 23, "pos": 18234 }
  }
}
```

| Key | Meaning |
|-----|---------|
| `engine` | `"edge-tts"`, `"azure"`, `"kokoro"`, `"piper"` or `"f5-tts"` |
| `player` | `"auto"` (mpv if installed, else ffplay), `"mpv"` or `"ffplay"` |
| `export_dir` | Folder for mp3 / quote exports; empty = `~/Music/readaloud` |
| `keybinds` | Per-action key overrides ([Remapping keys](#remapping-keys)) |
| `resume` | Per book: chapter and the character offset of the sentence you stopped on. Saved every ~15 s while playing and on quit; cleared when you finish the last chapter |

Environment variables: `READALOUD_PLAYER=mpv|ffplay|auto` (overrides `player`), `READALOUD_MPV_ARGS` (extra mpv flags, e.g. `--audio-device=pipewire/alsa_output...`), `READALOUD_MPRIS=0` (disable MPRIS), `READALOUD_EDGE_PATCH` (see Troubleshooting).

Other files in `~/.config/readaloud/`: `lexicon.json` (pronunciations; `lexicon.json.bak` and `lexicon-review-<book>.txt` come from the generator), `azure.json` / `azure_usage.json` (Azure), `models/` (Piper), `voices/` (F5), `cache/` (preloaded chapters), `debug.log`.

Azure credentials and quota live in `azure.json` (see [Azure TTS](#azure-tts-online-your-own-key)); the monthly character counter is `azure_usage.json`. Neither is part of `config.json`.

Debug logs: `~/.config/readaloud/debug.log`

---

## How It Works

1. **Parsing** — Format is detected by file extension and routed through `_EXT_PARSER`: `ebooklib` for EPUB (spine order, HTML-stripped, chapter titles taken from the book's table of contents with a first-line fallback); `pdfminer.six` for PDF (grouped by ~10 pages); `python-docx` for DOCX (split on Heading styles); built-in `HTMLParser` for HTML/HTM; `striprtf` for RTF; `markdown2` + HTML stripper for Markdown; plain text split by heading patterns or blank lines for TXT.
2. **Engine scan** — at startup, `SystemScanner` checks for binary commands (`piper`, `f5-tts_infer-cli`, `ffmpeg`, `ffplay`) and Python imports (`kokoro`, `piper`, `f5_tts`, `edge_tts`) to build an availability map. Azure counts as available once a key and region are configured. Unavailable engines are shown greyed out in the voices panel.
3. **One coordinate system** — every chapter is cut into sentences once, as `(start, end)` spans of the *original* text. TTS chunks (≤4500 chars, whole sentences), the highlight, sentence skipping, quotes, search and resume all use those same offsets, so nothing drifts.
4. **TTS** — each chunk is synthesised by the active backend (after the pronunciation lexicon has been applied to the spoken text): Edge TTS streams MP3 through the `edge_tts` library with word-boundary events (`pipx run edge-tts` is only a CLI fallback); Azure TTS posts SSML to the Speech REST endpoint and receives MP3; Kokoro uses `pykokoro` (Python 3.13+) or native `kokoro` (<3.13) with a cached ONNX session; Piper pipes stdin to its binary with an ONNX model; F5-TTS calls `f5-tts_infer-cli` with `ref.wav`. The chunks are then merged by `ffmpeg` into **one seekable audio file per chapter**.
5. **Timing** — Edge TTS gives real word events, so both word and sentence start times are exact. For every other engine the real chunk duration is spread over its sentences by length and each boundary is snapped to the nearest real pause found with ffmpeg's `silencedetect`.
6. **Playback** — `mpv` plays the chapter file and is driven over its JSON IPC socket: seek, pause and speed are commands (speed is pitch-corrected), and `time-pos` is the real audio clock that drives the highlight. Without mpv, `ffplay` plays the same file; since ffplay has no control channel, seek and speed respawn it at the new position, pause uses `SIGSTOP`/`SIGCONT`, and the position is a wall-clock estimate. Speed is never baked into the audio, so changing it costs nothing and reuses the cache.
7. **Highlight** — Edge TTS highlights the spoken word inside a tinted sentence; all other engines highlight the sentence being spoken. The wrapped-text map lets the highlight paint the exact characters, not whole lines.
8. **Control** — a background thread serves the Unix socket (`--ctl`) and, if `dbus-next` is available, an MPRIS service. Both only queue commands; the TUI's main loop executes them, because curses is not thread-safe.

---

## Troubleshooting

**Edge TTS: `HTTP 403 — refused by Microsoft`**

Since 10 Oct 2026 `edge-tts` 7.2.8 gets `403` on the WebSocket handshake for everyone, because Microsoft moved the service from `speech.platform.bing.com` to `api.msedgeservices.com` ([rany2/edge-tts#490](https://github.com/rany2/edge-tts/issues/490)). It is not your IP, clock, or a readaloud bug.

readaloud ships a **temporary runtime workaround**: before the first Edge request it points the installed `edge_tts` library at the new endpoint and Chromium version, in memory only (nothing in the venv is modified). It only applies to `edge-tts` ≤ 7.2.8 — once you upgrade to a release newer than that (the upstream fix) it switches itself off.

The workaround mirrors the upstream PR ([rany2/edge-tts#491](https://github.com/rany2/edge-tts/pull/491)) exactly: it only swaps the WebSocket URL to the new endpoint. The legacy client token (sent as `Ocp-Apim-Subscription-Key`), the legacy `Sec-MS-GEC` / `Sec-MS-GEC-Version` and the legacy headers are kept, because the PR confirms the new endpoint still accepts them.

**`HTTP 429 — rate limited by Microsoft`** is a different failure: the new endpoint is reachable but is throttling you. readaloud retries once after a short backoff, then pauses Edge for ~2 minutes and falls back to Kokoro; online preloads run one chapter at a time to keep the request count low.

```bash
READALOUD_EDGE_PATCH=0     readaloud book.epub   # disable the workaround
READALOUD_EDGE_PATCH=force readaloud book.epub   # apply it regardless of version
~/.local/share/readaloud/venv/bin/pip install -U edge-tts   # pick up the permanent fix when released
```

If Edge still fails, readaloud pauses it for ~2 minutes and falls back to Kokoro (or Piper) automatically; the header marks the fallback with `*`. The footer shows the real reason, and `~/.config/readaloud/debug.log` has the full traceback. If the same 403 appears on a plain `edge-tts` CLI run *and* the workaround is disabled, it is the upstream breakage above.

**Azure TTS shows ✗ or fails**

- `✗` in the voices panel means no key/region was found — check `~/.config/readaloud/azure.json` or `AZURE_SPEECH_KEY` / `AZURE_SPEECH_REGION`. The region must be a plain id such as `eastus`.
- `HTTP 401` — wrong key, or the key does not belong to that region. `HTTP 403` — quota exhausted or resource disabled. `HTTP 429` — rate limited. Each pauses Azure for ~2 minutes and falls back to an offline engine; the footer shows the reason.
- Footer quota warning looks wrong — the counter is local. Compare with the Azure portal and edit `~/.config/readaloud/azure_usage.json` (`{"month": "2026-10", "chars": 123456}`), or delete it to start from 0.

**Header or debug overlay says `backend=ffplay` / "mpv failed … — using ffplay"**

mpv is missing or could not start. Install it (`sudo pacman -S mpv`) and check `mpv --version`. If mpv starts but plays nothing, pick the right output with `READALOUD_MPV_ARGS="--audio-device=…"` (list devices with `mpv --audio-device=help`). ffplay works but its position is only an estimate and seeks/speed changes respawn the process, so the highlight can lag slightly.

**`readaloud --ctl …` says "readaloud is not running"**

The socket is `$XDG_RUNTIME_DIR/readaloud.sock` (falling back to the system temp dir). The `--ctl` call and the running instance must see the same `XDG_RUNTIME_DIR` — a bind started from a different session environment will not find it. The debug overlay (`?`) shows the path on the `Services` row; if it says `ctl=off (owned by another instance)`, an older readaloud is still running.

**`playerctl` does not list readaloud / MPRIS is off**

Open the debug overlay (`?`) and read the `mpris=` reason: `dbus-next not installed` (`~/.local/share/readaloud/venv/bin/pip install dbus-next`), `no D-Bus session bus` (start readaloud from a normal desktop session, or under `dbus-run-session`), `owned by another instance` or `disabled` (`READALOUD_MPRIS=0`).

**Export wrote a `.wav` instead of an `.mp3`**

Your ffmpeg has no MP3 encoder (`libmp3lame`). Install the full ffmpeg package.

**`could not merge audio` in the footer**

`ffmpeg` is missing or failed; chapter chunks are merged with it. Check `which ffmpeg` and `~/.config/readaloud/debug.log`.

**SSL error from edge-tts**
```bash
SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt readaloud book.epub
```

**No audio / ffplay not found**
```bash
sudo pacman -S ffmpeg mpv
```

**ebooklib import error**
```bash
# If using install.sh:
~/.local/share/readaloud/venv/bin/pip install ebooklib
# If using pipx: pipx inject readaloud ebooklib
```

**Kokoro not detected**

On Python <3.13:
```bash
~/.local/share/readaloud/venv/bin/pip install "kokoro>=0.9.4" soundfile onnxruntime
```
On Python 3.13+:
```bash
~/.local/share/readaloud/venv/bin/pip install pykokoro
~/.local/share/readaloud/venv/bin/python -m spacy download en_core_web_sm
```

**Kokoro detected but synthesis fails (spaCy model missing)**
```bash
~/.local/share/readaloud/venv/bin/python -m spacy download en_core_web_sm
```

**Kokoro first run is very slow (30–60 s delay)**

Expected — it is downloading ~800 MB of ONNX model weights from HuggingFace on first use. Subsequent runs are instant. Check `~/.config/readaloud/debug.log` to watch progress.

**Piper model not found**
```
Piper requires .onnx model files in ~/.config/readaloud/models/
```
Download from [rhasspy/piper-voices](https://huggingface.co/rhasspy/piper-voices).

**F5-TTS: ref.wav not found**
```bash
cp your_voice_sample.wav ~/.config/readaloud/voices/ref.wav
```

**No chapters found in EPUB**
Some EPUBs have non-standard spine structures. Check `~/.config/readaloud/debug.log`. As a fallback, convert to TXT with Calibre:
```bash
ebook-convert book.epub book.txt
```

---

## Chapter Preloading

readaloud pre-synthesises the next 2 chapters in background threads while the current one plays, so pressing `n` starts audio immediately with no loading delay. Pre-warmed chapters are marked with `⚡` in the chapter nav. The cache lives at `~/.config/readaloud/cache/` and is keyed by chapter, engine, and voice — it invalidates automatically when any of those change. Each entry is one merged audio file plus a `meta.json` with the sentence/word timing tables (stored at 1.0×). Speed is not part of the key (it is applied at playback), so changing it reuses the cache. Entries older than 2 hours are cleaned up on startup. Pre-synthesis counts toward the Azure quota like any other request, and `E` (export) reuses a warm entry instead of synthesising again.

---

## Support

If readaloud is useful to you, consider buying me a coffee — it keeps the project going.

[![Ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/kamquat)

---

## License

MIT
