"""Arrow patterns learned from the official charts in the player's own library, for the Lab generator and chat.

The first generator picked panels with hand-set weights. This counts how official DDR charts move from arrow
to arrow at each level (the last three arrows and the gap before the next step), so the generator can choose
among the panels its foot model allows in the same proportions real charts use.

It also keeps a few 4-measure excerpts per level (examples()), which the Lab chat shows the AI as style
references: real official measures at the open chart's level and a similar tempo.

Both come from the player's library when Lab mode opens (a background thread, about half a minute) and
are kept in data/lab-patterns.npz until the library changes. Nothing chart-derived ships with the game.
Songs count as official when their folder group is named like 'DDR ...' or 'Dance Dance Revolution ...';
a library without any falls back to every pad chart it has.

Levels are read from how dense a chart is (steps per second), not its number, because old mixes rate 1-10
and newer ones 1-19.
"""
import json
import math
import os
import re
import threading
import time
import zlib

import numpy as np

import paths

PATH = os.path.join(paths.DATA, 'lab-patterns.npz')
VERSION = 3                                         # 2: example excerpts, 3: typical-density excerpts
NONE = 10                                           # token before the first step
PAIRS = [(0, 3), (0, 1), (0, 2), (1, 3), (2, 3), (1, 2)]   # jump tokens 4..9
GAP_EDGES = (12, 24, 36, 48, 96)                    # 16th, 8th, dotted 8th, quarter, half, longer
BANDS = [(1, 3), (4, 5), (6, 7), (8, 9), (10, 12), (13, 15), (16, 19)]
OFFICIAL = re.compile(r'(^|\W)(DDR|Dance ?Dance ?Revolution)(\W|$)', re.I)
MIN_CHARTS = 200
EXAMPLES_PER_LEVEL = 60
EXCERPT_MEASURES = 4

_model = None
_building = None
_lock = threading.Lock()


def band_of(level):
    return next((i for i, (a, b) in enumerate(BANDS) if level <= b), len(BANDS) - 1)


def level_of_density(steps_per_s):
    import labchart
    return min(labchart.STEPS_PER_S, key=lambda m: abs(labchart.STEPS_PER_S[m] - steps_per_s))


def gap_bucket(ticks):
    return next((i for i, e in enumerate(GAP_EDGES) if ticks <= e), len(GAP_EDGES))


def token(mask):
    cols = [c for c in range(4) if mask >> c & 1]
    if len(cols) == 1:
        return cols[0]
    if len(cols) == 2:
        return 4 + PAIRS.index(tuple(cols))
    return None


class Patterns:
    def __init__(self):
        self.steps = np.zeros((len(BANDS), len(GAP_EDGES) + 1, 11, 11, 11, 4), np.float32)
        self.jumps = np.zeros((len(BANDS), 11, len(PAIRS)), np.float32)
        self.charts = 0
        self.source = ''
        self.examples = []            # {'level', 'bpm', 'title', 'diff', 'measures': [4 measure texts]}
        self._cache = {}

    def add_chart(self, rows, secs=None, band=None):
        """rows: sorted [tick (48 per beat), tap mask, ...]; secs: time from the first step to the last.
        The band comes from the chart's density unless given. Charts that need hands (3+ panels at once) are
        skipped. Returns True if counted."""
        steps = [(r[0], r[1]) for r in rows if r[1]]
        if len(steps) < 16 or any(token(m) is None for _, m in steps):
            return False
        if band is None:
            if not secs or secs <= 0:
                return False
            band = band_of(level_of_density(len(steps) / secs))
        hist = [NONE, NONE, NONE]
        last_t = None
        for t, m in steps:
            tok = token(m)
            if tok < 4:
                if last_t is not None:
                    self.steps[band, gap_bucket(t - last_t), hist[-3], hist[-2], hist[-1], tok] += 1
            else:
                self.jumps[band, hist[-1], tok - 4] += 1
            hist.append(tok)
            last_t = t
        self.charts += 1
        return True

    def probs(self, band, gap_ticks, hist):
        """P(next single panel) given the band, the gap since the last step and the last three tokens
        (interpolated Witten-Bell back-off: band, gap, last one, last two, last three)."""
        h = ([NONE, NONE, NONE] + list(hist))[-3:]
        key = (band, gap_bucket(gap_ticks), h[0], h[1], h[2])
        p = self._cache.get(key)
        if p is None:
            b, g = key[0], key[1]
            s = self.steps[b]
            p = np.full(4, 0.25)
            for c in (s.sum(axis=(0, 1, 2, 3)), s[g].sum(axis=(0, 1, 2)), s[g, :, :, h[2]].sum(axis=(0, 1)),
                      s[g, :, h[1], h[2]].sum(axis=0), s[g, h[0], h[1], h[2]]):
                n, types = c.sum(), (c > 0).sum()
                if n > 0:
                    p = (c + types * p) / (n + types)
            self._cache[key] = p
        return p

    def jump_probs(self, band, last_token):
        p = np.full(len(PAIRS), 1.0 / len(PAIRS))
        for c in (self.jumps[band].sum(axis=0), self.jumps[band, last_token]):
            n, types = c.sum(), (c > 0).sum()
            if n > 0:
                p = (c + types * p) / (n + types)
        return p

    def save(self, path, signature):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + '.tmp.npz'
        np.savez_compressed(tmp, steps=self.steps, jumps=self.jumps, charts=self.charts, source=self.source,
                            examples=json.dumps(self.examples), signature=signature, version=VERSION)
        os.replace(tmp, path)

    @classmethod
    def load(cls, path):
        with np.load(path) as z:
            if int(z['version']) != VERSION:
                return None, ''
            p = cls()
            p.steps, p.jumps, p.charts, p.source = z['steps'], z['jumps'], int(z['charts']), str(z['source'])
            p.examples = json.loads(str(z['examples']))
            return p, str(z['signature'])


# ---------------------------------------------------------------------------- building from the library

def _pick_songs(entries):
    official = [e for e in entries if OFFICIAL.search(e['group'])]
    n = sum(len(e['charts']) for e in official)
    if n >= MIN_CHARTS:
        return official, 'official'
    return list(entries), 'all'


def signature(entries):
    songs, kind = _pick_songs(entries)
    return '%s|%d|%.0f' % (kind, len(songs), max([e.get('stamp', 0) for e in songs] or [0]))


def _excerpt(notes):
    """The 4-measure stretch that best shows a chart's everyday patterns: every measure has steps, and it has the
    chart's typical step count (the median 4-measure window; busier picks made the AI chart too densely).
    Returns LNotes starting at measure 1, or None."""
    import labchart
    per = {}
    for n in notes:
        if n.kind != 'mine':
            per.setdefault(int(n.beat // 4), set()).add(round(n.beat * 48))
    if len(per) < EXCERPT_MEASURES + 2:
        return None
    first, last = min(per), max(per)
    wins = [(sum(len(per.get(m + i, ())) for i in range(EXCERPT_MEASURES)), m)
            for m in range(first, last - EXCERPT_MEASURES + 2)
            if all(per.get(m + i) for i in range(EXCERPT_MEASURES))]
    if not wins:
        return None
    goal = sorted(c for c, _ in wins)[len(wins) // 2]
    start = min(wins, key=lambda w: (abs(w[0] - goal), w[1]))[1]
    out = []
    for n in notes:
        m = int(n.beat // 4)
        if start <= m < start + EXCERPT_MEASURES:
            tick = int(round((n.beat - start * 4) * labchart.TICKS))
            length = int(round((n.end_beat - n.beat) * labchart.TICKS)) if n.kind in ('hold', 'roll') else 0
            out.append(labchart.LNote(tick, n.col, n.kind, length))
    return out


def examples(level, bpm, n=3, key=''):
    """Up to n excerpts from different songs that play like this level, from the closest tempos (a stable pick
    per key among the dozen closest, so each project sees its own few)."""
    m = _model
    if m is None or not m.examples:
        return []
    for spread in (0, 1, 2):
        pool = [e for e in m.examples if abs(e['level'] - level) <= spread]
        if len({e['title'] for e in pool}) >= n:
            break
    pool.sort(key=lambda e: abs(math.log(e['bpm'] / bpm)) if bpm and e['bpm'] else 9.0)
    near = sorted(pool[:max(12, n * 4)], key=lambda e: zlib.crc32(('%s|%s' % (key, e['title'])).encode('utf-8')))
    picked, seen = [], set()
    for e in near:
        if e['title'] not in seen:
            seen.add(e['title'])
            picked.append(e)
        if len(picked) == n:
            break
    return picked


def build(entries, status=lambda s: None):
    import labchart
    import simfile
    songs, kind = _pick_songs(entries)
    pat = Patterns()
    groups = set()
    bank = {}
    for i, e in enumerate(songs):
        if i % 50 == 0:
            status('Learning arrow patterns: %d/%d songs' % (i, len(songs)))
        try:
            song = simfile.load_song(e.get('dir') or os.path.join(paths.SONGS, *e['rel'].split('/')), e['rel'])
        except Exception:
            continue
        if not song:
            continue
        for c in song.charts:
            try:
                simfile.parse_chart(song, c)
            except Exception:
                continue
            rows, times = {}, []
            for n in c.notes:
                if n.kind != 'mine':
                    t = int(round(n.beat * 48))
                    rows[t] = rows.get(t, 0) | (1 << n.col)
                    times.append(n.time)
            if len(rows) < 16:
                continue
            secs = max(times) - min(times)
            if pat.add_chart([[t, rows[t]] for t in sorted(rows)], secs):
                groups.add(e['group'])
                tm = c.timing or song.timing
                if len(tm.bpms) == 1 and not (tm.stops or tm.delays or tm.warps):
                    level = level_of_density(len(rows) / secs)
                    rank = zlib.crc32(('%s|%s' % (e['rel'], c.diff)).encode('utf-8'))
                    bank.setdefault(level, []).append((rank, song.title, c.diff, tm.bpms[0][1], c.notes))
            c.notes = []
    for level, cands in bank.items():
        seen = set()
        for rank, title, diff, bpm, notes in sorted(cands, key=lambda x: x[0]):
            if title in seen:
                continue
            ex = _excerpt(notes)
            if ex:
                chart = labchart.LChart(diff, level, '', ex)
                pat.examples.append({'level': level, 'bpm': round(float(bpm), 2), 'title': title, 'diff': diff,
                                     'measures': [labchart.measure_text(chart, m + 1) for m in range(EXCERPT_MEASURES)]})
                seen.add(title)
            if len(seen) >= EXAMPLES_PER_LEVEL:
                break
    pat.source = '%d %s charts from %d folders' % (pat.charts, 'official' if kind == 'official' else 'pad',
                                                   len(groups))
    return pat


def current():
    """The learned patterns if they are ready, else None (the generator then uses its hand-set weights)."""
    return _model


def ensure(library):
    """Load the saved patterns, or learn them in the background if the library changed. Call when Lab opens."""
    global _model, _building
    if not library or not library.ready or not library.by_rel:
        return
    entries = list(library.by_rel.values())
    sig = signature(entries)
    with _lock:
        if _building or (_model is not None and getattr(_model, 'signature', None) == sig):
            return
        if _model is None and os.path.isfile(PATH):
            try:
                p, old_sig = Patterns.load(PATH)
                if p is not None:
                    p.signature = old_sig
                    _model = p
                    if old_sig == sig:
                        return
            except Exception:
                pass
        _building = threading.Thread(target=_build_thread, args=(entries, sig), daemon=True)
        _building.start()


def _build_thread(entries, sig):
    global _model, _building
    try:
        t = time.time()
        p = build(entries)
        p.signature = sig
        if p.charts:
            p.save(PATH, sig)
            _model = p
        print('lab patterns: %s in %.0fs' % (p.source, time.time() - t))
    except Exception as e:
        print('lab patterns failed:', e)
    finally:
        _building = None
