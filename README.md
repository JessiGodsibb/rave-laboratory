# Rave Laboratory

A dance game that plays the songs in your [Project OutFox](https://projectoutfox.com/) (StepMania) `Songs`
folder, written in Python. Windows, macOS and Linux.

**Status: early, not finished, looking for testers.** It has been played on one machine with one
StepManiaX pad. If you have a different pad, mat, adapter or OS, please try it and
[open an issue](https://github.com/LinuxJessi/rave-laboratory/issues) with what happened, good or bad.
Suggestions are welcome there too.

## Why

1. **Play closer to DDR World.** Arcade timing windows, the DDR A20/World money score, freeze grace, one read speed
   for every song, and per-song sync correction. OutFox's defaults are more forgiving; this is meant to feel like the
   arcade.
2. **Learn faster, with AI if you want it.** An optional coach reads your run (timing per rhythm, per panel, where the
   misses were) and gives three tips. Lab mode charts your own songs and music videos with an assistant. Both run
   through Claude Code (your Claude plan), the Claude API, or a local Ollama model. Nothing is sent unless you turn it on.
3. **Find songs and judge difficulty before you play.** Search from the pad, folders for favorites, most played and
   recently played, and a song panel with foot rating, Sensory score, groove radar, BPM and length for every chart.

## What it does

**Play feel**
- One read speed for every song. The multiplier is worked out from each song's dominant BPM, not its highest, so a
  BPM spike or a slowdown gimmick does not change how the rest of the song scrolls. Constant and fixed-multiplier
  modes are there too.
- The playfield matches DDR World, measured from footage: step zone 16% down the screen, arrows an eighth of the
  screen high, judgment just under the step zone with the combo count mid-lane, and DDR's 1x (one beat of scroll =
  100 px on a 720-line screen), so a read speed here is the same number as DDR World's SPEED.
- Speed changes scroll as charted, like the cabinet. As in DDR World, a red line with raised markers scrolls in
  where the arrows speed up and a blue one with lowered markers where they slow down (only for changes that last
  a beat or more; quick stutters are unmarked, as on the cabinet), and the BPM and SPEED
  readouts follow every change. A per-player practice option, Speed > Half/double BPM sections > *steady*, scrolls
  parts charted at half or double the main BPM at the normal speed instead.
- Each hit flashes the step zone like DDR World: the arrow lights up in the judgment's colour with a burst of
  glints for about 110 ms, and the judgment appears at full size at once.
- Freeze arrows pin to the receptor once you hit the head and survive a brief lift (500 ms grace, for pads whose sensors drop a resting foot) and sensor flicker
  (a release-and-press within 30 ms counts as held). Failed freezes scroll away from where they failed.
- Warps, negative stops, negative BPMs, delays and DWI 24th notes are read correctly, so charts stay with the music
  to the end.
- Each song's chart is checked against its audio and, if it is out of sync, shifted at play time. Simfiles are never
  edited, so OutFox is unaffected.
- Arrow timing and judge timing are separate offsets, so the arrows can be placed where they look right and the
  judging where it feels right.

**Frame rate**
- 100 fps at 1080p and 1440p on a 100 Hz display with VSync, measured with `--bench`, which prints frame pacing.
- Video backgrounds decode in a separate ffmpeg process at half size, paced to the song clock, so the game thread
  only draws. Audio analysis (sync check, waveform) also runs in separate processes; the music never stutters.
- Render resolution (720 to 1440), VSync on or off, and an FPS cap are settings.

**Training aids** (F1 > Training, saved per player)
- A waveform strip beside the arrows, scrolling with them: bar width is loudness, colour is pitch, with tabs showing
  the current BPM, the sounding note and the song's key.
- A step timing meter at the bottom of the screen: a tick for every step, early to the left, late to the right, and
  a running average in milliseconds.
- Measure lines with measure numbers, 8th-note lines, receptors and arrows that flash on the beat, and a green step
  cue: a receptor glows green during the last beat before its next arrow, and the arrow sweeps green over its last
  half beat, brightest when it should be stepped.
- Every run is logged to `data/profiles/<player>/runs/` with the offset of every step and every press and release,
  and the results screen shows a timing histogram, median, mean, spread, FAST/SLOW counts and an offset suggestion.
- Song length is measured from the audio (with an ffmpeg fallback when the tags are wrong) and shown in the song
  panel with BPM range, steps, jumps and freezes; a progress bar runs along the bottom during play.

**Loading**
- The song index is cached. Only songs whose files changed are read again, so after the first start the list is up
  in seconds for 2,000+ songs. Indexing runs in the background while the menu is usable, and banners and backgrounds
  load off the main thread.

**Who's playing?**
- The first screen is a row of player cards with plays, songs, AA count and last played, plus New player (name typed
  from the pad), Lab mode, Set up pad and Quit. Every OutFox local profile is imported as a card the first time, and
  again whenever OutFox has been played since.

## Screenshots

| | |
|---|---|
| ![Song select](docs/screenshots/02-song-select.png) Song select: ladder, radar, BPM, your best | ![Gameplay](docs/screenshots/03-gameplay-pink-pony-club.png) Play: waveform strip, measure lines, video background |
| ![Results](docs/screenshots/06-results.png) Results: judgments and a timing histogram | ![Lab mode](docs/screenshots/07-lab-mode.png) Lab mode: chart your own song with the assistant |
| ![Design mode](docs/screenshots/08-design-mode.png) F1 Design Mode: every setting, live, mid-song | ![Set up pad](docs/screenshots/09-set-up-pad.png) Set up pad: step on each panel |
| ![Who's playing](docs/screenshots/01-whos-playing.png) Who's playing?: player cards, Lab mode, pad setup | ![Gameplay](docs/screenshots/04-gameplay-super-heroine.png) Play: timing meter, beat flashes, measure numbers |

## Install and run

Download the package for your system from [Releases](https://github.com/LinuxJessi/rave-laboratory/releases).
Each one includes its own Python, so nothing else is installed.

1. Unzip it.
2. Move the `Rave Laboratory` folder into your Project OutFox folder, next to `Songs`. (Anywhere else works too; see
   *Where are my songs* below.)
3. Double-click:
   - Windows: `Rave Laboratory.exe`
   - macOS: `Rave Laboratory.app`. The first time, right-click it and choose Open.
   - Linux: `Rave Laboratory.sh`. If your file manager asks, choose Run.

The first start indexes every chart, about a minute per 2,000 songs. After that it is cached.

**From source** with your own Python 3.10 or newer:

```bash
python -m pip install -r requirements.txt
python ravelab.py
```

### Where are my songs

The game picks its song folder in this order:

1. A `Songs` folder next to the game (`Rave Laboratory/Songs`), if it has songs in it. The game then uses it instead
   of OutFox's library. Songs go in as `Songs/<Group>/<Song>/`, each with an `.sm` or `.ssc` (a song folder put straight into `Songs/` is
   listed under *My Songs*), and Lab imports go to
   `Songs/Rave Lab/`. Delete or rename the folder to go back to OutFox's own `Songs`.
2. Your OutFox install: the folders above the game's own, then Steam libraries and the usual install locations.
3. With no OutFox at all, the game creates that `Songs` folder for you, and Lab mode still works.

If it says "No songs found", point it at your OutFox folder once:

```bash
python ravelab.py --outfox "D:/Games/Project OutFox"
```

With the packaged version, run that as `runtime\python.exe ravelab.py --outfox ...` (Windows) or
`runtime/bin/python3 ravelab.py --outfox ...` (macOS, Linux). `--paths` prints what it found.

## Controls

The first screen is **Who's playing?**. Pick a player, then the song list.

| | Pad | Keyboard |
|---|---|---|
| Move through songs and folders | Left / Right (hold to scroll) | Left / Right; PgUp / PgDn jumps a folder |
| Change difficulty | Up / Down | Up / Down |
| Open a folder or start a song | Start, or Left + Right together | Enter |
| Favorite | Hold Start (or Left + Right) on a song | F |
| Back, close folder, switch player | Back, or Up + Down together | Esc |
| Quit a song | Stand on Up + Down for 2 s, or hold Back | Hold Esc for 1 s |
| Search | "Search songs" at the top of the list | Space twice, or `/` |
| Sort by group, level or title | | Tab |
| Settings, feedback note | | F1, F2 |

Pads with only four panels use the chords: Left + Right together is Start, Up + Down together is Back.

## Dance pads

Plug in the pad before or after starting. It is recognised in this order: bindings you saved in the game, your
OutFox `Keymaps.ini`, a table of known pads (StepManiaX, L-TEK, PlayStation and Xbox mats and adapters), then a
guess from what the pad reports. If none of that works, **Set up pad** opens by itself: step on Up, Down, Left,
Right, then optionally Start and Back. Open it any time from Who's playing? > Set up pad, or press P there.
Keyboard arrows and numpad 4 / 2 / 8 / 6 always work. Details: [docs/PADS.md](docs/PADS.md).

Only the StepManiaX stage has been tested. Reports from other pads are the most useful thing you can send.

## Timing

Two machine-wide settings correct your hardware's latency, both under F1 > Timing:

- **Judge offset**: when steps are judged. Play a song you know; the results screen suggests a value. Press O to apply it.
- **Arrow timing**: when arrows reach the receptors. Change it only if the arrows look off while the judging feels right.

They apply to every player on purpose: they correct the machine, not the person.

## Settings

Press **F1** on any screen, including mid-song. Up / Down picks a setting, Left / Right changes it, Backspace resets,
Tab changes section. Settings marked *player* (speed, life gauge, training aids, look) are saved with the current
player; the rest are per machine in `data/settings.json`, which can also be edited by hand while the game runs.

Training aids worth trying: measure lines, 8th-note lines, the step timing meter, receptor and arrow flashes on the
beat, and the waveform strip (loudness, pitch and key alongside the arrows).

## Players and OutFox scores

Each player has their own scores, favorites, history and settings. On first start, and whenever OutFox has been
played since, every OutFox local profile is imported: best scores become DDR money scores, play counts and favorites
come along. OutFox's files are only read, never written. Press I on Who's playing? to import again.

## AI coach and Lab mode (optional)

Both are off unless you turn them on under F1 > Coach and F1 > Lab. Providers:

- **Claude Code**: uses your Claude subscription. Install Claude Code, run `claude` once and sign in. If it gets
  signed out, the Lab answers with Ollama (or the built-in generator) instead and shows a **Sign in to Claude Code**
  button, which opens Claude Code in a new window: type `/login` there, sign in, close it, and ask again.
- **Claude API**: set the `ANTHROPIC_API_KEY` environment variable and `pip install anthropic`.
- **Ollama**: run Ollama locally; the first installed chat model is used. Small local models (qwen3:8b) get a
  short prompt with only plain-word changes ("more holds", "avoid crossovers"), and the Lab reads your own message
  too: what you ask for there wins over the model's own extras, whole-chart feedback is applied to the whole chart,
  and the levels you name are the levels you get.

Whichever assistant answers, the chart stays at its level: a Basic 5 keeps a level 5 step rate, off-beats and jumps,
and the chat log says when something was held back and when a chart's step rate plays like another level.

The coach: on the results screen press Up (or C) for three tips based on your run's numbers.

Lab mode (Who's playing? > Lab mode): drop a song or music video on the window. The game copies it to
`Songs/Rave Lab/` (a video keeps its picture as the background; trim any intro first so it starts with the music), finds the BPM and beat grid, and the assistant makes a first chart. Then ask for changes in the
chat, or edit with the mouse: click to place an arrow, drag down for a freeze, right-click to delete, double-click to
change type. Press P to playtest from the cursor. Saved charts appear in the song list and in OutFox.

The Generate button (and the assistant's "generate") works without any AI provider:

- **Where steps go**: the step placement model from Dance Dance Convolution scores every 16th note, and weights
  fitted on 915 official DDR songs combine that with the beat and loudness. On songs it wasn't fitted on, it
  matches the real chart's steps better than the first version at every level (F1 0.731 vs 0.673).
- **Which arrows**: the first time Lab mode opens it reads the official charts in your own Songs folder (groups named
  DDR... or Dance Dance Revolution..., about 20 seconds in the background) and picks arrows the way those charts
  move at each level. The counts stay in `data/lab-patterns.npz`. Without official charts it uses every pad chart
  you have; without any it falls back to built-in weights.
- **Density, jumps, freezes, jacks, repeats** follow the medians of official charts at each level. Off-beats
  (blue arrows), 16ths, jumps, freezes and jacks are shares of the steps that the generator holds to, so "more blue
  notes" or "fewer jacks" gets exactly that.
- **Variety**: when the music repeats, the rhythm comes back but the arrows mostly don't (official charts rarely
  repeat a whole measure of arrows; `motif_repeat` sets how often they do), and the arrows avoid long
  back-and-forth on two panels, overused panels and patterns used a moment ago (`variety` 0-1). The side panel
  shows how often the open chart's measures repeat each other's arrows and its jacks, next to official charts.
- **Building difficulties from each other**: ask the assistant to build a harder chart on an easier one (it keeps
  every step and adds more) or an easier one from a harder one (it keeps the steps that level would have), so
  motifs carry across difficulties. It can also make a section move like measures you point at.
- **Learning from you**: F (fill in my style) and the assistant's fill_from copy what you recorded to where that
  music comes back and make new measures with your rhythm style and arrow habits.
- **The chat assistant** gets the same level targets with every message (steps per measure at your song's tempo,
  jumps, freezes, jacks) plus three 4-measure excerpts from official charts in your library at that level and a
  similar tempo, as style references. They go to whichever AI provider you use, along with the rest of the chart.

`python labtrain.py` checks all of this against the official charts in your own library and refits it (see the top
of labtrain.py).

In the editor:

- **Lyrics**: each song's timed lyrics are shown on the beat ruler and given to the assistant, so it can place steps
  on words and chants. They come from an `.lrc` file in the song folder, lyrics in the song file, or
  [LRCLIB](https://lrclib.net) (sends only artist, title and length; kept as `lyrics.lrc`, which you can edit).
  F1 > Lab > Timed lyrics turns the lookup off.
- **Held notes** (green bars on the ruler) are where freezes fit; the generator uses them too.
- **Music layers** (optional): with PyTorch and [Demucs](https://github.com/facebookresearch/demucs) installed
  (`pip install torch torchaudio demucs`, about 3 GB, not in the packages), the Lab splits each song into vocals,
  drums, bass and other instruments, so note and held-note detection knows which layer an onset comes from. Without
  them it uses a pitched/struck split instead, which cannot tell a voice from a violin.
- **Record (R)**: after a count-in the song plays and every step on the pad becomes an arrow; hold a panel for a
  freeze. **F** then keeps what you stepped, copies it to every place that part of the song comes back and fills the
  empty measures in the same style (Shift+F refills every measure you didn't record).
- **Shift+click** selects from the cursor to the click (on the beat ruler: whole measures). **Ctrl+Shift+V** pastes
  the copied arrows at every repeat of where they came from: the same lyric line sung again, or measures that sound
  alike.
- **Patterns**: the side panel counts stairs, candles, crossovers, jacks and freeze taps, and red marks show arrows
  official charts avoid at that level (doublesteps; crossovers below 8), from DDR charting guides.
- Space stops where the music is (Shift+Space goes back); quitting a playtest puts the cursor where you stopped.
- The assistant also reads your F2 notes for the song and your last playtest of it, measure by measure.

Timing, and why it stays on the music:

- The beat grid comes from a detector checked against 233 official DDR songs (`python labtrain.py grid`): the
  whole grid (beat, off-beat and downbeat) is right on 77% of them, half-beat mistakes are down to 3%. When it is
  wrong, the side panel's **grid ±½ beat** and **bar < >** buttons move the grid while arrows you recorded stay on
  the music.
- The rhythm the generator and the assistant read is re-read every time the BPM, offset or a grid break changes
  (it takes a few hundredths of a second from a cache in `data/lab-cache`), so a chart can no longer be generated on
  a grid that belongs to another offset.
- **Chart vs music** in the side panel measures the chart's beats against the audio's onsets, like the song list's
  auto-sync does. "Align chart to music" applies exactly that measurement. The assistant gets the same line
  (GRID CHECK), your usual timing from your other runs (PLAYER TIMING), and may only move the grid by whole
  fractions of a beat you asked for or by the measured amount; it cannot set an offset in milliseconds.
- **Grid breaks**: songs whose beat grid moves part-way (a mashup, an edited gap) get a hint in the side panel and
  in the assistant's GRID CHECK. "Grid break at cursor" (or the assistant's split_grid) puts a STOP or WARP in the
  chart there, so the arrows after it stay on the beat.
- Audio pulled out of a video is restamped to start at 0 (older imports are fixed when the project opens), because
  pygame seeks such files 42 ms early when playing from the middle of the song.
- A Lab song plays with the same timing from the song list and from the editor.

## Command line

| Switch | Effect |
|---|---|
| `--windowed` | Window instead of fullscreen |
| `--selftest` | No window: index the songs, print what was found, quit. Include this output in bug reports. |
| `--paths` | Print the folders in use |
| `--outfox PATH` | Use this OutFox folder |

Packaged version: `Rave Laboratory (console).bat --selftest` (Windows), `./Rave\ Laboratory.command --selftest`
(macOS), `./Rave\ Laboratory.sh --selftest` (Linux).

## Files

```
ravelab.py and *.py       the game; edit them and the changes run next launch
runtime/                  the bundled Python (packaged version only)
data/                     made on first run: settings, players, caches, design-notes.jsonl (F2), crash.log
docs/                     PADS.md, BUILDING.md
data-static/              DDR groove radar table, from the Project STARLiGHT theme; Lab step placement weights
                          (ddc_placement.npz from ddc_onset, MIT; lab_placement.json from labtrain.py)
```

Delete `data/library-cache.json` to re-index; delete `data/` to reset everything.

## Building

`python build_release.py` builds every package from any OS. `build_frozen.py` is an alternative single-executable
build kept for comparison. Both are described in [docs/BUILDING.md](docs/BUILDING.md).

## Problems

- **No songs found**: run with `--paths`, then `--outfox`.
- **Pad does nothing**: Who's playing? > Set up pad. F1 > Controls shows what the pad sends when you press it.
- **Everything judged late or early**: play one song and press O on the results screen.
- **No video backgrounds or waveform**: ffmpeg was not found; `--selftest` shows where it looked.
- **macOS refuses to open it**: right-click > Open. If it still refuses: `xattr -dr com.apple.quarantine "Rave Laboratory"`.
- Anything else: `data/crash.log` and the `--selftest` output go in the issue.

## Thanks

Project OutFox and StepMania, for the engine, formats and song ecosystem this sits on top of. The Project STARLiGHT
theme for the Sensory rating formula and the groove radar data. Chris Donahue, Zachary Lipton and Julian McAuley for
[Dance Dance Convolution](https://arxiv.org/abs/1703.06891) and its step placement model
([ddc_onset](https://github.com/chrisdonahue/ddc_onset)). [LRCLIB](https://lrclib.net) for synced lyrics. The DDR
and StepMania charting guides on Zenius-I-vanisher, ddrcommunity.com and ITC for pattern definitions.
pygame-ce, numpy, mutagen and imageio-ffmpeg.

Not affiliated with Konami, Project OutFox or StepManiaX. MIT licensed.
