"""Lab mode charts: the editable note model, .ssc saving, the starter-chart generator, and the edit actions
the AI assistant (and the editor) use.

Positions are ticks, 48 per beat (4ths, 8ths, 12ths, 16ths, 24ths, 32nds and 48ths all land on a tick).
Measures are numbered from 1 everywhere a person or the AI sees them, same as the gameplay measure lines.

The generator follows what this household's most-played 4-7 charts look like (see chart-feel notes):
a quarter-note spine, few syncopated off-beats at low levels, rhythms and arrows reused when the music
repeats, jacks allowed, no crossovers or quick Up/Down swaps below level 8, feet drifting back to Left/Right.
"""
import json
import os
import random
import re
import time
import zlib

import numpy as np

import labaudio
import labpatterns
import paths
import simfile

TICKS = 48
MEASURE = TICKS * 4
COLS = 'LDUR'
DIFFS = ['Beginner', 'Easy', 'Medium', 'Hard', 'Challenge']
DEFAULT_METER = {'Beginner': 2, 'Easy': 4, 'Medium': 7, 'Hard': 10, 'Challenge': 12}
SNAPS = [4, 8, 12, 16, 24, 32, 48]          # notes per beat x 4 (StepMania naming: 4th, 8th, ...)
KINDS = ['tap', 'hold', 'roll', 'mine']
# Per-level numbers measured on 915 official DDR songs (A20, World, Classics; `python labtrain.py calibrate`):
# median steps per second, and the usual share of jumps, freezes and jacks. _REPEAT is set so generated charts
# reuse rhythms about as often as official ones do (the learned placement already repeats itself a little).
STEPS_PER_S = {1: .58, 2: .79, 3: 1.01, 4: 1.26, 5: 1.54, 6: 1.86, 7: 2.19, 8: 2.46, 9: 2.79, 10: 3.08, 11: 3.42,
               12: 3.84, 13: 4.35, 14: 4.86, 15: 5.36, 16: 6.07, 17: 6.55, 18: 7.27, 19: 8.0}


class LNote:
    __slots__ = ('tick', 'col', 'kind', 'length')

    def __init__(self, tick, col, kind='tap', length=0):
        self.tick, self.col, self.kind, self.length = int(tick), int(col), kind, int(length)

    @property
    def end(self):
        return self.tick + (self.length if self.kind in ('hold', 'roll') else 0)

    def copy(self):
        return LNote(self.tick, self.col, self.kind, self.length)

    def astuple(self):
        return (self.tick, self.col, self.kind, self.length)


class LChart:
    def __init__(self, diff, meter, desc='', notes=None):
        self.diff, self.meter, self.desc = diff, int(meter), desc
        self.notes = notes or []

    def sort(self):
        self.notes.sort(key=lambda n: (n.tick, n.col))

    def at(self, tick, col):
        """The note covering this tick in this column (a freeze counts along its whole length)."""
        for n in self.notes:
            if n.col == col and (n.tick == tick or (n.kind in ('hold', 'roll') and n.tick <= tick <= n.end)):
                return n
        return None

    def place(self, note):
        """Add a note, removing anything it overlaps in its column."""
        self.notes = [n for n in self.notes if not (n.col == note.col and n.tick <= note.end and n.end >= note.tick)]
        self.notes.append(note)
        self.sort()
        return note

    def in_measures(self, m_from, m_to):
        """Notes whose head is in measures m_from..m_to (1-based, inclusive)."""
        a, b = (m_from - 1) * MEASURE, m_to * MEASURE
        return [n for n in self.notes if a <= n.tick < b]

    def last_measure(self):
        return max([n.end // MEASURE + 1 for n in self.notes] or [0])

    def stats(self, bpm):
        rows = {}
        for n in self.notes:
            if n.kind != 'mine':
                rows.setdefault(n.tick, []).append(n)
        ticks = sorted(rows)
        if not ticks:
            return {'steps': 0}
        secs = max(1e-6, (ticks[-1] - ticks[0]) / TICKS * 60.0 / bpm)
        jacks = sum(1 for a, b in zip(ticks, ticks[1:]) if len(rows[a]) == 1 and len(rows[b]) == 1
                    and rows[a][0].col == rows[b][0].col)
        return {'steps': len(ticks), 'jumps': sum(1 for t in ticks if len(rows[t]) > 1),
                'freezes': sum(1 for n in self.notes if n.kind in ('hold', 'roll')),
                'mines': sum(1 for n in self.notes if n.kind == 'mine'),
                'steps_per_s': round(len(ticks) / secs, 2) if len(ticks) > 1 else 0,
                'on_beat_pct': round(100 * sum(1 for t in ticks if t % TICKS == 0) / len(ticks)),
                'eighths_pct': round(100 * sum(1 for t in ticks if t % TICKS == TICKS // 2) / len(ticks)),
                'jack_pct': round(100 * jacks / max(1, len(ticks) - 1))}


# ---------------------------------------------------------------------------- project

HISTORY_DIR = os.path.join(paths.DATA, 'lab-history')
HISTORY_KEEP = 60                # versions kept per song (pinned ones on top of that)
HISTORY_EDIT_GAP = 600.0         # plain editing makes a version at most every 10 minutes

class Project:
    """A song folder in Songs/Rave Lab/ plus lab.json (analysis and chat history)."""

    def __init__(self, folder):
        self.folder = folder
        self.title = self.artist = ''
        self.music = self.video = self.background = ''
        self.bpm, self.offset = 120.0, 0.0
        self.shifts = []             # grid breaks [[beat, seconds]]: the music's beat grid moves here (labaudio.song_timing)
        self.sample_start, self.sample_length = 30.0, 15.0
        self.analysis = None
        self.sync = None             # last grid check (labaudio.grid_check): the chart against the music
        self.locked = []             # difficulties the assistant must leave as they are ("Keep" in the editor)
        self._timing = None
        self._saved = None           # the charts and timing as they are on disk (state()), for the version history
        self.lyrics = None           # {'source', 'shift', 'lines': [[seconds, text]]} (lablyrics.find)
        self.recorded = []           # [[first, last measure]] the player stepped in free mode
        self.charts = []
        self.chat = []
        self.gen_count = 0

    @property
    def rel(self):
        return '%s/%s' % (os.path.basename(os.path.dirname(self.folder)), os.path.basename(self.folder))

    @property
    def lab_path(self):
        return os.path.join(self.folder, 'lab.json')

    @property
    def ssc_path(self):
        return os.path.join(self.folder, 'chart.ssc')

    def music_path(self):
        return os.path.join(self.folder, self.music) if self.music else ''

    def timing(self):
        """simfile.Timing for the project's BPM, offset and grid breaks (cached until one of them changes)."""
        key = (self.bpm, self.offset, tuple((float(b), float(v)) for b, v in self.shifts))
        if self._timing is None or self._timing[0] != key:
            self._timing = (key, labaudio.song_timing(self.bpm, self.offset, self.shifts))
        return self._timing[1]

    def time_of_tick(self, tick):
        if not self.shifts:
            return -self.offset + tick / float(TICKS) * 60.0 / self.bpm
        return self.timing().time_at(tick / float(TICKS))

    def tick_of_time(self, t):
        if not self.shifts:
            return (t + self.offset) * self.bpm / 60.0 * TICKS
        return self.timing().beat_at(t) * TICKS

    # ---------------------------------------------------------- the grid can never be stale

    def grid_fresh(self):
        """Was the analysis grid read for the project's current timing?"""
        return labaudio.grid_matches(self.analysis, self.timing())

    def ensure_grid(self, status=lambda s: None, build=False):
        """Re-read the rhythm grid for the current timing if it was read for another one. Fast (tens of ms)
        when the song's per-frame data is cached (labaudio.frames), which a first analysis leaves behind.
        Returns True when the grid is fresh; False when a full analysis is needed (build=False: the caller runs
        one in a Job; build=True: done here, which can take 20 s)."""
        if self.grid_fresh():
            return True
        music = self.music_path()
        if not music or not os.path.isfile(music):
            return False
        fr = labaudio.frames(music, status, build=build)
        if fr is None:
            return False
        keep = {k: v for k, v in (self.analysis or {}).items() if k in ('grid_info',)}
        self.analysis = labaudio.regrid(fr, self.timing(), status)
        self.analysis.update(keep)
        self.analysis['sung'] = self.sung_measures()
        return True

    def sung_measures(self):
        """1 for each measure where a timed lyric line is being sung (its start to the next line, at most 8 s), else 0:
        where "follow the vocals" applies. Empty without timed lyrics."""
        lines = sorted(t for t, _ in ((self.lyrics or {}).get('lines') or []))
        an = self.analysis or {}
        n = int(an.get('measures') or 0)
        if not lines or not n:
            return []
        out = [0] * n
        for i, t in enumerate(lines):
            end = min(lines[i + 1] if i + 1 < len(lines) else t + 8.0, t + 8.0)
            a = int(self.tick_of_time(t) // MEASURE)
            b = int(self.tick_of_time(end) // MEASURE)
            for m in range(max(0, a), min(n, b + 1)):
                out[m] = 1
        return out

    def check_grid(self, chart=None):
        """The chart against the music (labaudio.grid_check): lag in ms, confidence, and where the beat grid
        seems to move. Kept in self.sync; None when the song's frames are not cached yet."""
        music = self.music_path()
        fr = labaudio.frames(music, build=False) if music and os.path.isfile(music) else None
        if fr is None:
            return None
        chart = chart or (max(self.charts, key=lambda c: len(c.notes)) if self.charts else None)
        times = [self.time_of_tick(n.tick) for n in chart.notes if n.kind != 'mine'] if chart else []
        self.sync = labaudio.grid_check(fr, self.timing(), times)
        self.sync['bpm'], self.sync['offset'] = self.bpm, self.offset
        return self.sync

    def retime(self, bpm=None, offset=None, shifts=None, keep='recorded'):
        """Change the timing and decide what the arrows do. keep='recorded': arrows in measures the player
        recorded stay on the music (re-ticked), every other arrow moves with the grid (its tick is kept);
        keep='music': every arrow stays on the music; keep='grid': every arrow moves with the grid.
        The grid is re-read afterwards (ensure_grid). Returns the number of arrows re-ticked."""
        old = self.timing()
        old_bpm = self.bpm
        if bpm is not None:
            self.bpm = round(max(20.0, min(400.0, float(bpm))), 3)
        if offset is not None:
            self.offset = round(float(offset), 3)          # chart.ssc keeps 3 decimals: stay equal to what plays
        if shifts is not None:
            self.shifts = sorted([[float(b), round(float(v), 3)] for b, v in shifts if abs(v) >= 0.0005])
        new = self.timing()
        moved = 0
        if keep != 'grid' or self.locked:
            recorded = [tuple(r) for r in (self.recorded or [])]
            for c in self.charts:
                dead = []
                kept = c.diff in (self.locked or [])
                for n in c.notes:
                    m = n.tick // MEASURE + 1
                    if keep == 'music' or kept or any(a <= m <= b for a, b in recorded):
                        t0 = old.time_at(n.tick / float(TICKS))
                        tick = int(round(new.beat_at(t0) * TICKS / 12.0)) * 12
                        if tick < 0:
                            dead.append(n)              # now before the song starts
                            continue
                        if n.kind in ('hold', 'roll'):
                            t1 = old.time_at(n.end / float(TICKS))
                            n.length = max(12, int(round(new.beat_at(t1) * TICKS / 12.0)) * 12 - tick)
                        if tick != n.tick:
                            moved += 1
                        n.tick = tick
                c.notes = [n for n in c.notes if n not in dead]
                _fix_overlaps(c)
        self.ensure_grid()
        return moved

    def chart(self, diff):
        return next((c for c in self.charts if c.diff == diff), None)

    def get_or_add(self, diff, meter=None):
        c = self.chart(diff)
        if c is None:
            c = LChart(diff, meter or DEFAULT_METER.get(diff, 5))
            self.charts.append(c)
            self.charts.sort(key=lambda c: DIFFS.index(c.diff) if c.diff in DIFFS else 9)
        return c

    # ---------------------------------------------------------- disk

    @classmethod
    def load(cls, folder):
        p = cls(folder)
        try:
            with open(p.lab_path, encoding='utf-8') as f:
                d = json.load(f)
        except (FileNotFoundError, ValueError):
            d = {}
        for k in ('title', 'artist', 'music', 'video', 'background', 'bpm', 'offset', 'shifts', 'sample_start', 'sample_length',
                  'analysis', 'lyrics', 'recorded', 'chat', 'gen_count', 'sync', 'locked'):
            if k in d:
                setattr(p, k, d[k])
        if os.path.isfile(p.ssc_path):
            song = simfile.load_song(folder, p.rel)
            if song and song.timing:
                # what plays is what counts: the chart file's timing wins over lab.json's copy
                tm = song.timing
                p.bpm, p.offset = tm.bpms[0][1], round(tm.offset, 3)
                p.shifts = sorted([[b, round(v, 3)] for b, v in tm.stops] + [[b, -round(w * 60.0 / p.bpm, 3)] for b, w in tm.warps])
                for c in song.charts:
                    simfile.parse_chart(song, c)
                    notes = []
                    for n in c.notes:
                        length = int(round((n.end_beat - n.beat) * TICKS)) if n.kind in ('hold', 'roll') else 0
                        notes.append(LNote(int(round(n.beat * TICKS)), n.col, n.kind, length))
                    p.charts.append(LChart(c.diff, c.meter, c.desc, notes))
        p.locked = [d for d in (p.locked or []) if d in DIFFS]
        p._saved = p.state()
        return p

    # ---------------------------------------------------------- version history (data/lab-history/<song>/)

    def state(self):
        """The charts and the timing: what a version keeps and what Restore puts back."""
        return {'bpm': self.bpm, 'offset': self.offset, 'shifts': [list(x) for x in self.shifts],
                'charts': [{'diff': c.diff, 'meter': c.meter, 'desc': c.desc,
                            'notes': sorted([list(n.astuple()) for n in c.notes])} for c in self.charts],
                'locked': sorted(self.locked)}

    def history_dir(self):
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', '', os.path.basename(self.folder)).strip(' .') or 'song'
        return os.path.join(HISTORY_DIR, name[:80])

    def versions(self):
        """[{'path', 'time', 'reason', 'summary', 'pinned'}], newest first."""
        out = []
        folder = self.history_dir()
        for name in sorted(os.listdir(folder), reverse=True) if os.path.isdir(folder) else []:
            if not name.endswith('.json'):
                continue
            try:
                with open(os.path.join(folder, name), encoding='utf-8') as f:
                    d = json.load(f)
            except (OSError, ValueError):
                continue
            out.append({'path': os.path.join(folder, name), 'time': d.get('time', ''), 'reason': d.get('reason', ''),
                        'summary': state_summary(d.get('state') or {}), 'pinned': bool(d.get('pinned'))})
        return out

    def snapshot(self, reason, state=None, pinned=False, when=None):
        """Keep a version (by default the one on disk, before a save replaces it). Returns its path or None."""
        state = state if state is not None else self._saved
        if not state or not state.get('charts'):
            return None
        folder = self.history_dir()
        os.makedirs(folder, exist_ok=True)
        vs = self.versions()
        if vs:
            try:
                with open(vs[0]['path'], encoding='utf-8') as f:
                    d = json.load(f)
                if d.get('state') == state:              # the newest version is this one already
                    if pinned and not d.get('pinned'):
                        d['pinned'] = True               # asked to keep it for good: pin that one
                        _write(vs[0]['path'], json.dumps(d, ensure_ascii=False))
                    return vs[0]['path'] if pinned else None
            except (OSError, ValueError):
                pass
        stamp = when or time.strftime('%Y-%m-%d %H:%M:%S')
        path = os.path.join(folder, '%s-%04d.json' % (re.sub(r'[^0-9]', '', stamp)[:14], len(vs) % 10000))
        _write(path, json.dumps({'time': stamp, 'reason': str(reason)[:200], 'pinned': pinned, 'state': state},
                                ensure_ascii=False))
        unpinned = [v for v in self.versions() if not v['pinned']]
        for v in unpinned[HISTORY_KEEP:]:
            try:
                os.remove(v['path'])
            except OSError:
                pass
        return path

    def load_version(self, path):
        with open(path, encoding='utf-8') as f:
            return json.load(f)['state']

    def restore(self, path):
        """Put a version back (the current one is kept as a version first). The caller saves."""
        state = self.load_version(path)
        self.snapshot('before restoring the version from %s' % os.path.basename(path)[:15], self.state())
        self.bpm, self.offset = float(state['bpm']), float(state['offset'])
        self.shifts = [list(x) for x in state.get('shifts') or []]
        self.charts = [LChart(c['diff'], c['meter'], c.get('desc', ''), [LNote(*n) for n in c['notes']]) for c in state['charts']]
        self.locked = list(state.get('locked') or [])
        self._timing = None
        return state

    def save(self, reason='edit'):
        """Write chart.ssc and lab.json. When the charts or the timing changed, the version on disk goes into the
        history first: always for the assistant, timing changes, restores and imports; at most every 10 minutes
        for plain editing. Whoever changes a song, the earlier version can be put back."""
        now = self.state()
        if self._saved is not None and now != self._saved:
            vs = self.versions()
            last = vs[0]['time'] if vs else ''
            gap = time.time() - time.mktime(time.strptime(last, '%Y-%m-%d %H:%M:%S')) if last else 1e9
            if reason != 'edit' or gap >= HISTORY_EDIT_GAP:
                self.snapshot('before: %s' % reason)
        os.makedirs(self.folder, exist_ok=True)
        _write(self.ssc_path, self.ssc_text())
        self._saved = now
        d = {k: getattr(self, k) for k in ('title', 'artist', 'music', 'video', 'background', 'bpm', 'offset', 'shifts',
                                           'sample_start', 'sample_length', 'lyrics', 'recorded', 'gen_count', 'sync', 'locked')}
        d['analysis'] = {k: v for k, v in (self.analysis or {}).items() if not k.startswith('_')} if self.analysis else None
        d['chat'] = self.chat[-200:]
        _write(self.lab_path, json.dumps(d, ensure_ascii=False, indent=1))
        paths.drop_outfox_cache(self.rel)        # OutFox's FastLoad would keep showing the old chart otherwise

    def ssc_text(self):
        def esc(s):
            return str(s).replace(';', '').replace(':', ' ').replace('#', '')
        spb = 60.0 / self.bpm
        head = [('VERSION', '0.83'), ('TITLE', esc(self.title)), ('SUBTITLE', ''), ('ARTIST', esc(self.artist)),
                ('GENRE', ''), ('CREDIT', 'Rave Laboratory Lab'), ('MUSIC', self.music), ('BANNER', ''),
                ('BACKGROUND', self.background), ('JACKET', self.background), ('OFFSET', '%.3f' % self.offset),
                ('SAMPLESTART', '%.3f' % self.sample_start), ('SAMPLELENGTH', '%.3f' % self.sample_length),
                ('SELECTABLE', 'YES'), ('BPMS', '0.000=%.3f' % self.bpm),
                ('STOPS', ','.join('%.3f=%.3f' % (b, v) for b, v in self.shifts if v > 0)), ('DELAYS', ''),
                ('WARPS', ','.join('%.3f=%.4f' % (b, -v * self.bpm / 60.0) for b, v in self.shifts if v < 0))]
        if self.video:
            # the video starts with the music: put it at the beat that falls on song time 0
            head.append(('BGCHANGES', '%.3f=%s=1.000=0=0=0' % (self.offset / spb, self.video)))
        out = ['#%s:%s;' % kv for kv in head]
        for c in self.charts:
            out += ['', '//---------------dance-single - %s----------------' % c.diff, '#NOTEDATA:;', '#STEPSTYPE:dance-single;',
                    '#DESCRIPTION:%s;' % esc(c.desc), '#DIFFICULTY:%s;' % c.diff, '#METER:%d;' % c.meter,
                    '#CREDIT:Rave Laboratory Lab;', '#NOTES:', notes_text(c) + ';']
        return '\n'.join(out) + '\n'


def state_summary(state):
    """'BASIC 4 (138 steps), DIFFICULT 9 (260), offset 1.873' for a version."""
    parts = []
    for c in state.get('charts') or []:
        rows = len({n[0] for n in c.get('notes') or [] if n[2] != 'mine'})
        parts.append('%s %s (%d)' % (simfile.DIFF_NAMES.get(c.get('diff'), c.get('diff')), c.get('meter'), rows))
    if 'offset' in state:
        parts.append('offset %.3f' % float(state['offset']))
    if state.get('locked'):
        parts.append('kept: %s' % ', '.join(simfile.DIFF_NAMES.get(d, d) for d in state['locked']))
    return ', '.join(parts)


def _write(path, text):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
        f.write(text)
    os.replace(tmp, path)


def notes_text(chart):
    rows = {}
    for n in chart.notes:
        ch = {'tap': '1', 'hold': '2', 'roll': '4', 'mine': 'M'}[n.kind]
        rows.setdefault(n.tick, ['0'] * 4)[n.col] = ch
        if n.kind in ('hold', 'roll'):
            rows.setdefault(n.end, ['0'] * 4)[n.col] = '3'
    measures = max([t // MEASURE + 1 for t in rows] or [1])
    out = []
    for m in range(measures):
        ticks = [t - m * MEASURE for t in rows if m * MEASURE <= t < (m + 1) * MEASURE]
        per = next(r for r in (4, 8, 12, 16, 24, 32, 48, 64, 96, 192) if all(t % (MEASURE // r) == 0 for t in ticks))
        lines = [''.join(rows.get(m * MEASURE + i * MEASURE // per, '0000')) for i in range(per)]
        out.append('\n'.join(lines))
    return '\n' + '\n,\n'.join(out) + '\n'


# ---------------------------------------------------------------------------- text form (for the AI and the chat)

def _beat_label(t):
    b = t / float(TICKS) + 1
    for d in (1, 2, 4, 3, 6, 8, 12):
        if abs(b * d - round(b * d)) < 1e-6:
            if d == 1:
                return '%d' % round(b)
            if d in (2, 4, 8):
                return ('%.3f' % b).rstrip('0').rstrip('.')
            whole = int(b)
            return '%d+%d/%d' % (whole, round((b - whole) * d), d)
    return '%.3f' % b


def measure_text(chart, m):
    """'1 L | 1.5 D | 2 UR~2 | 4 R^1 | 3 *D' (beat in the measure, panels, ~freeze or ^roll length in beats, * mine)."""
    rows = {}
    for n in chart.in_measures(m, m):
        rows.setdefault(n.tick - (m - 1) * MEASURE, []).append(n)
    parts = []
    for t in sorted(rows):
        group = sorted(rows[t], key=lambda n: n.col)
        taps = ''.join(COLS[n.col] for n in group if n.kind == 'tap')
        bits = [taps] if taps else []
        for n in group:
            if n.kind in ('hold', 'roll'):
                bits.append('%s%s%s' % (COLS[n.col], '~' if n.kind == 'hold' else '^', _num(n.length / float(TICKS))))
            elif n.kind == 'mine':
                bits.append('*' + COLS[n.col])
        parts.append('%s %s' % (_beat_label(t), ' '.join(bits)))
    return ' | '.join(parts) if parts else '-'


def _num(x):
    return ('%.3f' % x).rstrip('0').rstrip('.')


_TOKEN = re.compile(r'^\*?[LDUR]+(?:[~^][0-9.]+)?$')


def parse_measure_text(text, m):
    """The reverse of measure_text. Returns notes for measure m, or raises ValueError with a readable reason."""
    notes = []
    text = (text or '').strip()
    if text in ('', '-'):
        return notes
    for part in text.split('|'):
        bits = part.split()
        if not bits:
            continue
        beat = bits[0]
        try:
            if '+' in beat:
                whole, frac = beat.split('+')
                a, b = frac.split('/')
                val = int(whole) + int(a) / float(b)
            else:
                val = float(beat)
        except ValueError:
            raise ValueError('measure %d: "%s" is not a beat number' % (m, beat))
        if not 1 <= val < 5:
            raise ValueError('measure %d: beat %s is outside 1-4.99' % (m, beat))
        tick = (m - 1) * MEASURE + int(round((val - 1) * TICKS))
        if not bits[1:]:
            raise ValueError('measure %d: beat %s has no arrows' % (m, beat))
        for tok in bits[1:]:
            tok = tok.upper()
            if not _TOKEN.match(tok):
                raise ValueError('measure %d: cannot read "%s"' % (m, tok))
            mine = tok.startswith('*')
            tok = tok.lstrip('*')
            kind, length = ('mine' if mine else 'tap'), 0
            m2 = re.match(r'^([LDUR]+)([~^])([0-9.]+)$', tok)
            if m2:
                tok, kind, length = m2.group(1), 'hold' if m2.group(2) == '~' else 'roll', int(round(float(m2.group(3)) * TICKS))
                if length <= 0:
                    kind = 'tap'
            for ch in tok:
                notes.append(LNote(tick, COLS.index(ch), kind, length))
    return notes


def song_map(project):
    """Per-measure loudness (0-9) and repeats, so the AI can see the song's shape."""
    an = project.analysis or {}
    loud = an.get('loudness') or []
    same = an.get('same_as') or []
    if not loud:
        return 'not analysed'
    top = np.percentile([x for x in loud if x > 0] or [1], 90) or 1
    out = []
    for m, v in enumerate(loud):
        s = 'm%d:%d' % (m + 1, min(9, int(v / top * 9)))
        if m < len(same) and same[m] >= 0:
            s += '=m%d' % (same[m] + 1)
        out.append(s)
    return ' '.join(out)


def chart_digest(project, chart, focus_measure=None, max_chars=14000):
    lines = []
    last = max(chart.last_measure(), 1)
    for m in range(1, last + 1):
        lines.append('m%d: %s' % (m, measure_text(chart, m)))
    text = '\n'.join(lines)
    if len(text) > max_chars and focus_measure:
        a, b = max(1, focus_measure - 16), min(last, focus_measure + 16)
        text = '(showing measures %d-%d of %d; ask with {"do":"show","from_measure":..,"to_measure":..} for others)\n' % (a, b, last)
        text += '\n'.join(lines[a - 1:b])
    return text


# ---------------------------------------------------------------------------- generator

# Which parts of the generator learn from official charts (labtrain.py compares the choices):
PLACEMENT = 'learned'   # 'learned': weights fitted on official DDR charts (data-static/lab_placement.json) reading the
                        # song's onset strength and DDC placement scores; 'onsets': the first version's hand-set rules
ARROWS = 'patterns'     # 'patterns': panels chosen the way the library's official charts move (labpatterns.py), once
                        # those are learned; 'feet': the first version's hand-set weights
_PLACEMENT_W = None
PAIRS = [(0, 3), (0, 1), (0, 2), (1, 3), (2, 3), (1, 2)]    # jump tokens 4-9 (same order as labpatterns)


_JUMPS = [.04, .05, .065, .07, .08, .095, .11, .1, .095, .1, .09, .08, .085, .085, .08, .08, .08, .07, .07]
_FREEZES = [.03, .05, .05, .05, .06, .085, .08, .08, .09, .085, .07, .065, .06, .055, .055, .04, .055, .045, .04]
_JACKS = [.32, .28, .27, .25, .16, .1, .09, .07, .06, .05, .05, .05, .05, .05, .05, .03, .04, .03, .04]
_EIGHTHS = [0, 0, 0, 0, 0, 0, .04, .16, .28, .33, .35, .37, .38, .36, .35, .34, .32, .31, .32]      # share of steps
_SIXTEENTHS = [0, 0, 0, 0, 0, 0, 0, 0, 0, .01, .02, .06, .09, .14, .21, .23, .27, .31, .33]
_REPEAT = [.85, .85, .85, .75, .7, .65, .65, .45, .35, .3, .25, .25, .2, .15, .15, .12, .12, .12, .12]
# When a measure reuses an earlier one's rhythm, the chance it reuses its arrows too. Official charts reuse rhythms
# all the time but rarely a whole measure of arrows (measures repeating another's arrows: 11-22% at levels 2-7,
# 9% at 8-9, 4% at 10-12, none above); copying both made the Lab's charts repeat one phrase all song long.
_MOTIF = [.3, .3, .3, .25, .25, .2, .2, .2, .2, .15, .12, .1, .08, .05, .05, .03, .03, .03, .03]

# Variety of official DDR charts (A20 and World, steady tempo, 120 charts per band): the medians the editor and the
# assistant compare a chart with. Keys as in chart_variety(); bands as in labpatterns.BANDS.
OFFICIAL_VARIETY = [
    # levels, jack%, UD swap%, LR swap%, two-panel stretches%, arrow repeats%, distinct 4-step patterns per 100
    ((1, 3), 31, 12, 16, 1, 11, 75),
    ((4, 5), 26, 13, 14, 1, 22, 69),
    ((6, 7), 14, 16, 16, 0, 16, 64),
    ((8, 9), 8, 17, 18, 0, 9, 55),
    ((10, 12), 6, 19, 18, 0, 4, 42),
    ((13, 15), 6, 20, 17, 0, 0, 35),
    ((16, 19), 4, 19, 17, 0, 0, 25),
]


def level_lean(meter):
    """official value -> the value the generator uses: official medians leaning toward the household's favourite
    charts at this level (labpatterns.taste: the charts played most on this machine), by TASTE_PULL once 20 of them
    play like this level, less with fewer, not at all under TASTE_MIN. 16ths never appear below level 8."""
    t = labpatterns.taste(meter)
    if not t:
        return lambda key, value: value
    w = labpatterns.TASTE_PULL * min(1.0, t['n'] / 20.0)

    def lean(key, value):
        if key == 'sixteenths' and meter < 8:
            return value
        return round(value + w * (float(t.get(key, value)) - value), 4)
    return lean


def style_defaults(meter):
    """Generator settings for a level (official DDR medians). Shares of the steps: offbeats (8th-note off-beats, the
    blue arrows), sixteenths (yellow), jumps, freezes, jacks (the same arrow again). repeat: the chance a measure
    that sounds like an earlier one reuses its rhythm; motif_repeat: the chance it also reuses its arrows (else it
    gets new arrows on that rhythm); mirror_repeats: how many of those come back mirrored; variety 0-1: how hard the
    arrows avoid back-and-forth on two panels, overused panels and patterns used a moment ago; crossovers: true
    allows crossovers and footswitches at any level, false rules them out; follow 0-1: how closely new arrows copy
    the habits of the measures given to learn from (fill_from, like_measures, base)."""
    i = max(1, min(19, meter)) - 1
    lean = level_lean(meter)
    return {
        'density': 1.0,                                                        # x steps per second for the level
        'offbeats': lean('offbeats', float(_EIGHTHS[i])),
        'sixteenths': lean('sixteenths', float(_SIXTEENTHS[i])),
        'jumps': lean('jumps', _JUMPS[i]),
        'freezes': lean('freezes', _FREEZES[i]),
        'jacks': lean('jacks', _JACKS[i]),
        'repeat': _REPEAT[i],
        'motif_repeat': _MOTIF[i],
        'mirror_repeats': 0.25,
        'variety': 0.5,
        'follow': 0.6,
        'crossovers': meter >= 11,
        'mines': 0.0,
        'offbeats_dir': '',            # 'more' / 'fewer' from adjust words: relative to what the music gives
        'sixteenths_dir': '',
        'layer': '',                   # 'vocals' / 'melody' / 'drums': steps follow that layer of the music
    }


# The assistant says what should change in words ("adjust": {"holds": "more"}); the generator turns them into values
# relative to the chart's own level, so a small local model never has to pick numbers (it copied example numbers
# into every chart: 10% off-beats on a Beginner 3, density 1.2 on a Basic 5).
ADJUST_KEYS = {'steps': 'density', 'holds': 'freezes', 'freezes': 'freezes', 'jumps': 'jumps', 'jacks': 'jacks',
               'blue_notes': 'offbeats', 'offbeats': 'offbeats', 'eighths': 'offbeats', 'sixteenths': 'sixteenths',
               'mines': 'mines', 'variety': 'variety', 'patterns': 'patterns', 'crossovers': 'crossovers',
               'footswitches': 'crossovers', 'repeats': 'motif_repeat', 'follow': 'layer', 'layer': 'layer'}
_MORE = ('more', 'add', 'increase', 'up', 'lots', 'some', 'higher', 'allow', 'yes', 'on', 'true')
_FEWER = ('fewer', 'less', 'decrease', 'down', 'reduce', 'lower')
_NONE = ('none', 'no', 'off', 'remove', 'avoid', 'zero', '0', 'never', 'false')


def _as_bool(v):
    """true/false from JSON booleans, numbers and words ('allow', 'avoid'...); None when it is neither."""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    w = str(v).strip().lower()
    if w in ('true', 'yes', 'allow', 'on', '1', 'more'):
        return True
    if w in ('false', 'no', 'avoid', 'off', '0', 'none', 'fewer'):
        return False
    return None


def current_shares(chart, bpm):
    """What an existing chart has (shares of its steps), so "more holds" means more than this chart, not more
    than the level's median: freezes, jumps, jacks, offbeats, sixteenths."""
    if chart is None or not chart.notes:
        return {}
    s = chart.stats(bpm)
    n = float(s.get('steps') or 0)
    if n < 16:
        return {}
    ticks = {x.tick for x in chart.notes if x.kind != 'mine'}
    return {'freezes': s.get('freezes', 0) / n, 'jumps': s.get('jumps', 0) / n, 'jacks': s.get('jack_pct', 0) / 100.0,
            'offbeats': s.get('eighths_pct', 0) / 100.0,
            'sixteenths': sum(1 for t in ticks if t % 12 == 0 and t % 24) / n}
_STEP_UP = {'freezes': 0.04, 'jumps': 0.04, 'jacks': 0.08, 'offbeats': 0.08, 'sixteenths': 0.05, 'mines': 0.1}


def resolve_style(meter, style=None, adjust=None, current=None):
    """The style for a generate action: the numbers given (style) plus the words (adjust), each word turned into a
    value relative to the level's own default: holds/jumps/jacks/blue_notes/sixteenths more (x1.7, at least a
    little more), fewer (half), none; steps more/fewer (density 1.15/0.85); variety more (0.75, fewer repeated
    measures of arrows) or less = patterns more (motifs come back when the music does); crossovers or
    footswitches allow/avoid. current: the shares the chart being remade has now (current_shares), which "more"
    and "fewer" start from. Returns (style, words it did not understand)."""
    base = style_defaults(meter)
    out = dict(style or {})
    current = current or {}
    unknown = []
    for k, word in (adjust or {}).items() if isinstance(adjust, dict) else ():
        key = ADJUST_KEYS.get(str(k).lower().strip().replace(' ', '_').replace('-', '_'))
        w = str(word).lower().strip()
        if key == 'layer':
            w = {'vocal': 'vocals', 'singing': 'vocals', 'voice': 'vocals', 'instrument': 'instruments',
                 'drum': 'drums', 'percussion': 'drums', 'none': 'mix', 'all': 'mix'}.get(w, w)
            if w in FOLLOW_WORDS:
                out['layer'] = '' if w == 'mix' else w
            else:
                unknown.append('%s: %s' % (k, word))
            continue
        more, fewer, none = w in _MORE, w in _FEWER, w in _NONE
        if key is None or not (more or fewer or none):
            unknown.append('%s: %s' % (k, word))
            continue
        if key == 'density':
            out['density'] = 1.15 if more else 0.85 if fewer else out.get('density', 1.0)
        elif key == 'crossovers':
            out['crossovers'] = bool(more)
        elif key in ('variety', 'patterns'):
            varied = more if key == 'variety' else (fewer or none)
            if varied:
                out['variety'] = 0.75
                out['motif_repeat'] = round(base['motif_repeat'] * 0.5, 3)
            else:
                out['variety'] = 0.25
                out['motif_repeat'] = round(max(0.35, base['motif_repeat'] * 2), 3)
                out['repeat'] = max(base['repeat'], 0.7)
        elif key == 'motif_repeat':
            out['motif_repeat'] = round(max(0.35, base['motif_repeat'] * 2) if more else base['motif_repeat'] * 0.4 if fewer else 0.0, 3)
        else:
            try:
                cur = float(out[key]) if key in out and out[key] is not None else float(current.get(key, base[key]))
            except (TypeError, ValueError):
                cur = float(current.get(key, base[key]))
            out[key] = round(0.0 if none else cur * 0.5 if fewer else max(cur * 1.7, cur + _STEP_UP[key]), 3)
            if key in ('offbeats', 'sixteenths') and not none:
                out[key + '_dir'] = 'fewer' if fewer else 'more'       # relative to what the music gives (_bias_for)
    return out, unknown


def clamp_style(meter, style):
    """Keep an assistant's style inside what the chart's level can be: a Basic 5 stays a 5 whatever numbers come
    in. Returns (style, notes on what was held back). Only for the assistant: the player's own measures (fill
    in my style) are taken as they are."""
    d = style_defaults(meter)
    out, notes = dict(style or {}), []
    caps = {'density': (0.8, 1.2),
            'offbeats': (0.0, 0.04 if meter <= 3 else max(d['offbeats'] + 0.12, d['offbeats'] * 1.6)),
            'sixteenths': (0.0, 0.03 if meter <= 6 else max(d['sixteenths'] + 0.08, d['sixteenths'] * 1.6)),
            'jumps': (0.0, max(d['jumps'] * 2, d['jumps'] + 0.06)),
            'freezes': (0.0, max(d['freezes'] * 2.5, d['freezes'] + 0.1)),
            'jacks': (0.0, 0.5 if meter <= 5 else 0.3 if meter <= 9 else 0.2),
            'mines': (0.0, 0.3), 'variety': (0.0, 0.85), 'motif_repeat': (0.0, 0.8), 'repeat': (0.0, 0.95),
            'mirror_repeats': (0.0, 1.0), 'follow': (0.0, 1.0)}
    names = {'density': 'step rate', 'offbeats': '8th off-beats', 'sixteenths': '16ths', 'jumps': 'jumps',
             'freezes': 'freezes', 'jacks': 'jacks'}
    if 'crossovers' in out:
        b = _as_bool(out['crossovers'])
        if b is None:
            out.pop('crossovers')
        else:
            out['crossovers'] = b
    for k, (lo, hi) in caps.items():
        if k not in out or out[k] is None:
            continue
        try:
            v = float(out[k])
        except (TypeError, ValueError):
            out.pop(k)
            continue
        c = round(min(hi, max(lo, v)), 3)
        if abs(c - v) > 1e-6 and k in names:
            notes.append('%s %g -> %g' % (names[k], round(v, 3), c))
        out[k] = c
    if out.get('crossovers') is True and meter < 7:
        out.pop('crossovers')
        notes.append('crossovers stay out below level 7')
    return out, notes


def official_variety(meter):
    row = next((r for r in OFFICIAL_VARIETY if meter <= r[0][1]), OFFICIAL_VARIETY[-1])
    return dict(zip(('jack%', 'UD swap%', 'LR swap%', 'two-panel%', 'arrow repeat%', 'patterns/100'), row[1:]))


def chart_variety(notes):
    """How varied a chart's arrows are (the numbers official charts are compared on): jack% (the same arrow
    again), UD swap% / LR swap% (Up-Down and Left-Right back and forth), two-panel% (stretches of 8 steps on only
    two panels), arrow repeat% (measures whose arrows repeat another measure exactly), patterns/100 (distinct
    4-step arrow patterns per 100), and the share of each panel. None for charts under 16 steps."""
    rows = {}
    for n in notes:
        if n.kind != 'mine':
            rows.setdefault(n.tick, set()).add(n.col)
    ticks = sorted(rows)
    if len(ticks) < 16:
        return None
    seq = [min(rows[t]) if len(rows[t]) == 1 else -1 for t in ticks]
    pairs = [(a, b) for a, b in zip(seq, seq[1:]) if a >= 0 and b >= 0]
    win = [seq[k:k + 8] for k in range(len(seq) - 8)]
    grams = [tuple(seq[k:k + 4]) for k in range(len(seq) - 3) if -1 not in seq[k:k + 4]]
    by_m = {}
    for t in ticks:
        by_m.setdefault(t // MEASURE, []).append(tuple(sorted(rows[t])))
    shapes = [tuple(v) for v in by_m.values() if len(v) >= 3]
    panels = [0] * 4
    for t in ticks:
        for c in rows[t]:
            panels[c] += 1
    tot = float(sum(panels)) or 1.0
    return {'jack%': 100.0 * sum(1 for a, b in pairs if a == b) / max(1, len(pairs)),
            'UD swap%': 100.0 * sum(1 for a, b in pairs if {a, b} == {1, 2}) / max(1, len(pairs)),
            'LR swap%': 100.0 * sum(1 for a, b in pairs if {a, b} == {0, 3}) / max(1, len(pairs)),
            'two-panel%': 100.0 * sum(1 for w in win if -1 not in w and len(set(w)) <= 2) / max(1, len(win)),
            'arrow repeat%': 100.0 * (len(shapes) - len(set(shapes))) / max(1, len(shapes)),
            'patterns/100': 100.0 * len(set(grams)) / max(1, len(grams)),
            'panels': [round(100 * x / tot) for x in panels]}


def variety_words(notes, meter):
    """One line comparing a chart's variety with official charts at its level, naming what is off."""
    v = chart_variety(notes)
    if not v:
        return ''
    o = official_variety(meter)
    names = {'jack%': 'jacks', 'UD swap%': 'Up/Down back-and-forth', 'LR swap%': 'Left/Right back-and-forth',
             'two-panel%': 'stretches on only two panels', 'arrow repeat%': 'measures repeating another measure\'s arrows',
             'patterns/100': 'distinct 4-step patterns per 100 steps'}
    parts, off = [], []
    for k in ('jack%', 'UD swap%', 'LR swap%', 'two-panel%', 'arrow repeat%', 'patterns/100'):
        parts.append('%s %.0f%s (official %d)' % (names[k], v[k], '' if k == 'patterns/100' else '%', o[k]))
        if k == 'patterns/100':
            if v[k] < o[k] * 0.7:
                off.append('too few different patterns')
        elif k in ('two-panel%', 'arrow repeat%'):
            if v[k] > o[k] + 15:
                off.append('too repetitive' if k == 'arrow repeat%' else 'stuck on two panels')
        elif v[k] > o[k] * 2 + 8:
            off.append('too many ' + names[k])
    lean = [p for p, c in zip('LDUR', v['panels']) if c >= 38 or c <= 12]
    if lean:
        off.append('panels unbalanced (L/D/U/R %s)' % '/'.join(str(c) for c in v['panels']))
    verdict = ('; '.join(sorted(set(off), key=off.index))) if off else 'about as varied as official charts'
    return '%s. %s' % (verdict, ', '.join(parts))


def level_target(meter, bpm):
    """What charts at this level look like at this tempo (official medians, leaning toward this machine's favourite
    charts when there are enough of them), in words for the AI assistant."""
    i = max(1, min(19, meter)) - 1
    per_measure = STEPS_PER_S[i + 1] * 4 * 60.0 / bpm
    d = style_defaults(meter)
    t = labpatterns.taste(meter)
    fav = ('; the household\'s favourite charts at this level (%d played most on this machine) have jumps %d%%, freezes '
           '%d%%, jacks %d%%, 8th-note off-beats %d%%, and the numbers above already lean halfway toward them' % (
               t['n'], round(t['jumps'] * 100), round(t['freezes'] * 100), round(t['jacks'] * 100),
               round(t['offbeats'] * 100))) if t else ''
    return ('%.1f steps per measure on average (%.2f per second), so 8 measures hold about %d steps: count them. '
            'Busy parts a little more, quiet parts fewer. Jumps %d%% of steps, freezes %d%%, jacks %d%%, 8th-note '
            'off-beats %d%%, 16ths %d%%%s' % (
                per_measure, STEPS_PER_S[i + 1], round(per_measure * 8), round(d['jumps'] * 100),
                round(d['freezes'] * 100), round(d['jacks'] * 100), round(d['offbeats'] * 100),
                round(d['sixteenths'] * 100), fav))


def placement_weights():
    global _PLACEMENT_W
    if _PLACEMENT_W is None:
        try:
            with open(paths.resource('data-static/lab_placement.json'), encoding='utf-8') as f:
                _PLACEMENT_W = json.load(f)
        except (OSError, ValueError):
            _PLACEMENT_W = {}
    return _PLACEMENT_W


SLOT_FEATURES = ['bias', 'downbeat', 'beat 3', 'beat 2 or 4', 'eighth', 'onset', 'onset on beat', 'onset on eighth',
                 'ddc', 'ddc on beat', 'ddc on eighth', 'ddc before', 'ddc after', 'ddc vs measure', 'ddc measure max',
                 'onset vs measure', 'loudness', 'quiet']
# the layers of the music (labcues.layers, ranked within the song), each on beats / 8th off-beats / 16ths, and how much
# singing is going on in the measure: official off-beats follow the vocals and melody, 16ths the snare
LAYER_FEATURES = ['%s on %s' % (name, cls) for name in ('perc', 'kick', 'snare', 'hat', 'harm', 'vocal')
                  for cls in ('beat', 'eighth', 'sixteenth')] + ['vocal busy', 'harm in vocal parts', 'perc in vocal-free parts']
ALL_FEATURES = SLOT_FEATURES + LAYER_FEATURES


def slot_features(an, diff):
    """What the placement model reads for each 16th-note slot: [measures, 16, len(SLOT_FEATURES)].
    'ddc' is the square root of the DDC placement score for this difficulty; 'onset' is the Lab's own grid."""
    grid = np.minimum(np.array(an['grid'], np.float32), 1.5)
    n = len(grid)
    ddc = np.array(an['ddc'], np.float32)[:n]
    d = np.sqrt(ddc[:, :, DIFFS.index(diff) if diff in DIFFS else 4])
    loud = np.array(an['loudness'], np.float32)[:n]
    ref = float(np.percentile(loud[loud > 0], 90)) if (loud > 0).any() else 1.0
    rel = np.minimum(loud / (ref or 1.0), 1.5)[:, None].repeat(16, axis=1)
    k = np.arange(16)
    on, eighth = (k % 4 == 0).astype(np.float32), (k % 4 == 2).astype(np.float32)
    flat = d.reshape(-1)
    before = np.concatenate([[0], flat[:-1]]).reshape(n, 16)
    after = np.concatenate([flat[1:], [0]]).reshape(n, 16)
    ones = np.ones((n, 16), np.float32)
    cols = [ones, ones * (k == 0), ones * (k == 8), ones * ((k == 4) | (k == 12)), ones * eighth,
            grid, grid * on, grid * eighth, d, d * on, d * eighth, before, after,
            d - d.mean(axis=1, keepdims=True), ones * d.max(axis=1, keepdims=True),
            grid - grid.mean(axis=1, keepdims=True), rel, (rel < 0.1).astype(np.float32)]
    lay = an.get('layers') or {}
    six = (k % 2 == 1).astype(np.float32)
    ranks = {}
    for name in ('perc', 'kick', 'snare', 'hat', 'harm', 'vocal'):
        v = np.array(lay[name], np.float32)[:n] if name in lay and len(lay[name]) >= n else np.full((n, 16), 0.5, np.float32)
        ranks[name] = v
        cols += [v * on, v * eighth, v * six]
    busy = ranks['vocal'].mean(axis=1, keepdims=True) * ones
    cols += [busy, ranks['harm'] * busy, ranks['perc'] * (1.0 - busy)]
    return np.stack(cols, axis=2).astype(np.float32)


_FOLLOW = {'vocals': ('vocal',), 'instruments': ('harm',), 'melody': ('harm', 'vocal'), 'drums': ('perc', 'snare', 'kick')}
FOLLOW_WORDS = ('vocals', 'instruments', 'melody', 'drums', 'mix')


def follow_boost(an, layer, m_from=None, m_to=None, strength=2.0):
    """Logit to add to each slot [measures, 16] so steps follow one layer of the music: 'vocals' (pitched note
    starts where a lyric line is sung; the vocal stem when Demucs is installed, else pitched starts in the voice's
    band), 'instruments' (melody and chords without the voice: violin, synth, guitar), 'melody' (both), 'drums'
    (hits) or 'mix'/'' (none: the fitted model decides)."""
    names = _FOLLOW.get(str(layer or '').lower())
    lay = (an or {}).get('layers') or {}
    n = len(an.get('grid') or [])
    if not names or not lay or not n:
        return None
    v = np.mean([np.array(lay[x], np.float32)[:n] for x in names if x in lay], axis=0)
    boost = strength * (v - 0.5) * 2.0
    if layer == 'vocals' and an.get('sung'):
        sung = np.array(an['sung'][:n] + [0] * max(0, n - len(an['sung'])), np.float32)[:, None]
        boost = boost * sung - (1.0 - sung) * 0.0
    out = np.zeros((n, 16), np.float32)
    a, b = max(0, (m_from or 1) - 1), min(n, m_to or n)
    out[a:b] = boost[a:b]
    return out


def slot_probs(an, diff, meter, st=None):
    """Chance of a step on each 16th slot [measures, 16] from the fitted placement weights, or None when the
    weights or the song's DDC scores are missing. offbeats/sixteenths above or below the level's defaults
    make those slots likelier or rarer; 0 removes them."""
    w = placement_weights()
    if not w or not an or not an.get('ddc') or len(an['ddc']) < len(an.get('grid') or []):
        return None
    i = next((i for i, (a, b) in enumerate(w['levels']) if meter <= b), len(w['levels']) - 1)
    x = slot_features(an, diff)
    names = w.get('features') or SLOT_FEATURES
    cols = [ALL_FEATURES.index(nm) for nm in names if nm in ALL_FEATURES]
    if len(cols) != len(names):
        return None
    # weights fitted on the same kind of layers the song was read with (separated stems or the pitched/struck split)
    bands = w.get('bands_' + str(an.get('layer_source', 'hpss'))) or w['bands']
    logit = x[:, :, cols] @ np.array(bands[i], np.float32)
    if st and st.get('layer'):
        boost = follow_boost(an, st['layer'], st.get('_from'), st.get('_to'))
        if boost is not None:
            logit = logit + boost
    return 1.0 / (1.0 + np.exp(-logit))          # off-beat and 16th shares are steered in _bias_for


def _counts(loud, ref, m, target, measure_s):
    """How many steps a measure gets: the level's step rate, fewer in quiet parts, none in silence."""
    rel = loud[m] / ref if ref else 0
    return 0 if rel < 0.08 else int(round(target * measure_s * min(1.2, 0.45 + 0.75 * rel)))


def _rhythm_onsets(an, st, meter, lo_m, hi_m, target, measure_s, rng):
    """The first version: strongest onsets per measure, beats first, as many as the level's density allows."""
    grid = np.array(an['grid'], dtype=np.float32)
    loud = np.array(an['loudness'], dtype=np.float32)
    same = an.get('same_as') or [-1] * len(grid)
    ref = float(np.percentile(loud[loud > 0], 90)) if (loud > 0).any() else 1.0
    rhythm, copied = {}, {}
    for m in range(lo_m - 1, hi_m):
        rel = loud[m] / ref if ref else 0
        if rel < 0.08 or grid[m].max() < 0.15:
            rhythm[m] = []
            continue
        src = same[m] if m < len(same) else -1
        if src >= 0 and src in rhythm and rng.random() < st['repeat']:
            rhythm[m] = list(rhythm[src])
            copied[m] = src
            continue
        scored = []
        for k in range(16):
            g = float(grid[m, k])
            if k % 4 == 0:
                s = g + 0.45 + (0.25 if k == 0 else 0.1 if k == 8 else 0)
            elif k % 2 == 0:
                if st['offbeats'] <= 0 or g < 0.35 * (1 - st['offbeats']) + 0.1:
                    continue
                s = g - 0.35 * (1 - st['offbeats'])
            else:
                if st['sixteenths'] <= 0 or g < 0.55 * (1 - st['sixteenths']) + 0.15:
                    continue
                s = g - 0.5 * (1 - st['sixteenths'])
            if g < 0.08 and not (k % 4 == 0 and rel > 0.3 and meter <= 6):
                continue
            scored.append((s + rng.random() * 0.05, k))
        n = _counts(loud, ref, m, target, measure_s)
        rhythm[m] = sorted(k for _, k in sorted(scored, reverse=True)[:max(0, n)])
    return rhythm, copied


def _slot_class(k):
    return 0 if k % 4 == 0 else 1 if k % 2 == 0 else 2          # beat, 8th off-beat, 16th


def _choose(p, grid_row, n, bias, allowed=None, rng=None):
    """n slots of one measure by the placement model's probabilities, each class (beat, 8th off-beat, 16th)
    weighted by exp(bias[class]); an off-beat or 16th only where the model gives it a chance or the onset grid
    has a hit, and never when its bias is -inf (the style asked for none)."""
    jitter = np.array([rng.random() for _ in range(16)]) * 1e-3 if rng else np.zeros(16)
    scored = []
    for k in range(16):
        if allowed is not None and k not in allowed:
            continue
        c = _slot_class(k)
        b = bias[c]
        if b == -np.inf:
            continue
        if allowed is None:
            if c == 0 and p[k] <= 0.02:
                continue
            if c and not (p[k] > 0.02 or (b > 0 and (p[k] > 0.005 or (grid_row is not None and grid_row[k] >= 0.3)))):
                continue
        scored.append((p[k] * np.exp(b) + jitter[k], k))
    scored.sort(reverse=True)
    return sorted(k for _, k in scored[:n])


def _bias_for(picks, st, explicit):
    """One bias per class for the whole chart: 0 (the placement model's own choice) unless the style asked for an
    off-beat or 16th share, then the bias that gives that share (bisection; -inf for a share of 0). picks(bias)
    returns the chart's slots for a bias, the way the generator will really lay them out (copied measures
    included). Same bias everywhere, so measures that sound alike still get the same rhythm and the steps stay
    where the music has something."""
    bias = [0.0, 0.0, 0.0]
    if 'offbeats' in explicit and float(st['offbeats']) <= 0 and 'sixteenths' not in explicit:
        bias[2] = -np.inf                  # "no off-beats" means quarter notes only, not 16ths in their place
    for c, key in ((1, 'offbeats'), (2, 'sixteenths')):
        if key not in explicit:
            continue
        want = float(st[key])
        if want <= 0:
            bias[c] = -np.inf
            continue

        def share(b):
            trial = list(bias)
            trial[c] = b
            ks = [k for row in picks(trial) for k in row]
            return sum(1 for k in ks if _slot_class(k) == c) / float(len(ks) or 1)
        direction = st.get(key + '_dir')
        if direction == 'atleast':         # the household's taste at this level: a floor, never fewer than the music gives
            if share(0.0) >= want:
                continue
        elif direction:
            natural = share(0.0)           # "fewer blue notes" never adds any; "more" always adds a few
            want = min(want, natural * 0.5) if direction == 'fewer' else (natural + 0.05 if natural >= want else want)
            if want <= 0:
                bias[c] = -np.inf
                continue
        lo, hi = -8.0, 8.0
        s_lo, s_hi = share(lo), share(hi)
        for _ in range(14):
            mid = (lo + hi) / 2.0
            s_mid = share(mid)
            if s_mid < want:
                lo, s_lo = mid, s_mid
            else:
                hi, s_hi = mid, s_mid
        # copied measures make the share move in steps: keep the side of the last step nearer the asked share
        bias[c] = lo if abs(s_lo - want) <= abs(s_hi - want) else hi
    return bias


def _rhythm_learned(an, probs, st, lo_m, hi_m, target, measure_s, rng, explicit=()):
    """Same step count per measure as the first version, on the slots the fitted model thinks likeliest (on
    held-out official songs this beat both the first version and the model's own expected counts). When the style
    asks for an off-beat or 16th share, one chart-wide bias gets it (_bias_for). A measure that sounds like an
    earlier one reuses its rhythm with the chance st['repeat']."""
    loud = np.array(an['loudness'], dtype=np.float32)
    grid = np.array(an['grid'], dtype=np.float32)
    same = an.get('same_as') or [-1] * len(probs)
    ref = float(np.percentile(loud[loud > 0], 90)) if (loud > 0).any() else 1.0
    ms = list(range(lo_m - 1, hi_m))
    ns = {m: _counts(loud, ref, m, target, measure_s) for m in ms}
    copied = {}
    for m in ms:
        src = same[m] if m < len(same) else -1
        if lo_m - 1 <= src < m and rng.random() < st['repeat']:
            copied[m] = copied.get(src, src)

    def lay_out(bias, r=None):
        out = {}
        for m in ms:
            out[m] = list(out[copied[m]]) if m in copied else \
                _choose(probs[m], grid[m] if m < len(grid) else None, ns[m], bias, rng=r)
        return out
    bias = _bias_for(lambda b: lay_out(b).values(), st, explicit)
    return lay_out(bias, rng), copied


def _rhythm_from(base_by_m, an, probs, st, lo_m, hi_m, target, measure_s, rng, up, explicit=()):
    """Rhythm built from another difficulty's chart. up: keep every step of the easier chart and add steps where
    the placement model wants them at this level; else keep the steps of the harder chart that this level would
    have, so the easier chart is a lighter version of the same motifs. Returns (rhythm of added slots, kept ticks)."""
    loud = np.array(an['loudness'], dtype=np.float32)
    grid = np.array(an['grid'], dtype=np.float32)
    ref = float(np.percentile(loud[loud > 0], 90)) if (loud > 0).any() else 1.0
    plan = []
    for m in range(lo_m - 1, hi_m):
        base_ticks = sorted(base_by_m.get(m, ()))
        base_slots = {(t % MEASURE) // 12 for t in base_ticks if t % 12 == 0}
        n = _counts(loud, ref, m, target, measure_s)
        p = probs[m] if probs is not None and m < len(probs) else np.full(16, 0.5)
        g = grid[m] if m < len(grid) else None
        if up:
            free = set(range(16)) - {(t % MEASURE) // 12 for t in base_ticks}
            plan.append((m, base_ticks, p, g, max(0, n - len(base_ticks)), free))
        else:
            plan.append((m, base_ticks, p, g, min(n, len(base_slots)), base_slots))
    bias = _bias_for(lambda b: [(_choose(p, g, n, b, allowed) if n else []) + ([] if not up else
                                [(t % MEASURE) // 12 for t in base_ticks if t % 12 == 0])
                                for _, base_ticks, p, g, n, allowed in plan], st, explicit)
    rhythm, fixed = {}, set()
    for m, base_ticks, p, g, n, allowed in plan:
        picked = _choose(p, g, n, bias, allowed, rng) if n else []
        if up:
            fixed.update(base_ticks)
            rhythm[m] = picked
        else:
            fixed.update(m * MEASURE + k * 12 for k in picked)
            rhythm[m] = []
    return rhythm, fixed


class MotifModel:
    """The arrow habits of a handful of measures (the player's recording, measures they point at, another
    difficulty of the song): how likely each next panel is after the last two, given the gap. The generator mixes
    it with the official-chart patterns (style 'follow'), so new measures dance like the ones given."""

    def __init__(self, notes):
        import labpatterns
        self.lp = labpatterns
        self.c = np.zeros((len(labpatterns.GAP_EDGES) + 1, 11, 11, 4), np.float32)
        rows = {}
        for n in notes:
            if n.kind != 'mine':
                rows[n.tick] = rows.get(n.tick, 0) | (1 << n.col)
        hist, last = [10, 10], None
        for t in sorted(rows):
            tok = labpatterns.token(rows[t])
            if tok is None:
                continue
            if tok < 4 and last is not None:
                self.c[labpatterns.gap_bucket(t - last), hist[-2], hist[-1], tok] += 1
            hist.append(tok)
            last = t
        self.steps = int(self.c.sum())

    def probs(self, gap, hist):
        h = ([10, 10] + list(hist))[-2:]
        g = self.lp.gap_bucket(gap)
        p = np.full(4, 0.25)
        for c in (self.c.sum(axis=(0, 1, 2)), self.c[g].sum(axis=(0, 1)), self.c[g, :, h[1]].sum(axis=0), self.c[g, h[0], h[1]]):
            n, types = c.sum(), (c > 0).sum()
            if n > 0:
                p = (c + types * p) / (n + types)
        return p


class ArrowPicker:
    """Chooses panels step by step. With learned patterns the next panel is drawn the way official charts at this
    level move after the last three arrows; only a column under a held freeze and (below level 8) quick Up/Down
    swaps are ruled out. Without patterns it is the first version: a two-foot model (which foot moves next,
    where each foot is, the panels it reaches without crossing over) with hand-set weights.
    turns: weight for Left-middle-Right turns within two beats (below 1 fewer, above 1 more; patterns only)."""

    def __init__(self, meter, st, rng, patterns=None, band=None, turns=1.0, crossovers=None, source=None):
        self.meter, self.st, self.rng, self.pat = meter, st, rng, patterns
        self.band, self.turns = band, turns
        self.crossovers = crossovers                # True/False when the style asks; None: by level
        self.source = source if source is not None and source.steps >= 8 else None
        self.variety = max(0.0, min(1.0, float(st.get('variety', 0.5))))
        self.jack_target = float(st['jacks'])
        self.dp = {(0, 3, None): 0.0}      # where the feet can be and how awkward getting there was (labfeet)
        self.jack_scale = st['jacks'] / max(0.01, style_defaults(meter)['jacks'])
        self.feet = {'L': 0, 'R': 3}
        self.foot = 'L' if rng.random() < 0.5 else 'R'          # the foot that moves next
        self.last_t, self.last_p, self.last_pitch = -10 ** 9, None, None
        self.hist, self.times = [], []
        self.held = {}                                            # column -> tick its freeze ends

    def _mover(self, t):
        held = [c for c, e in self.held.items() if e >= t]
        for c in held:
            for f in ('L', 'R'):
                if self.feet[f] == c:
                    return ('R' if f == 'L' else 'L'), held
        return self.foot, held

    def _turn(self, t, c):
        h = self.hist
        return len(h) >= 2 and h[-1] in (1, 2) and {h[-2], c} == {0, 3} and t - self.times[-2] <= 2 * TICKS

    def options(self, t, pitch_now=0):
        """[(panel, weight, is_jack)] for a single step at tick t."""
        gap = t - self.last_t
        foot, held = self._mover(t)
        if self.pat is not None:
            p = self.pat.probs(self.band, gap, self.hist)
            if self.source is not None:
                f = max(0.0, min(1.0, float(self.st.get('follow', 0.6))))
                p = (1.0 - f) * p + f * self.source.probs(gap, self.hist)
            quick = self.meter <= 7 and gap < TICKS and self.last_p in (1, 2)
            jack_w = self.jack_scale * self._jack_steer()
            out = []
            for c in range(4):
                if c in held or (quick and c == 3 - self.last_p):
                    continue
                jack = c == self.last_p
                w = float(p[c]) * (jack_w if jack else 1.0) * self._foot_factor(t, c, held) * self._variety(c)
                if self.turns != 1.0 and self._turn(t, c):
                    w *= self.turns
                out.append((c, w, jack))
            return self._pitch(out, pitch_now, 1.3) or [(self.feet[foot], 1.0, False)]
        other = self.feet['R' if foot == 'L' else 'L']
        opts = {0: 1.0, 1: 0.8, 2: 0.8} if foot == 'L' else {3: 1.0, 1: 0.8, 2: 0.8}
        if self.st['crossovers']:
            opts[3 if foot == 'L' else 0] = 0.15
        opts.pop(other, None)
        for c in held:
            opts.pop(c, None)
        if self.meter <= 7 and gap < TICKS and self.last_p in (1, 2):
            opts.pop(3 - self.last_p, None)                      # no quick Up/Down swaps at easier levels
        jack = self.last_p is not None and self.last_p not in held
        if gap < TICKS and self.last_p is not None and self.last_p in opts and len(opts) > 1:
            opts[self.last_p] *= 0.3
        out = [(c, w, False) for c, w in opts.items()]
        if jack and gap <= 2 * TICKS and self.st['jacks'] > 0:
            rest = sum(w for _, w, _ in out)
            share = min(0.95, self.st['jacks'])
            out = [(c, w * (1 - share) / rest, False) for c, w, _ in out] if rest else []
            out.append((self.last_p, share if out else 1.0, True))
        return self._pitch(out, pitch_now, 1.6) or [(self.feet[foot], 1.0, False)]

    def _singles(self, n):
        return [x for x in self.hist[-n:] if x < 4]

    def _jack_steer(self):
        """Keeps the chart's jack share near the style's: more willing to jack when it has had fewer than asked
        over the last couple of dozen steps, less when more."""
        s = self._singles(25)
        if len(s) < 6:
            return 1.0
        rate = sum(1 for a, b in zip(s, s[1:]) if a == b) / float(len(s) - 1)
        return float(min(4.0, max(0.25, np.exp(4.0 * (self.jack_target - rate)))))

    def _variety(self, c):
        """Holds back the dull choices, more with a higher style 'variety': continuing a back-and-forth between two
        panels (stronger the longer it has gone on), a panel used much more than the others lately, and a 4-step
        pattern used a moment ago. Official charts do all of these sometimes; the Lab's charts did them too often."""
        if self.variety <= 0:
            return 1.0
        k = 2.0 * self.variety
        s = self._singles(24)
        f = 1.0
        if len(s) >= 3 and s[-1] != s[-2] and c == s[-2]:
            run = 2
            while run < len(s) and s[-run - 1] == s[-run + 1] and s[-run - 1] != s[-run]:
                run += 1
            if run >= 3:
                f *= float(np.exp(-0.35 * k * (run - 2)))
        last = s[-16:]
        if len(last) >= 8:
            f *= ((len(last) / 4.0 + 1.0) / (last.count(c) + 1.0)) ** (0.5 * k)
        h = self.hist[-32:]
        if len(h) >= 4:
            g = tuple(h[-3:]) + (c,)
            occ = sum(1 for i in range(len(h) - 3) if tuple(h[i:i + 4]) == g)
            f *= (1.0 / (1.0 + occ)) ** (0.4 * k)
        return f

    def _pitch(self, out, pitch_now, nudge):
        """Up when the melody jumps up, Down when it drops (a nudge, not a rule)."""
        if not (pitch_now and self.last_pitch):
            return out
        rise = pitch_now - self.last_pitch
        return [(c, w * (nudge if (rise >= 3 and c == 2) or (rise <= -3 and c == 1) else 1.0), j) for c, w, j in out]

    def _dp_step(self, t, c, held):
        """The feet states after stepping on c at t (labfeet's costs), cheapest first-foot options only."""
        import labfeet
        gap = t - self.last_t
        new = {}
        for st, cost in self.dp.items():
            lp, rp, last = st
            for foot in ('L', 'R'):
                here = lp if foot == 'L' else rp
                if here in held and here != c:
                    continue
                dc, ns = labfeet._step_cost(st, foot, c, gap)
                if cost + dc < new.get(ns, 1e9):
                    new[ns] = cost + dc
        return new

    def _foot_factor(self, t, c, held):
        """How much to hold back a panel that can only be danced with a doublestep, a crossover (below level 8)
        or a footswitch (below level 10), per the charting guides; 1 when the feet have a clean way."""
        new = self._dp_step(t, c, held)
        if not new:
            return 0.05
        extra = min(new.values()) - min(self.dp.values())
        if extra >= 10:
            return 0.02
        if extra >= 4:
            # crossovers: none below 8; above, fewer than the patterns alone would pick, because the picker only
            # looks one step ahead and an unresolved crossover turns into a doublestep (tuned on held-out songs:
            # this brings doublesteps down to the official charts' rate). The style can ask for them or rule them out.
            if self.crossovers is True:
                return 0.6
            if self.crossovers is False:
                return 0.02
            return 0.05 if self.meter < 8 else 0.3 if self.meter < 13 else 0.5
        if extra >= 3:
            # footswitches: official charts have about 0.1 per 100 steps at levels 4-5 and 0.4 at 6-9; the picker made
            # twice that, and players called it out ("too many footswitches for a 5")
            if self.crossovers is True:
                return 0.6
            if self.meter < 8 or self.crossovers is False:
                return 0.05
            if self.meter < 10:
                return 0.15
        return 1.0

    def _dp_advance(self, t, cols):
        if len(cols) > 1:
            self.dp ={(min(cols), max(cols), None): min(self.dp.values()) if self.dp else 0.0}
            return
        held = [col for col, e in self.held.items() if e >= t]
        new = self._dp_step(t, cols[0], held)
        if new:
            best = min(new.values())
            self.dp = {k: v - best for k, v in new.items() if v - best < 30}

    def choose(self, t, pitch_now=0):
        c, jack = _weighted(self.rng, [((c, j), w) for c, w, j in self.options(t, pitch_now)])
        self.step(t, c, jack, pitch_now)
        return c

    def step(self, t, c, jack=False, pitch_now=0):
        self._dp_advance(t, [c])
        if not jack:
            foot, _ = self._mover(t)
            self.feet[foot] = c
            self.foot = 'R' if foot == 'L' else 'L'
        self.hist.append(c)
        self.times.append(t)
        self.last_t, self.last_p = t, c
        if pitch_now:
            self.last_pitch = pitch_now

    def observe(self, t, ps, pitch_now=0):
        """A row decided elsewhere (a jump, or a measure copied from earlier): follow where the feet went."""
        ps = tuple(sorted(ps))
        if len(ps) > 1:
            self._dp_advance(t, list(ps))
            self.feet = {'L': ps[0], 'R': ps[-1]}
            self.foot = 'L' if self.rng.random() < 0.5 else 'R'
            self.hist.append(4 + PAIRS.index(ps) if ps in PAIRS else 4)
            self.times.append(t)
            self.last_t, self.last_p = t, None
            return
        c = ps[0]
        if c == self.last_p:
            self.step(t, c, True, pitch_now)
            return
        self._dp_advance(t, [c])
        f = 'L' if c == 0 else 'R' if c == 3 else self._mover(t)[0]
        self.feet[f] = c
        self.foot = 'R' if f == 'L' else 'L'
        self.hist.append(c)
        self.times.append(t)
        self.last_t, self.last_p = t, c
        if pitch_now:
            self.last_pitch = pitch_now

    def hold(self, c, end_tick):
        self.held[c] = end_tick

    def jump(self, t):
        if self.pat is not None:
            p = self.pat.jump_probs(self.band, self.hist[-1] if self.hist else 10)
            pairs = [(PAIRS[i], float(p[i])) for i in range(len(PAIRS)) if PAIRS[i] != (1, 2) or self.meter >= 8]
        else:
            pairs = [((0, 3), 6), ((0, 1), 1), ((0, 2), 1), ((1, 3), 1), ((2, 3), 1)] + ([((1, 2), 0.5)] if self.meter >= 8 else [])
        ps = _weighted(self.rng, pairs)
        self.observe(t, ps)
        return ps



# share of official freezes with steps during them (the other foot taps), by level; measured on 915 official songs
_FREEZE_TAPS = [0, 0, 0, .05, .05, .13, .13, .15, .15, .18, .18, .18, .21, .21, .21, .19, .19, .19, .19]
USE_HELD = True


def _freezes(an, events, ticks, grid, loud, ref, total, st, meter):
    """{tick: length} for the steps that become freezes. Candidates: a step followed by a gap with no onsets in it
    (the music holds), or a step where a held note starts (labcues): in official charts a step on a held note is
    about 3 times as likely to be a freeze. Where the held note goes on under the next steps, the freeze keeps
    going and the other foot taps, for about the share of freezes official charts do that at this level.
    The best candidates win, up to the style's share of the steps."""
    holds = {}
    more = st['freezes'] > style_defaults(meter)['freezes']
    min_gap = TICKS if more or meter > 8 else TICKS * 3 // 2
    held = {}
    for tick, length in (an.get('held') or []) if USE_HELD else []:
        for d in (-12, 0, 12):
            held.setdefault(tick + d, length - d)
    cands, tap_cands = [], []
    for i, (t, m, k) in enumerate(events):
        nxt = ticks[i + 1] if i + 1 < len(ticks) else t + 4 * TICKS
        gap = nxt - t
        h = held.get(t)
        if gap >= min_gap:
            inner = [grid[t2 // MEASURE, (t2 % MEASURE) // 12] for t2 in range(t + 12, nxt, 12) if t2 // MEASURE < total]
            quiet = float(np.mean(inner)) if inner else 0.0
            if loud[m] / ref > 0.3 and (quiet < (0.65 if more else 0.5) or h):
                # release a 16th before the next step (half a beat at 5 and below, where feet need the time);
                # official freezes run a median 2 beats at levels 4-7 and 1 beat from 8
                length = gap - ((TICKS // 2 if meter <= 5 else TICKS // 4) if gap <= 2 * TICKS else TICKS)
                if h:
                    length = min(length, max(h, TICKS))
                cands.append((gap - quiet * TICKS + (3 * TICKS if h else 0), t, length))
        elif h and h >= TICKS and _FREEZE_TAPS[meter - 1] > 0 and loud[m] / ref > 0.3:
            tap_cands.append((h, t, min(h, 4 * TICKS)))
    want = int(round(len(events) * st['freezes']))
    with_taps = int(round(want * _FREEZE_TAPS[meter - 1] * (1.5 if more else 1.0)))
    tap_cands.sort(reverse=True)
    picked = tap_cands[:with_taps]
    cands.sort(reverse=True)
    picked += cands[:max(0, want - len(picked))]
    for _, t, length in picked:
        holds[t] = max(12, length // 12 * 12)
    return holds


def _style(meter, style):
    """The level's defaults with the asked values on top (numbers as floats, crossovers as given)."""
    st = style_defaults(meter)
    for k, v in (style or {}).items():
        if k not in st or v is None:
            continue
        if isinstance(st[k], bool):
            b = _as_bool(v)
            if b is not None:
                st[k] = b
        elif isinstance(st[k], str):
            st[k] = str(v)
        else:
            try:
                st[k] = float(v)
            except (TypeError, ValueError):
                pass
    return st


def generate(project, chart, style=None, seed=None, m_from=None, m_to=None, base=None, source=None):
    """Replace the notes of `chart` (or only measures m_from..m_to) with a generated pattern. Returns a summary string.
    base: another difficulty's LChart to build from (harder: keep all its steps and add; easier: keep the ones this
    level would have; its arrows stay). source: notes whose arrow habits the new arrows follow (style 'follow')."""
    import labpatterns
    if not project.ensure_grid():
        raise ValueError('the rhythm grid is being read for this timing; try again in a moment')
    an = project.analysis
    if not an:
        raise ValueError('the song has not been analysed yet')
    meter = max(1, min(19, chart.meter))
    st = _style(meter, style)
    explicit = {k for k, v in (style or {}).items() if v is not None}
    if 'offbeats' not in explicit and st['offbeats'] >= _EIGHTHS[meter - 1] + 0.02:
        # this machine's favourite charts use more blue 8ths at this level than official ones (labpatterns.taste):
        # at least that share, more where the music calls for it
        st = dict(st, offbeats_dir=st.get('offbeats_dir') or 'atleast')
        explicit = explicit | {'offbeats'}
    crossovers = _as_bool((style or {}).get('crossovers')) if (style or {}).get('crossovers') is not None else None
    if seed is None:
        seed = zlib.crc32(('%s|%s|%d|%d' % (project.title, chart.diff, meter, project.gen_count)).encode('utf-8'))
    rng = random.Random(seed)
    grid = np.array(an['grid'], dtype=np.float32)
    loud = np.array(an['loudness'], dtype=np.float32)
    pitch = an.get('pitch') or []
    total = len(grid)
    lo_m = max(1, m_from or 1)
    hi_m = min(total, m_to or total)
    measure_s = 4 * 60.0 / project.bpm
    ref = float(np.percentile(loud[loud > 0], 90)) if (loud > 0).any() else 1.0
    target = STEPS_PER_S.get(meter, 8.0) * max(0.2, st['density'])
    a_tick, b_tick = (lo_m - 1) * MEASURE, hi_m * MEASURE

    # 1) rhythm per measure, as 16th slots 0..15 (plus, when building from another chart, its steps that stay)
    st['_from'], st['_to'] = lo_m, hi_m
    probs = slot_probs(an, chart.diff, meter, st) if PLACEMENT == 'learned' else None
    fixed_rows, fixed_holds = {}, {}
    copied = {}
    if base is not None:
        up = base.meter <= meter
        base_by_m = {}
        for n in base.notes:
            if n.kind != 'mine' and a_tick <= n.tick < b_tick:
                base_by_m.setdefault(n.tick // MEASURE, set()).add(n.tick)
        rhythm, keep_ticks = _rhythm_from(base_by_m, an, probs, st, lo_m, hi_m, target, measure_s, rng, up, explicit)
        for n in base.notes:
            if n.kind == 'mine' or n.tick not in keep_ticks:
                continue
            fixed_rows.setdefault(n.tick, []).append(n.col)
            if n.kind in ('hold', 'roll'):
                fixed_holds[(n.tick, n.col)] = (n.kind, n.length)
        if source is None:
            source = [n for n in base.notes if a_tick <= n.tick < b_tick]
    elif probs is not None:
        rhythm, copied = _rhythm_learned(an, probs, st, lo_m, hi_m, target, measure_s, rng, explicit)
    else:
        rhythm, copied = _rhythm_onsets(an, st, meter, lo_m, hi_m, target, measure_s, rng)

    events = []                   # [tick, measure, slot]
    for m in sorted(rhythm):
        events += [[m * MEASURE + k * 12, m, k] for k in rhythm[m] if m * MEASURE + k * 12 not in fixed_rows]
    events += [[t, t // MEASURE, (t % MEASURE) // 12] for t in fixed_rows]
    events.sort()
    ticks = [e[0] for e in events]
    new_events = [e for e in events if e[0] not in fixed_rows]

    # 2) freezes, 3) jumps on the strongest downbeats (counting what a base chart already has)
    holds = _freezes(an, events, ticks, grid, loud, ref, total, st, meter)
    holds = {t: v for t, v in holds.items() if t not in fixed_rows}
    if fixed_rows:
        have = len(fixed_holds)
        want = int(round(len(events) * st['freezes']))
        holds = dict(sorted(holds.items(), key=lambda kv: -kv[1])[:max(0, want - have)])
    jumps = set()
    if st['jumps'] > 0:
        need = int(round(st['jumps'] * len(events))) - sum(1 for cols in fixed_rows.values() if len(cols) > 1)
        space = TICKS if meter <= 5 else TICKS // 2
        cands = sorted(((grid[m, k], t) for i, (t, m, k) in enumerate(events)
                        if k in (0, 8) and t not in holds and t not in fixed_rows
                        and (i == 0 or t - ticks[i - 1] >= space) and (i + 1 == len(ticks) or ticks[i + 1] - t >= space)),
                       reverse=True)
        jumps = {t for _, t in cands[:max(0, need)]}

    # 4) arrows: official-chart patterns through a two-foot model, kept varied, following what it was given to learn
    pat = labpatterns.current() if ARROWS == 'patterns' else None
    band = labpatterns.band_of(labpatterns.level_of_density(target)) if pat is not None else None
    turns = {True: 2.0, False: 0.1}.get(crossovers, 1.0)    # only when asked for
    learn = MotifModel(source) if source else None
    feet = ArrowPicker(meter, st, rng, pat, band, turns, crossovers, learn)
    arrows = {}
    mode = {}                     # copied measure -> 'exact' / 'mirror' / 'fresh' arrows
    for t, m, k in events:
        p_now = pitch[m][k] if pitch and m < len(pitch) and k < len(pitch[m]) else 0
        if t in fixed_rows:
            cols = tuple(sorted(fixed_rows[t]))
            held = [c for c, e in feet.held.items() if e >= t]
            if base is not None and not up and len(cols) == 1 and (cols[0] in held or feet._foot_factor(t, cols[0], held) < 0.2):
                c = feet.choose(t, p_now)                 # a step left awkward by the ones taken out: choose again
                arrows[t] = (c,)
                if (t, cols[0]) in fixed_holds:
                    fixed_holds[(t, c)] = fixed_holds.pop((t, cols[0]))
                    feet.hold(c, t + fixed_holds[(t, c)][1])
                continue
            arrows[t] = cols
            feet.observe(t, cols, p_now)
            for c in cols:
                if (t, c) in fixed_holds and len(cols) == 1:
                    feet.hold(c, t + fixed_holds[(t, c)][1])
            continue
        if m in copied:
            if m not in mode:
                r = rng.random()
                mode[m] = ('mirror' if rng.random() < st['mirror_repeats'] else 'exact') if r < st['motif_repeat'] else 'fresh'
            src_t = copied[m] * MEASURE + (t - m * MEASURE)
            if mode[m] != 'fresh' and src_t in arrows:
                ps = arrows[src_t]
                if mode[m] == 'mirror':
                    ps = tuple(sorted(3 - p for p in ps))
                held = [c for c, e in feet.held.items() if e >= t]
                if not any(p in held for p in ps):
                    arrows[t] = ps
                    feet.observe(t, ps, p_now)
                    if t in holds and len(ps) == 1:
                        feet.hold(ps[0], t + holds[t])
                    continue
        if t in jumps:
            arrows[t] = feet.jump(t)
            continue
        c = feet.choose(t, p_now)
        arrows[t] = (c,)
        if t in holds:
            # a new freeze ends before a kept step of the other chart in its column (it would swallow that step)
            nxt = min((f for f, cols in fixed_rows.items() if f > t and c in cols), default=None)
            if nxt is not None and t + holds[t] >= nxt:
                length = (nxt - t - 12) // 12 * 12
                if length >= 12:
                    holds[t] = length
                else:
                    del holds[t]
            if t in holds:
                feet.hold(c, t + holds[t])

    chart.notes = [n for n in chart.notes if not a_tick <= n.tick < b_tick]
    swung = bool(an.get('swung'))

    def sw(t):
        """In a swung song an off-beat 8th sounds at 2/3 of the beat: write it on the triplet."""
        return t + 8 if swung and t % TICKS == TICKS // 2 else t
    for t, ps in arrows.items():
        for p in ps:
            if (t, p) in fixed_holds and len(ps) == 1:
                kind, length = fixed_holds[(t, p)]
                chart.notes.append(LNote(t, p, kind, length))
            elif t in holds and len(ps) == 1:
                chart.notes.append(LNote(sw(t), p, 'hold', max(12, sw(t + holds[t]) - sw(t))))
            else:
                chart.notes.append(LNote(sw(t) if t not in fixed_rows else t, p))
    if st['mines'] > 0:
        for t, ps in list(arrows.items()):
            if len(ps) == 1 and rng.random() < st['mines'] * 0.2:
                col = rng.choice([c for c in range(4) if c != ps[0]])
                mt = t + TICKS // 2
                if not any(n.tick == mt for n in chart.notes):
                    chart.notes.append(LNote(mt, col, 'mine'))
    _fix_overlaps(chart)
    project.gen_count += 1
    s = chart.stats(project.bpm)
    where = 'measures %d-%d' % (lo_m, hi_m) if (m_from or m_to) else 'the whole song'
    how = []
    if base is not None:
        how.append('built from %s %d (%s)' % (simfile.DIFF_NAMES.get(base.diff, base.diff), base.meter,
                                              'all its steps kept' if up else 'its steps thinned'))
    if learn is not None and learn.steps >= 8 and base is None:
        how.append('arrows following %d steps given as a model' % learn.steps)
    if probs is not None:
        how.append('steps placed by the model fitted on official charts')
    if pat is not None:
        how.append('arrows from %s' % pat.source)
    v = chart_variety([n for n in chart.notes if a_tick <= n.tick < b_tick])
    vtxt = (', jacks %.0f%%, measures repeating arrows %.0f%%' % (v['jack%'], v['arrow repeat%'])) if v else ''
    plays = labpatterns.level_of_density(s.get('steps_per_s', 0)) if s.get('steps_per_s') else meter
    if abs(plays - meter) >= 2:
        vtxt += ' (the step rate is more like level %d)' % plays
    return 'generated %s %d over %s: %d steps, %d jumps, %d freezes, %.1f steps/s, 8th off-beats %d%%%s%s' % (
        simfile.DIFF_NAMES.get(chart.diff, chart.diff), chart.meter, where, s['steps'], s.get('jumps', 0),
        s.get('freezes', 0), s.get('steps_per_s', 0), s.get('eighths_pct', 0), vtxt,
        (' (%s)' % '; '.join(how)) if how else '')


def _weighted(rng, items):
    total = sum(w for _, w in items)
    r = rng.random() * total
    for v, w in items:
        r -= w
        if r <= 0:
            return v
    return items[-1][0]


def _fix_overlaps(chart):
    chart.sort()
    keep = []
    for n in chart.notes:
        if any(k.col == n.col and k.tick <= n.tick <= k.end for k in keep[-12:]):
            continue
        keep.append(n)
    chart.notes = keep


# ---------------------------------------------------------------------------- transforms

def transform(chart, op, m_from, m_to):
    notes = chart.in_measures(m_from, m_to)
    swap = {'mirror': {0: 3, 3: 0, 1: 2, 2: 1}, 'flip_lr': {0: 3, 3: 0}, 'flip_ud': {1: 2, 2: 1}}
    if op in swap:
        for n in notes:
            n.col = swap[op].get(n.col, n.col)
    elif op == 'remove_jumps':
        rows = {}
        for n in notes:
            if n.kind != 'mine':
                rows.setdefault(n.tick, []).append(n)
        drop = {id(n) for row in rows.values() if len(row) > 1 for n in row[1:]}
        chart.notes = [n for n in chart.notes if id(n) not in drop]
    elif op == 'remove_freezes':
        for n in notes:
            if n.kind in ('hold', 'roll'):
                n.kind, n.length = 'tap', 0
    elif op == 'remove_mines':
        ids = {id(n) for n in notes if n.kind == 'mine'}
        chart.notes = [n for n in chart.notes if id(n) not in ids]
    elif op == 'remove_offbeats':
        ids = {id(n) for n in notes if n.tick % TICKS}
        chart.notes = [n for n in chart.notes if id(n) not in ids]
    elif op == 'remove_16ths':
        ids = {id(n) for n in notes if n.tick % (TICKS // 2)}
        chart.notes = [n for n in chart.notes if id(n) not in ids]
    else:
        raise ValueError('unknown transform "%s"' % op)
    _fix_overlaps(chart)


# ---------------------------------------------------------------------------- repeats and "in my style"

def _norm_words(text):
    return ' '.join(re.sub(r'[^a-z0-9]+', ' ', text.lower()).split())


def find_repeats(project, m_from, m_to):
    """Where the passage m_from..m_to (1-based) comes back: [(first measure, why)], not overlapping it.
    Lyrics first: the first line sung in the passage, sung again. Otherwise how the measures sound: note onsets,
    rhythm and pitch content per measure (labcues), block by block."""
    import difflib
    project.ensure_grid()
    an = project.analysis or {}
    total = max(an.get('measures') or 0, 1)
    n = m_to - m_from + 1
    a, b = (m_from - 1) * MEASURE, m_to * MEASURE
    out, taken = [], [(m_from, m_to)]

    def free(start):
        return start >= 1 and start + n - 1 <= total and all(start + n - 1 < x or start > y for x, y in taken)

    lines = [(project.tick_of_time(t), w) for t, w in ((project.lyrics or {}).get('lines') or [])]
    src = [(t, w) for t, w in lines if a - TICKS <= t < b - TICKS]
    if src:
        # the passage is sung: it repeats where its first line is sung again (and nowhere else, even if the
        # backing track sounds the same)
        t0, w0 = src[0]
        key = _norm_words(w0)
        for t, w in lines:
            if abs(t - t0) < MEASURE or difflib.SequenceMatcher(None, _norm_words(w), key).ratio() < 0.85:
                continue
            start = m_from + int(round((t - t0) / float(MEASURE)))
            if free(start):
                out.append((start, 'the lyric "%s" again' % w))
                taken.append((start, start + n - 1))
        return sorted(out)
    feats = []
    for key, weight in (('notes', 1.0), ('grid', 0.7), ('chroma', 1.2)):
        x = np.array(an.get(key) or [], np.float32)
        if len(x) >= total:
            x = x[:total]
            x = x / (np.linalg.norm(x, axis=1, keepdims=True) + 1e-6) * weight
            feats.append(x)
    if not feats or m_to > total:
        return []
    f = np.concatenate(feats, axis=1)
    f /= np.linalg.norm(f, axis=1, keepdims=True) + 1e-6
    loud = np.array(an.get('loudness') or [1] * total, np.float32)[:total]
    src_f = f[m_from - 1:m_to]
    cands = []
    for start in range(1, total - n + 2):
        if abs(start - m_from) < n:
            continue
        sim = float(np.mean(np.sum(src_f * f[start - 1:start - 1 + n], axis=1)))
        if loud[start - 1:start - 1 + n].max() > 0.05:
            cands.append((sim, start))
    cands.sort(reverse=True)
    floor = max(0.8, cands[0][0] - 0.07) if cands else 1.0     # close to the best match (tuned on a chant)
    for sim, start in cands:
        if sim < floor:
            break
        if free(start):
            out.append((start, 'sounds alike (%.0f%%)' % (sim * 100)))
            taken.append((start, start + n - 1))
    return sorted(out)


def copy_measures(chart, m_from, m_to, dest, mirror=False):
    shift = (dest - m_from) * MEASURE
    src = [n.copy() for n in chart.in_measures(m_from, m_to)]
    span_a, span_b = (dest - 1) * MEASURE, (dest + m_to - m_from) * MEASURE
    chart.notes = [n for n in chart.notes if not span_a <= n.tick < span_b]
    for n in src:
        n.tick += shift
        if mirror:
            n.col = 3 - n.col
        chart.notes.append(n)
    _fix_overlaps(chart)


def style_of(chart, bpm, m_from, m_to):
    """Generator style values that match measures m_from..m_to of a chart (for "fill the rest like this")."""
    part = LChart(chart.diff, chart.meter, '', chart.in_measures(m_from, m_to))
    rows = {}
    for n in part.notes:
        if n.kind != 'mine':
            rows.setdefault(n.tick, []).append(n)
    ticks = sorted(rows)
    if len(ticks) < 4:
        return {}
    meter = max(1, min(19, chart.meter))
    secs = (m_to - m_from + 1) * 4 * 60.0 / bpm
    singles = [rows[t][0].col for t in ticks if len(rows[t]) == 1]
    base = style_defaults(meter)
    eighths = sum(1 for t in ticks if t % TICKS == TICKS // 2) / len(ticks)
    sixteenths = sum(1 for t in ticks if t % (TICKS // 2)) / len(ticks)
    style = {'density': round(max(0.3, min(2.5, len(ticks) / secs / STEPS_PER_S[meter] / 0.85)), 2),
             'jumps': round(sum(1 for t in ticks if len(rows[t]) > 1) / len(ticks), 3),
             'freezes': round(sum(1 for n in part.notes if n.kind in ('hold', 'roll')) / len(ticks), 3),
             'jacks': round(sum(1 for x, y in zip(singles, singles[1:]) if x == y) / max(1, len(singles) - 1), 3)}
    if eighths > 0.02 or base['offbeats'] > 0:
        style['offbeats'] = round(eighths, 3)
    if sixteenths > 0.02 or base['sixteenths'] > 0:
        style['sixteenths'] = round(sixteenths, 3)
    return style


def fill_from(project, chart, m_from, m_to, everything=False):
    """Free mode: measures m_from..m_to are the player's (recorded or written). Copy them wherever that music
    comes back, then generate the empty measures (every other measure with everything=True, except ones the
    player recorded) in the same style: density, jumps, freezes, jacks, off-beats. Returns a summary line."""
    project.ensure_grid()
    total = max((project.analysis or {}).get('measures') or 0, chart.last_measure(), m_to)
    keep = [(m_from, m_to)] + [tuple(r) for r in (getattr(project, 'recorded', None) or [])]
    used = {n.tick // MEASURE + 1 for n in chart.notes}
    copied = []
    for start, why in find_repeats(project, m_from, m_to):
        span = range(start, start + m_to - m_from + 1)
        if not everything and any(m in used for m in span):
            continue                                        # don't write over measures that already have steps
        copy_measures(chart, m_from, m_to, start)
        keep.append((start, start + m_to - m_from))
        copied.append('%d (%s)' % (start, why))
    if not everything:
        keep += [(m, m) for m in used]
    style = style_of(chart, project.bpm, m_from, m_to)
    gaps, m = [], 1
    for a, b in sorted(keep) + [(total + 1, total + 1)]:
        if m < a:
            gaps.append((m, a - 1))
        m = max(m, b + 1)
    learn = [n.copy() for n in chart.in_measures(m_from, m_to)]      # the player's arrows: new measures dance like them
    for a, b in gaps:
        saved = [n for n in chart.notes if not (a - 1) * MEASURE <= n.tick < b * MEASURE]
        generate(project, chart, style, None, a, b, source=learn)
        chart.notes = saved + [n for n in chart.notes if (a - 1) * MEASURE <= n.tick < b * MEASURE]
        _fix_overlaps(chart)
    return 'kept measures %d-%d as the model (rhythm style and arrow habits)%s; generated %s in that style (%s)' % (
        m_from, m_to, ', copied to ' + ', '.join(copied) if copied else '',
        ', '.join('%d-%d' % g for g in gaps) or 'nothing else',
        ', '.join('%s %s' % (k, v) for k, v in style.items()))


# ---------------------------------------------------------------------------- actions (from the AI)

ACTION_HELP = """\
{"do":"generate","difficulty":"Easy","meter":5}
{"do":"generate","difficulty":"Easy","meter":5,"adjust":{"holds":"more","crossovers":"avoid"}}
{"do":"generate","difficulty":"Challenge","meter":15,"base":"Hard"}
{"do":"generate","difficulty":"Easy","meter":5,"from_measure":20,"to_measure":40,"like_measures":[9,12]}
    builds a chart from the song's analysed rhythm, placing steps where official charts at that level would.
    Everything but difficulty is optional; meter is the level the player asked for. adjust says what the player
    wants changed, in words the generator turns into amounts that fit the level: steps, holds, jumps, jacks,
    blue_notes (8th off-beats), sixteenths, mines: "more" / "fewer" / "none"; variety: "more" / "less" ("less" =
    more repeated patterns); crossovers (also footswitches): "allow" / "avoid"; follow: which part of the music
    the steps follow, "vocals" / "instruments" / "melody" (both) / "drums" / "mix" (from/to for one section).
    Prefer adjust over style; a
    style number only when the player gives one ("20% jumps"), e.g. "style":{"jumps":0.2}. Styles are kept
    within what the chart's level can be.
    base (only when building from another difficulty): a harder chart keeps every step of the easier base chart
    and adds more, an easier chart keeps the steps of the harder one this level would have; both keep its arrows,
    so motifs carry across difficulties. like_measures [a, b] (of like_difficulty, default the chart being
    generated, read before it is replaced): new arrows move the way those measures do. Style values are SHARES OF
    THE STEPS and the generator holds them: offbeats = 8th-note off-beats (blue arrows), sixteenths (yellow), jumps,
    freezes, jacks (the same arrow again). density multiplies the level's usual step rate. repeat 0-1: measures
    that sound alike reuse the rhythm; motif_repeat 0-1: they also reuse the arrows (low = new arrows on the same
    rhythm; official charts rarely repeat a whole measure of arrows); mirror_repeats: share of reused arrows that
    come back mirrored. variety 0-1 (default 0.5): higher avoids back-and-forth on two panels, overused panels and
    repeated patterns harder. follow 0-1: how closely arrows copy like_measures / base / the player's recording.
    crossovers: true allows crossovers and footswitches, false rules them out (default: by level). mines 0-1.
{"do":"add","measure":20,"notes":"1 LR | 3 L~2"}
    adds arrows to a measure, keeping what is there (panels are only L, D, U, R; a jump is two letters like LR)
{"do":"remove","measure":20,"notes":"2 D | 4 U"}
    removes those arrows
{"do":"write","measure":12,"notes":"1 L | 2 D | 2.5 U | 3 LR | 4 R~2"}
    replaces one measure with exactly these notes ("-" empties it)
{"do":"clear","from_measure":a,"to_measure":b}
{"do":"copy","from_measure":a,"to_measure":b,"to":c,"mirror":false}    copies measures a-b so they start at measure c
{"do":"repeat","from_measure":a,"to_measure":b,"mirror":false}
    copies measures a-b to every place that passage comes back (the same lyric line sung again, else measures that
    sound alike); the log says where. Use it for motifs that must repeat every time a lyric or riff returns.
{"do":"fill_from","from_measure":a,"to_measure":b,"all":false}
    keeps measures a-b (the player's own steps), copies them onto their repeats and generates the empty measures
    in the same style ("all":true regenerates every other measure too, except ones the player recorded)
{"do":"transform","op":"mirror|flip_lr|flip_ud|remove_jumps|remove_freezes|remove_mines|remove_offbeats|remove_16ths","from_measure":a,"to_measure":b}
{"do":"chart","difficulty":"Medium","meter":7}      switch to (or create) that difficulty; meter optional
{"do":"set_meter","meter":6}
{"do":"delete_chart","difficulty":"Hard"}
{"do":"set_song","bpm":128.0,"title":"...","artist":"..."}   any subset (no offset: see below)
{"do":"shift_beats","beats":0.5}
    moves the beat grid, and every arrow that is not in a measure the player recorded, EARLIER in the music by
    that many beats (0.5 = half a beat, 2 = half a measure; negative = later). Recorded arrows stay on the
    music. Only for what the player hears ("the arrows are half a beat behind"), never for playtest timing.
{"do":"sync_grid"}
    applies GRID CHECK's measured correction exactly (only when it is confident and 15 ms or more): every arrow
    and the grid move together onto the music. Never pick a number of milliseconds yourself.
{"do":"split_grid","at_measure":31,"seconds":-0.25}
    a grid break: from the start of that measure the music's beat grid is that many seconds later (> 0, a
    pause) or earlier (< 0) than before, as GRID CHECK reports for mashups and edited songs; the chart pauses
    (a STOP) or jumps ahead (a WARP) there so the arrows after it stay on the beat. "beats":-0.5 instead of
    seconds is allowed. Use it only after the player confirms the break by ear.
{"do":"show","from_measure":a,"to_measure":b}       see measures that were left out of the digest"""


def apply_actions(project, current_diff, actions):
    """Run AI actions. Returns (log lines, current difficulty, extra text for the AI to see next turn)."""
    log, extra = [], []
    diff = current_diff
    edits = ('generate', 'write', 'add', 'remove', 'clear', 'copy', 'repeat', 'fill_from', 'transform', 'set_meter', 'delete_chart')
    for act in actions or []:
        if not isinstance(act, dict):
            continue
        do = str(act.get('do', '')).lower()
        chart = project.chart(diff)
        if do in edits:
            try:
                target = _norm_diff(act.get('difficulty')) if do in ('generate', 'delete_chart') and act.get('difficulty') else diff
            except ValueError:
                target = diff
            if target in (getattr(project, 'locked', None) or []):
                log.append('ignored %s: %s is kept as it is (the player locked it); ask them to unlock it in the editor '
                           'if it should change' % (do, simfile.DIFF_NAMES.get(target, target)))
                continue
        try:
            def rng_of(default_all=True):
                last = max((chart.last_measure() if chart else 0), len((project.analysis or {}).get('grid') or []), 1)
                a = int(act.get('from_measure') or act.get('measure') or 1)
                b = int(act.get('to_measure') or act.get('measure') or last)
                return max(1, min(a, b)), max(a, b)
            if do in ('add', 'remove', 'write') and chart is None:
                chart = project.get_or_add(diff)
            if do == 'chart':
                d = _norm_diff(act.get('difficulty'))
                chart = project.get_or_add(d, act.get('meter'))
                if act.get('meter'):
                    chart.meter = int(act['meter'])
                diff = d
                log.append('switched to %s %d' % (simfile.DIFF_NAMES[d], chart.meter))
            elif do == 'generate':
                d = _norm_diff(act.get('difficulty') or diff)
                like = None
                if act.get('like_measures'):
                    lm = act['like_measures']
                    la, lb = (int(lm[0]), int(lm[-1])) if isinstance(lm, (list, tuple)) else (int(lm), int(lm))
                    src = project.chart(_norm_diff(act.get('like_difficulty') or d))
                    like = [n.copy() for n in src.in_measures(min(la, lb), max(la, lb))] if src else []
                    if not like:
                        raise ValueError('like_measures %d-%d have no arrows to learn from' % (la, lb))
                base, notes = None, []
                if act.get('base'):
                    bd = _norm_diff(act['base'])
                    if bd == d:
                        notes.append('built from scratch: base was the same difficulty')
                    else:
                        base = project.chart(bd)
                        if base is None or not base.notes:
                            raise ValueError('there is no %s chart to build from' % simfile.DIFF_NAMES[bd])
                chart = project.get_or_add(d, act.get('meter'))
                if act.get('meter'):
                    chart.meter = max(1, min(19, int(act['meter'])))
                diff = d
                a = act.get('from_measure')
                b = act.get('to_measure')
                adj = act.get('adjust')
                if adj and not isinstance(adj, dict):
                    notes.append('could not read adjust %r (use {"holds": "more"})' % (adj,))
                adj = adj if isinstance(adj, dict) else {}
                style, unknown = resolve_style(chart.meter, act.get('style') if isinstance(act.get('style'), dict) else {},
                                               adj, current_shares(chart, project.bpm))
                style, held = clamp_style(chart.meter, style)
                if unknown:
                    notes.append('did not understand adjust %s' % ', '.join(unknown))
                if held:
                    notes.append('kept within level %d: %s' % (chart.meter, ', '.join(held)))
                if adj:
                    notes.insert(0, 'adjusted: %s' % ', '.join('%s %s' % kv for kv in adj.items()))
                line = generate(project, chart, style, act.get('seed'), int(a) if a else None, int(b) if b else None,
                                base=base, source=like)
                log.append(line + ('; %s' % '; '.join(notes) if notes else ''))
            elif chart is None:
                log.append('skipped %s: make a chart first' % do)
            elif do == 'write':
                m = int(act['measure'])
                notes = parse_measure_text(act.get('notes', ''), m)
                chart.notes = [n for n in chart.notes if not (m - 1) * MEASURE <= n.tick < m * MEASURE]
                chart.notes += notes
                _fix_overlaps(chart)
                log.append('wrote measure %d (%d arrows)' % (m, len(notes)))
            elif do == 'add':
                m = int(act['measure'])
                notes = parse_measure_text(act.get('notes', ''), m)
                for n in notes:
                    chart.place(n)
                log.append('added %d arrows in measure %d' % (len(notes), m))
            elif do == 'remove':
                m = int(act['measure'])
                gone = {(n.tick, n.col) for n in parse_measure_text(act.get('notes', ''), m)}
                before = len(chart.notes)
                chart.notes = [n for n in chart.notes if (n.tick, n.col) not in gone]
                log.append('removed %d arrows in measure %d' % (before - len(chart.notes), m))
            elif do == 'clear':
                a, b = rng_of()
                chart.notes = [n for n in chart.notes if not (a - 1) * MEASURE <= n.tick < b * MEASURE]
                log.append('cleared measures %d-%d' % (a, b))
            elif do == 'copy':
                a, b = rng_of()
                dest = int(act['to'])
                shift = (dest - a) * MEASURE
                src = [n.copy() for n in chart.in_measures(a, b)]
                span_a, span_b = (dest - 1) * MEASURE, (dest + b - a) * MEASURE
                chart.notes = [n for n in chart.notes if not span_a <= n.tick < span_b]
                for n in src:
                    n.tick += shift
                    if act.get('mirror'):
                        n.col = 3 - n.col
                    chart.notes.append(n)
                _fix_overlaps(chart)
                log.append('copied measures %d-%d to %d' % (a, b, dest))
            elif do == 'repeat':
                a, b = rng_of()
                spots = find_repeats(project, a, b)
                for start, why in spots:
                    copy_measures(chart, a, b, start, bool(act.get('mirror')))
                log.append('repeated measures %d-%d at %s' % (a, b, ', '.join('%d (%s)' % s for s in spots))
                           if spots else 'found no repeat of measures %d-%d' % (a, b))
            elif do == 'fill_from':
                a, b = rng_of()
                log.append(fill_from(project, chart, a, b, bool(act.get('all'))))
            elif do == 'transform':
                a, b = rng_of()
                transform(chart, str(act.get('op')), a, b)
                log.append('%s on measures %d-%d' % (act.get('op'), a, b))
            elif do == 'set_meter':
                chart.meter = max(1, min(20, int(act['meter'])))
                log.append('level set to %d' % chart.meter)
            elif do == 'delete_chart':
                d = _norm_diff(act.get('difficulty') or diff)
                project.charts = [c for c in project.charts if c.diff != d]
                log.append('deleted the %s chart' % simfile.DIFF_NAMES[d])
                if d == diff:
                    diff = project.charts[0].diff if project.charts else 'Easy'
            elif do == 'show':
                a, b = rng_of()
                extra.append('\n'.join('m%d: %s' % (m, measure_text(chart, m)) for m in range(a, b + 1)))
                log.append('looked at measures %d-%d' % (a, b))
            elif do == 'set_song':
                done = []
                if 'bpm' in act:
                    project.retime(bpm=float(act['bpm']), keep='grid')
                    done.append('bpm set to %.2f (arrows stay on their beats; rhythm grid re-read)' % project.bpm)
                if 'offset' in act:
                    log.append('ignored offset %s: the assistant does not set the offset in seconds. Use shift_beats when the '
                               'player hears the arrows half a beat, a beat or half a measure off, or sync_grid when GRID CHECK '
                               'shows a confident error' % act['offset'])
                for k in ('title', 'artist'):
                    if act.get(k):
                        setattr(project, k, str(act[k])[:120])
                        done.append('%s set' % k)
                if done:
                    log.append('; '.join(done))
            elif do == 'shift_beats':
                beats = float(act.get('beats', 0))
                if abs(beats * 4 - round(beats * 4)) > 1e-6 or not 0 < abs(beats) <= 16:
                    raise ValueError('beats must be a multiple of 0.25 (0.5 = half a beat, 2 = half a measure)')
                before = project.offset
                moved = project.retime(offset=project.offset + beats * 60.0 / project.bpm, keep='recorded')
                rec = ', '.join('%d-%d' % tuple(r) for r in (project.recorded or []))
                log.append('moved the beat grid %g beat%s so the arrows come %s (offset %.3f -> %.3f)%s; other arrows moved with '
                           'the grid; rhythm grid re-read' % (abs(beats), '' if abs(beats) == 1 else 's', 'EARLIER' if beats > 0 else 'LATER',
                                                              before, project.offset,
                                                              '; recorded measures %s kept on the music (%d arrows re-ticked)' % (rec, moved) if rec else ''))
            elif do == 'sync_grid':
                sync = project.check_grid(chart)
                if sync is None:
                    log.append('ignored sync_grid: the song has not been analysed yet')
                elif not sync.get('confident'):
                    log.append('ignored sync_grid: GRID CHECK is not confident (%+d ms); ask the player to check by ear' % sync.get('lag_ms', 0))
                elif abs(sync.get('lag_ms', 0)) < 15:
                    log.append('ignored sync_grid: the chart is already in sync (%+d ms)' % sync['lag_ms'])
                else:
                    before = project.offset
                    project.retime(offset=project.offset - sync['lag_ms'] / 1000.0, keep='grid')
                    log.append('moved every arrow %d ms %s to sit on the music (offset %.3f -> %.3f, from GRID CHECK); rhythm grid re-read'
                               % (abs(sync['lag_ms']), 'later' if sync['lag_ms'] > 0 else 'earlier', before, project.offset))
                    project.check_grid(chart)
            elif do == 'split_grid':
                m = int(act.get('at_measure') or act.get('measure') or 0)
                if m < 1:
                    raise ValueError('split_grid needs at_measure')
                if 'seconds' in act:
                    secs = float(act['seconds'])
                else:
                    secs = float(act.get('beats', 0)) * 60.0 / project.bpm
                if not 0.02 <= abs(secs) <= 4.0:
                    raise ValueError('a grid break must be between 0.02 and 4 seconds')
                beat = (m - 1) * 4.0
                shifts = [sh for sh in project.shifts if abs(sh[0] - beat) > 1e-6] + [[beat, secs]]
                moved = project.retime(shifts=shifts, keep='recorded')
                log.append('grid break at measure %d: the beat grid is %.3f s %s from there (%s); arrows after it moved with the grid%s; '
                           'rhythm grid re-read' % (m, abs(secs), 'later' if secs > 0 else 'earlier', 'a pause' if secs > 0 else 'a jump ahead',
                                                    ' except %d recorded ones kept on the music' % moved if moved else ''))
                project.check_grid(chart)
            else:
                log.append('unknown action "%s"' % do)
        except (KeyError, ValueError, TypeError, AttributeError, IndexError) as e:
            log.append('could not %s: %s' % (do or 'do that', e))
    return log, diff, '\n\n'.join(extra)


def _norm_diff(name):
    d = simfile.norm_diff(str(name or ''))
    if d not in DIFFS:
        raise ValueError('unknown difficulty "%s" (use Beginner, Easy, Medium, Hard or Challenge)' % name)
    return d
