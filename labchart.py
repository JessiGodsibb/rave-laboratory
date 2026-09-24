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
import zlib

import numpy as np

import labaudio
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
        self._timing = None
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
        return True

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
        if keep != 'grid':
            recorded = [tuple(r) for r in (self.recorded or [])]
            for c in self.charts:
                dead = []
                for n in c.notes:
                    m = n.tick // MEASURE + 1
                    if keep == 'music' or any(a <= m <= b for a, b in recorded):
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
                  'analysis', 'lyrics', 'recorded', 'chat', 'gen_count', 'sync'):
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
        return p

    def save(self):
        os.makedirs(self.folder, exist_ok=True)
        _write(self.ssc_path, self.ssc_text())
        d = {k: getattr(self, k) for k in ('title', 'artist', 'music', 'video', 'background', 'bpm', 'offset', 'shifts',
                                           'sample_start', 'sample_length', 'lyrics', 'recorded', 'gen_count', 'sync')}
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


def style_defaults(meter):
    """Generator settings for a level. jumps and freezes are shares of the steps, jacks the share of steps that
    repeat the last arrow, repeat the chance a measure reuses the rhythm of an earlier one that sounds alike."""
    i = max(1, min(19, meter)) - 1
    return {
        'density': 1.0,                                                        # x steps per second for the level
        'offbeats': 0.0 if meter <= 3 else 0.12 if meter <= 5 else 0.35 if meter <= 8 else 0.6,
        'sixteenths': 0.0 if meter <= 7 else 0.15 if meter <= 9 else 0.4,
        'jumps': _JUMPS[i],
        'freezes': _FREEZES[i],
        'jacks': _JACKS[i],
        'repeat': _REPEAT[i],
        'mirror_repeats': 0.25,
        'crossovers': meter >= 11,
        'mines': 0.0,
    }


def level_target(meter, bpm):
    """What official charts at this level look like at this tempo, in words for the AI assistant."""
    i = max(1, min(19, meter)) - 1
    per_measure = STEPS_PER_S[i + 1] * 4 * 60.0 / bpm
    return ('%.1f steps per measure on average (%.2f per second), so 8 measures hold about %d steps: count them. '
            'Busy parts a little more, quiet parts fewer. Jumps %d%% of steps, freezes %d%%, jacks %d%%, 8th-note '
            'off-beats %d%%, 16ths %d%%' % (
                per_measure, STEPS_PER_S[i + 1], round(per_measure * 8), round(_JUMPS[i] * 100),
                round(_FREEZES[i] * 100), round(_JACKS[i] * 100), round(_EIGHTHS[i] * 100), round(_SIXTEENTHS[i] * 100)))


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
    return np.stack(cols, axis=2).astype(np.float32)


def slot_probs(an, diff, meter, st=None):
    """Chance of a step on each 16th slot [measures, 16] from the fitted placement weights, or None when the
    weights or the song's DDC scores are missing. offbeats/sixteenths above or below the level's defaults
    make those slots likelier or rarer; 0 removes them."""
    w = placement_weights()
    if not w or not an or not an.get('ddc') or len(an['ddc']) < len(an.get('grid') or []):
        return None
    i = next((i for i, (a, b) in enumerate(w['levels']) if meter <= b), len(w['levels']) - 1)
    logit = slot_features(an, diff) @ np.array(w['bands'][i], np.float32)
    k = np.arange(16)
    if st:
        base = style_defaults(meter)
        for key, mask in (('offbeats', k % 4 == 2), ('sixteenths', k % 2 == 1)):
            if st[key] <= 0:
                logit[:, mask] = -30.0
            elif st[key] != base[key]:
                logit[:, mask] += 1.5 * np.log((st[key] + 0.05) / (base[key] + 0.05))
    return 1.0 / (1.0 + np.exp(-logit))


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


def _rhythm_learned(an, probs, st, lo_m, hi_m, target, measure_s, rng):
    """Same step count per measure as the first version, on the slots the fitted model thinks likeliest.
    (On held-out official songs this beat both the first version and taking the model's own expected counts.)"""
    loud = np.array(an['loudness'], dtype=np.float32)
    same = an.get('same_as') or [-1] * len(probs)
    ref = float(np.percentile(loud[loud > 0], 90)) if (loud > 0).any() else 1.0
    rhythm, copied = {}, {}
    for m in range(lo_m - 1, hi_m):
        src = same[m] if m < len(same) else -1
        if src >= 0 and src in rhythm and rng.random() < st['repeat']:
            rhythm[m] = list(rhythm[src])
            copied[m] = src
            continue
        n = _counts(loud, ref, m, target, measure_s)
        order = np.argsort(-(probs[m] + np.array([rng.random() for _ in range(16)]) * 1e-3))
        rhythm[m] = sorted(int(k) for k in order[:n] if probs[m][k] > 0.02)
    return rhythm, copied


class ArrowPicker:
    """Chooses panels step by step. With learned patterns the next panel is drawn the way official charts at this
    level move after the last three arrows; only a column under a held freeze and (below level 8) quick Up/Down
    swaps are ruled out. Without patterns it is the first version: a two-foot model (which foot moves next,
    where each foot is, the panels it reaches without crossing over) with hand-set weights.
    turns: weight for Left-middle-Right turns within two beats (below 1 fewer, above 1 more; patterns only)."""

    def __init__(self, meter, st, rng, patterns=None, band=None, turns=1.0):
        self.meter, self.st, self.rng, self.pat = meter, st, rng, patterns
        self.band, self.turns = band, turns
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
            quick = self.meter <= 7 and gap < TICKS and self.last_p in (1, 2)
            out = []
            for c in range(4):
                if c in held or (quick and c == 3 - self.last_p):
                    continue
                jack = c == self.last_p
                w = float(p[c]) * (self.jack_scale if jack else 1.0) * self._foot_factor(t, c, held)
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
            # this brings doublesteps down to the official charts' rate)
            return 0.05 if self.meter < 8 else 0.3 if self.meter < 13 else 0.5
        if extra >= 3 and self.meter < 10:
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


def generate(project, chart, style=None, seed=None, m_from=None, m_to=None):
    """Replace the notes of `chart` (or only measures m_from..m_to) with a generated pattern. Returns a summary string."""
    import labpatterns
    if not project.ensure_grid():
        raise ValueError('the rhythm grid is being read for this timing; try again in a moment')
    an = project.analysis
    if not an:
        raise ValueError('the song has not been analysed yet')
    meter = max(1, min(19, chart.meter))
    st = style_defaults(meter)
    for k, v in (style or {}).items():
        if k in st:
            st[k] = type(st[k])(v) if not isinstance(st[k], bool) else bool(v)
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

    # 1) rhythm per measure, as 16th slots 0..15
    probs = slot_probs(an, chart.diff, meter, st) if PLACEMENT == 'learned' else None
    if probs is not None:
        rhythm, copied = _rhythm_learned(an, probs, st, lo_m, hi_m, target, measure_s, rng)
    else:
        rhythm, copied = _rhythm_onsets(an, st, meter, lo_m, hi_m, target, measure_s, rng)

    events = []                   # [tick, measure, slot]
    for m in sorted(rhythm):
        events += [[m * MEASURE + k * 12, m, k] for k in rhythm[m]]
    ticks = [e[0] for e in events]

    # 2) freezes, 3) jumps on the strongest downbeats
    holds = _freezes(an, events, ticks, grid, loud, ref, total, st, meter)
    jumps = set()
    if st['jumps'] > 0:
        need = int(round(st['jumps'] * len(events)))
        space = TICKS if meter <= 5 else TICKS // 2
        cands = sorted(((grid[m, k], t) for i, (t, m, k) in enumerate(events)
                        if k in (0, 8) and t not in holds
                        and (i == 0 or t - ticks[i - 1] >= space) and (i + 1 == len(ticks) or ticks[i + 1] - t >= space)),
                       reverse=True)
        jumps = {t for _, t in cands[:need]}

    # 4) arrows with a two-foot model
    pat = labpatterns.current() if ARROWS == 'patterns' else None
    band = labpatterns.band_of(labpatterns.level_of_density(target)) if pat is not None else None
    turns = {True: 2.0, False: 0.1}.get((style or {}).get('crossovers'), 1.0)    # only when asked for
    feet = ArrowPicker(meter, st, rng, pat, band, turns)
    arrows = {}
    mirror_measure = {}
    for t, m, k in events:
        p_now = pitch[m][k] if pitch and m < len(pitch) else 0
        if m in copied:
            src_t = copied[m] * MEASURE + (t - m * MEASURE)
            if src_t in arrows:
                if m not in mirror_measure:
                    mirror_measure[m] = rng.random() < st['mirror_repeats']
                ps = arrows[src_t]
                if mirror_measure[m]:
                    ps = tuple(sorted(3 - p for p in ps))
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
            feet.hold(c, t + holds[t])

    a, b = (lo_m - 1) * MEASURE, hi_m * MEASURE
    chart.notes = [n for n in chart.notes if not a <= n.tick < b]
    for t, ps in arrows.items():
        for p in ps:
            if t in holds and len(ps) == 1:
                chart.notes.append(LNote(t, p, 'hold', holds[t]))
            else:
                chart.notes.append(LNote(t, p))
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
    if probs is not None:
        how.append('steps placed by the model fitted on official charts')
    if pat is not None:
        how.append('arrows from %s' % pat.source)
    return 'generated %s %d over %s: %d steps, %d jumps, %d freezes, %.1f steps/s%s' % (
        simfile.DIFF_NAMES.get(chart.diff, chart.diff), chart.meter, where, s['steps'], s.get('jumps', 0),
        s.get('freezes', 0), s.get('steps_per_s', 0), (' (%s)' % '; '.join(how)) if how else '')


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
        style['offbeats'] = round(max(0.05, min(1.0, eighths * 2.2)), 2) if eighths > 0.02 else 0.0
    if sixteenths > 0.02 or base['sixteenths'] > 0:
        style['sixteenths'] = round(max(0.05, min(1.0, sixteenths * 2.5)), 2) if sixteenths > 0.02 else 0.0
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
    for a, b in gaps:
        saved = [n for n in chart.notes if not (a - 1) * MEASURE <= n.tick < b * MEASURE]
        generate(project, chart, style, None, a, b)
        chart.notes = saved + [n for n in chart.notes if (a - 1) * MEASURE <= n.tick < b * MEASURE]
        _fix_overlaps(chart)
    return 'kept measures %d-%d as the model%s; generated %s in that style (%s)' % (
        m_from, m_to, ', copied to ' + ', '.join(copied) if copied else '',
        ', '.join('%d-%d' % g for g in gaps) or 'nothing else',
        ', '.join('%s %s' % (k, v) for k, v in style.items()))


# ---------------------------------------------------------------------------- actions (from the AI)

ACTION_HELP = """\
{"do":"generate","difficulty":"Easy","meter":5,"from_measure":1,"to_measure":40,"seed":7,
 "style":{"density":1.0,"offbeats":0.12,"sixteenths":0,"jumps":0.08,"freezes":0.06,"jacks":0.19,"repeat":0.88,"mirror_repeats":0.25,"crossovers":false,"mines":0}}
    builds a chart from the song's analysed rhythm, placing steps where official charts at that level would
    (from/to/seed/style optional; leave out style values you don't want to change, since each level has its own).
    density multiplies the level's usual step rate; jumps, freezes and jacks are shares of the steps (official
    charts: jumps 0.04-0.12, freezes 0.03-0.09, jacks 0.25 at levels 1-4 down to 0.05 from 10); offbeats and
    sixteenths 0-1 (0 = none); repeat 0-1; crossovers true/false; mines 0-1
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
    for act in actions or []:
        if not isinstance(act, dict):
            continue
        do = str(act.get('do', '')).lower()
        chart = project.chart(diff)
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
                chart = project.get_or_add(d, act.get('meter'))
                if act.get('meter'):
                    chart.meter = int(act['meter'])
                diff = d
                a = act.get('from_measure')
                b = act.get('to_measure')
                log.append(generate(project, chart, act.get('style') or {}, act.get('seed'),
                                    int(a) if a else None, int(b) if b else None))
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
        except (KeyError, ValueError, TypeError) as e:
            log.append('could not %s: %s' % (do or 'do that', e))
    return log, diff, '\n\n'.join(extra)


def _norm_diff(name):
    d = simfile.norm_diff(str(name or ''))
    if d not in DIFFS:
        raise ValueError('unknown difficulty "%s" (use Beginner, Easy, Medium, Hard or Challenge)' % name)
    return d
