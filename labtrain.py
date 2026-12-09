"""Lab generator training and benchmark tool (developer script, not part of the game).

Checks the Lab's starter-chart generator against official DDR charts in your own library and refits what it
learns from them. Nothing from the charts is copied into the game: `fit` writes 18 weights per level band to
data-static/lab_placement.json, `calibrate` prints the per-level numbers kept in labchart.py, and the arrow
patterns are counted from the player's own library at run time (labpatterns.py).

    python labtrain.py build [--out DIR] [--limit N]   analyse each steady-tempo official song once (cached,
                                                       about an hour for 1,000 songs on 8 processes)
    python labtrain.py cues                            add note onsets and held notes (labcues) to the cache
    python labtrain.py calibrate                       per-level step rate, jumps, freezes, jacks, repeats
    python labtrain.py eval                            first version vs learned, fitted on 2/3 of the songs
                                                       and scored on the other 1/3
    python labtrain.py fit                             refit the step placement weights on every song
    python labtrain.py grid [--every N] [--limit N]    beat phase and downbeat detection (labbeat.py) vs the
                                                       simfiles' own BPM/OFFSET on every Nth song (default
                                                       4th: 233 songs, 15 min on 8 processes; cached in
                                                       data/lab-train/grid or --out DIR)

Songs: groups named 'DDR A20', 'DDR World' or 'DDR Classics' (the modern 1-19 scale), one BPM, no stops,
delays or warps. The analysis runs on the chart's own BPM and offset, so tempo detection is not being tested.
"""
import argparse
import ctypes
import json
import os
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

GROUPS = ('DDR A20', 'DDR World', 'DDR Classics')
DEFAULT_OUT = os.path.join(HERE, 'data', 'lab-train')


def _low_priority():
    if os.name == 'nt':
        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x4000)  # below normal
    for k in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS'):
        os.environ.setdefault(k, '1')


def candidates():
    import library
    cache = json.load(open(library.CACHE, encoding='utf-8'))['songs'] if os.path.isfile(library.CACHE) else {}
    seen, out = set(), []
    for s in cache.values():
        if s['group'] not in GROUPS:
            continue
        stats = [x for x in (s.get('stats') or []) if x]
        if not stats or not all(x['bpm']['constant'] and not x['gimmicks'] for x in stats):
            continue
        key = (s['title'].lower().strip(), s['artist'].lower().strip())
        if key in seen:
            continue
        seen.add(key)
        out.append((s['dir'], s['rel']))
    return sorted(out, key=lambda x: x[1])


def _song_id(rel):
    return ''.join(ch if ch.isalnum() else '_' for ch in rel)[:120]


def build_one(args):
    folder, rel, out = args
    dst = os.path.join(out, _song_id(rel) + '.npz')
    if os.path.isfile(dst):
        return rel, 'cached'
    try:
        import chartsync
        import ddcplace
        import labaudio
        import simfile
        import wavestrip
        wavestrip.CACHE = os.path.join(out, 'wave-cache')         # keep the game's own caches untouched
        labaudio.CACHE_DIR = os.path.join(out, 'lab-cache')
        song = simfile.load_song(folder, rel)
        if not song or not song.music:
            return rel, 'no song'
        tm = song.timing
        if len(tm.bpms) != 1 or tm.stops or tm.delays or tm.warps:
            return rel, 'tempo changes'
        bpm, offset = float(tm.bpms[0][1]), float(tm.offset)
        charts = []
        for c in song.charts:
            if c.timing is not None and (len(c.timing.bpms) != 1 or abs(c.timing.bpms[0][1] - bpm) > 1e-3
                                         or abs(c.timing.offset - offset) > 1e-4 or c.timing.stops):
                continue
            simfile.parse_chart(song, c)
            rows = {}
            for n in c.notes:
                t = int(round(n.beat * 48))
                r = rows.setdefault(t, [0, 0, 0])                 # tap mask, hold mask, mine mask
                bit = 1 << n.col
                if n.kind == 'mine':
                    r[2] |= bit
                elif n.kind in ('hold', 'roll'):
                    r[1] |= bit
                    r[0] |= bit
                else:
                    r[0] |= bit
            ends = {}
            for n in c.notes:
                if n.kind in ('hold', 'roll'):
                    ends[(int(round(n.beat * 48)), n.col)] = int(round(n.end_beat * 48))
            charts.append({'diff': c.diff, 'meter': c.meter,
                           'rows': sorted([t] + r for t, r in rows.items()),
                           'holds': sorted([t, col, e] for (t, col), e in ends.items())})
        if not charts:
            return rel, 'no plain charts'
        an = labaudio.analyse(song.music, bpm=bpm, offset=offset)
        a, rate = chartsync._decode(song.music)
        sal = ddcplace.salience((a / 32768.0).astype(np.float32), difficulties=(0, 1, 2, 3, 4))
        meta = {'rel': rel, 'title': song.title, 'bpm': bpm, 'offset': offset, 'charts': charts,
                'measures': an['measures'], 'same_as': an['same_as'], 'length': an['length']}
        np.savez_compressed(dst, meta=json.dumps(meta), grid=np.array(an['grid'], np.float32),
                            loudness=np.array(an['loudness'], np.float32),
                            pitch=np.array(an['pitch'] or [], np.int16), ddc=sal.astype(np.float16))
        return rel, 'ok'
    except Exception as e:
        return rel, 'error: %r' % e


def build(out, limit=None, workers=8):
    import multiprocessing as mp
    os.makedirs(out, exist_ok=True)
    todo = candidates()[:limit] if limit else candidates()
    print('%d steady-tempo official songs' % len(todo))
    t0 = time.time()
    counts = {}
    with mp.Pool(workers, initializer=_low_priority) as pool:
        for i, (rel, res) in enumerate(pool.imap_unordered(build_one, [(f, r, out) for f, r in todo])):
            k = res.split(':')[0]
            counts[k] = counts.get(k, 0) + 1
            if res.startswith('error') or (i + 1) % 50 == 0:
                print('%4d/%d %.0fs  %s  %s' % (i + 1, len(todo), time.time() - t0, rel, res), flush=True)
    print('done in %.0fs:' % (time.time() - t0), counts)


def cues_one(args):
    """Note onsets and held notes (labcues) for one cached song, kept next to it in cues/."""
    path, out = args
    dst = os.path.join(out, 'cues', os.path.basename(path))
    if os.path.isfile(dst):
        return 'cached'
    try:
        import chartsync
        import labcues
        import library
        with np.load(path) as z:
            rel = json.loads(str(z['meta']))['rel']
        entry = json.load(open(library.CACHE, encoding='utf-8'))['songs'].get(rel) if not hasattr(cues_one, 'lib') else cues_one.lib.get(rel)
        a, rate = chartsync._decode(entry['music'])
        c = labcues.cues((a / 32768.0).astype(np.float32), rate)
        np.savez_compressed(dst, env=c['env'].astype(np.float16), held=np.array(c['held'] or np.zeros((0, 3)), np.float32))
        return 'ok'
    except Exception as e:
        return 'error: %r' % e


def _cues_init():
    _low_priority()
    import library
    cues_one.lib = json.load(open(library.CACHE, encoding='utf-8'))['songs']


def build_cues(out, workers=8):
    import multiprocessing as mp
    os.makedirs(os.path.join(out, 'cues'), exist_ok=True)
    todo = sorted(os.path.join(out, f) for f in os.listdir(out) if f.endswith('.npz'))
    t0, counts = time.time(), {}
    with mp.Pool(workers, initializer=_cues_init) as pool:
        for i, res in enumerate(pool.imap_unordered(cues_one, [(p, out) for p in todo])):
            counts[res.split(':')[0]] = counts.get(res.split(':')[0], 0) + 1
            if res.startswith('error'):
                print(res, flush=True)
    print('cues for %d songs in %.0fs:' % (len(todo), time.time() - t0), counts)


# ---------------------------------------------------------------------------- loading the cache

def load(out):
    songs = []
    for f in sorted(os.listdir(out)):
        if f.endswith('.npz'):
            with np.load(os.path.join(out, f)) as z:
                d = {k: z[k] for k in z.files}
            d['meta'] = json.loads(str(d['meta']))
            cf = os.path.join(out, 'cues', f)
            if os.path.isfile(cf):
                with np.load(cf) as z:
                    d['cues'] = (z['env'], z['held'])
            songs.append(d)
    return songs


def split(songs):
    """Every 3rd song (by name) is held out for testing; the rest is for fitting."""
    return [s for i, s in enumerate(songs) if i % 3], [s for i, s in enumerate(songs) if i % 3 == 0]


BANDS = [(1, 3), (4, 5), (6, 7), (8, 9), (10, 12), (13, 15), (16, 19)]


def band_of(meter):
    return next(i for i, (a, b) in enumerate(BANDS) if meter <= b) if meter <= 19 else len(BANDS) - 1


def ddc_slots(song):
    """DDC salience on the song's 16th-note grid, the way labaudio samples it: [measures, 16, 5]."""
    import labaudio
    m = song['meta']
    return labaudio.ddc_slots(song['ddc'].astype(np.float32), -m['offset'], 60.0 / m['bpm'], m['measures'])


def analysis_of(song):
    """The Lab analysis dict for a cached song, as labaudio.analyse() would return it (held notes and note
    onsets too once `labtrain.py cues` has run)."""
    m = song['meta']
    an = {'bpm': m['bpm'], 'offset': m['offset'], 'measures': m['measures'], 'grid': song['grid'].tolist(),
          'loudness': song['loudness'].tolist(), 'same_as': m['same_as'], 'pitch': song['pitch'].tolist(),
          'ddc': np.round(ddc_slots(song), 3).tolist()}
    if song.get('cues') is not None:
        import labcues
        env, held = song['cues']
        t0, spb = -m['offset'], 60.0 / m['bpm']
        an['notes'] = labcues.slots(env.astype(np.float32), t0, spb, m['measures']).round(3).tolist()
        an['held'] = [[int(round((s - t0) / spb * 4)) * 12, max(12, int(round((e - s) / spb * 4)) * 12)]
                      for s, e, _ in held if e > t0]
    return an


class StubProject:
    def __init__(self, song):
        self.analysis = analysis_of(song)
        self.title = song['meta']['title']
        self.bpm = song['meta']['bpm']
        self.gen_count = 0

    def ensure_grid(self, *args, **kwargs):
        return True                     # the cached analysis was read on the official timing


def rows_of_lchart(chart):
    rows = {}
    for n in chart.notes:
        r = rows.setdefault(n.tick, [0, 0, 0])
        bit = 1 << n.col
        if n.kind == 'mine':
            r[2] |= bit
        else:
            r[0] |= bit
            if n.kind in ('hold', 'roll'):
                r[1] |= bit
    return sorted([t] + r for t, r in rows.items())


def feel(rows, bpm):
    """Feel numbers for one chart: the ones the chart-feel notes and the Lab's feel check use."""
    steps = [(t, tap) for t, tap, hold, mine in rows if tap]
    if len(steps) < 8:
        return None
    ticks = [t for t, _ in steps]
    secs = (ticks[-1] - ticks[0]) / 48.0 * 60.0 / bpm or 1
    singles = [(t, tap) for t, tap in steps if bin(tap).count('1') == 1]
    jacks = sum(1 for (t1, a), (t2, b) in zip(steps, steps[1:]) if a == b and bin(a).count('1') == 1)
    measures = {}
    for t in ticks:
        measures.setdefault(t // 192, []).append(t % 192)
    pats = [tuple(v) for _, v in sorted(measures.items())]
    reuse = sum(1 for i, p in enumerate(pats) if p in pats[:i])
    ud = sum(1 for (t1, a), (t2, b) in zip(steps, steps[1:]) if {a, b} == {2, 4} and t2 - t1 < 48)
    lr = sum(1 for _, tap in singles if tap in (1, 8))
    return {'steps_per_s': len(steps) / secs,
            'on_beat': sum(1 for t in ticks if t % 48 == 0) / len(ticks),
            'eighths': sum(1 for t in ticks if t % 48 == 24) / len(ticks),
            'sixteenths': sum(1 for t in ticks if t % 12 == 0 and t % 24) / len(ticks),
            'jumps': sum(1 for _, tap in steps if bin(tap).count('1') > 1) / len(steps),
            'freezes': sum(1 for t, tap, hold, mine in rows if hold) / len(steps),
            'jacks': jacks / max(1, len(steps) - 1),
            'reuse': reuse / max(1, len(pats)),
            'quick_ud': ud / max(1, len(steps) - 1),
            'left_right': lr / max(1, len(singles))}


FEEL_KEYS = ['steps_per_s', 'on_beat', 'eighths', 'sixteenths', 'jumps', 'freezes', 'jacks', 'reuse', 'quick_ud', 'left_right',
             'problems']


def problem_rate(notes, meter):
    """labfeet problems (doublesteps; crossovers, footswitches, quick U/D below their levels) per step."""
    import labfeet
    r = labfeet.analyse(notes)
    steps = len({n.tick for n in notes if n.kind != 'mine'})
    return len(labfeet.problems(r, meter)) / max(1, steps)


def official_notes(c):
    import labchart
    ends = {(t, col): e for t, col, e in c['holds']}
    out = []
    for t, tap, hold, mine in c['rows']:
        for col in range(4):
            if tap >> col & 1:
                e = ends.get((t, col))
                out.append(labchart.LNote(t, col, 'hold' if e else 'tap', (e - t) if e else 0))
    return out


def evaluate(songs, label='', verbose=True):
    """Generate every official chart's level for each song and compare with the real chart."""
    import labchart
    per_band = [dict(tp=0, gen=0, off=0, feel_off=[], feel_gen=[], n=0) for _ in BANDS]
    for song in songs:
        proj = StubProject(song)
        bpm = song['meta']['bpm']
        for c in song['meta']['charts']:
            if c['meter'] < 1:
                continue
            official = {t for t, tap, hold, mine in c['rows'] if tap}
            lc = labchart.LChart(c['diff'], c['meter'])
            try:
                labchart.generate(proj, lc, seed=1234)
            except Exception as e:
                print('  generate failed on %s %s: %r' % (song['meta']['rel'], c['diff'], e))
                continue
            rows = rows_of_lchart(lc)
            gen = {t for t, tap, hold, mine in rows if tap}
            b = per_band[band_of(c['meter'])]
            b['tp'] += len(official & gen)
            b['gen'] += len(gen)
            b['off'] += len(official)
            b['n'] += 1
            fo, fg = feel(c['rows'], bpm), feel(rows, bpm)
            if fo and fg:
                fo['problems'] = problem_rate(official_notes(c), c['meter'])
                fg['problems'] = problem_rate(lc.notes, c['meter'])
                b['feel_off'].append(fo)
                b['feel_gen'].append(fg)
    out = []
    for (lo, hi), b in zip(BANDS, per_band):
        if not b['n']:
            continue
        p = b['tp'] / max(1, b['gen'])
        r = b['tp'] / max(1, b['off'])
        f1 = 2 * p * r / max(1e-9, p + r)
        fo = {k: float(np.median([x[k] for x in b['feel_off']])) for k in FEEL_KEYS}
        fg = {k: float(np.median([x[k] for x in b['feel_gen']])) for k in FEEL_KEYS}
        out.append({'band': '%d-%d' % (lo, hi), 'charts': b['n'], 'precision': p, 'recall': r, 'f1': f1,
                    'official': fo, 'generated': fg})
    if verbose:
        print_eval(out, label)
    return out


def placement_data(songs, band):
    """Slot features and 'official chart has a step here' labels for every chart in a level band."""
    import labchart
    xs, ys = [], []
    for song in songs:
        an = None
        for c in song['meta']['charts']:
            if band_of(c['meter']) != band:
                continue
            an = an or analysis_of(song)
            x = labchart.slot_features(an, c['diff'])
            y = np.zeros(x.shape[:2], np.float32)
            for t, tap, hold, mine in c['rows']:
                if tap and t % 12 == 0 and t // 192 < len(y):
                    y[t // 192, (t % 192) // 12] = 1
            xs.append(x.reshape(-1, x.shape[2]))
            ys.append(y.reshape(-1))
    if not xs:
        return None, None
    return np.concatenate(xs), np.concatenate(ys)


def fit_logistic(x, y, l2=1.0, iters=30):
    x = x.astype(np.float64)
    w = np.zeros(x.shape[1])
    for _ in range(iters):
        p = 1.0 / (1.0 + np.exp(-np.clip(x @ w, -30, 30)))
        g = x.T @ (p - y) + l2 * w
        h = (x * (p * (1 - p))[:, None]).T @ x + l2 * np.eye(len(w))
        step = np.linalg.solve(h, g)
        w -= step
        if np.abs(step).max() < 1e-6:
            break
    return w


def fit_placement(songs):
    import labchart
    bands = []
    for b in range(len(BANDS)):
        x, y = placement_data(songs, b)
        w = fit_logistic(x, y)
        bands.append([round(float(v), 4) for v in w])
        p = 1.0 / (1.0 + np.exp(-(x @ w)))
        print('levels %d-%d: %d slots, %.1f%% with steps, log loss %.4f' % (
            BANDS[b][0], BANDS[b][1], len(y), 100 * y.mean(),
            -np.mean(y * np.log(p + 1e-9) + (1 - y) * np.log(1 - p + 1e-9))))
    charts = sum(1 for s in songs for c in s['meta']['charts'])
    return {'about': 'Lab step placement weights, fitted by labtrain.py on %d official DDR charts from %d songs. '
                     'One logistic regression per level band over labchart.SLOT_FEATURES.' % (charts, len(songs)),
            'features': labchart.SLOT_FEATURES, 'levels': [list(b) for b in BANDS], 'bands': bands}


def patterns_from(songs):
    """Arrow patterns counted from cached songs the same way labpatterns counts the player's library."""
    import labpatterns
    pat = labpatterns.Patterns()
    for song in songs:
        spb = 60.0 / song['meta']['bpm']
        for c in song['meta']['charts']:
            ticks = [r[0] for r in c['rows'] if r[1]]
            if len(ticks) > 1:
                pat.add_chart(c['rows'], (ticks[-1] - ticks[0]) / 48.0 * spb)
    pat.source = '%d charts (fit songs)' % pat.charts
    return pat


def arrow_eval(songs, pat, label=''):
    """How well the arrow picker predicts each single step of the real charts, given everything before it:
    mean log chance of the real panel (higher is better) and how often it is the picker's first choice."""
    import random
    import labchart
    import labpatterns
    per_band = [[0.0, 0, 0] for _ in BANDS]
    for song in songs:
        pitch = song['pitch']
        for c in song['meta']['charts']:
            meter = max(1, min(19, c['meter']))
            st = labchart.style_defaults(meter)
            band = labpatterns.band_of(labpatterns.level_of_density(labchart.STEPS_PER_S[meter]))
            pick = labchart.ArrowPicker(meter, st, random.Random(0), pat, band)
            ends = {(t, col): e for t, col, e in c['holds']}
            acc = per_band[band_of(meter)]
            for t, tap, hold, mine in c['rows']:
                if not tap:
                    continue
                cols = [k for k in range(4) if tap >> k & 1]
                m, k = t // 192, (t % 192) // 12
                p_now = int(pitch[m][k]) if t % 12 == 0 and len(pitch) > m else 0
                if len(cols) == 1:
                    dist = np.zeros(4)
                    for col, w, _ in pick.options(t, p_now):
                        dist[col] += w
                    dist = dist / dist.sum() if dist.sum() else np.full(4, 0.25)
                    acc[0] += np.log(0.97 * dist[cols[0]] + 0.03 / 4)
                    acc[1] += 1
                    acc[2] += int(np.argmax(dist) == cols[0])
                pick.observe(t, cols[:2], p_now)
                for col in cols:
                    if (t, col) in ends:
                        pick.hold(col, ends[(t, col)])
    print('\n=== arrows: %s' % label)
    for (lo, hi), (ll, n, top) in zip(BANDS, per_band):
        if n:
            print('%2d-%-2d  steps %6d  mean log chance %.3f  first choice right %.3f' % (lo, hi, n, ll / n, top / n))
    n = sum(x[1] for x in per_band)
    print('all    steps %6d  mean log chance %.3f  first choice right %.3f' % (
        n, sum(x[0] for x in per_band) / n, sum(x[2] for x in per_band) / n))


def print_eval(res, label=''):
    print('\n=== %s' % label)
    print('levels  charts  precision recall   F1  |  ' + '  '.join('%-11s' % k[:11] for k in FEEL_KEYS))
    for r in res:
        print('%-6s  %5d    %5.3f   %5.3f  %5.3f | ' % (r['band'], r['charts'], r['precision'], r['recall'], r['f1'])
              + '  '.join('%5.2f/%-5.2f' % (r['generated'][k], r['official'][k]) for k in FEEL_KEYS))
    tot = sum(r['charts'] for r in res)
    print('mean F1 (chart-weighted): %.3f   (feel columns: generated/official medians)' %
          (sum(r['f1'] * r['charts'] for r in res) / max(1, tot)))


def calibrate(songs):
    per = {}
    for s in songs:
        for c in s['meta']['charts']:
            f = feel(c['rows'], s['meta']['bpm'])
            if f:
                per.setdefault(min(19, c['meter']), []).append(f)
    print('%d songs' % len(songs))
    print('level charts steps/s  jumps freezes  jacks repeat eighths 16ths   (medians; jumps and freezes are means)')
    for m in sorted(per):
        v = per[m]
        med = lambda k: float(np.median([x[k] for x in v]))
        mean = lambda k: float(np.mean([x[k] for x in v]))
        print('%5d %6d %7.2f  %6.3f %6.3f  %6.2f %6.2f %6.2f %6.2f' % (
            m, len(v), med('steps_per_s'), mean('jumps'), mean('freezes'), med('jacks'), med('reuse'),
            med('eighths'), med('sixteenths')))


def compare(fit_set, test_set):
    """Fit on one part, then score both generator versions (and the arrow pickers) on the other."""
    import labchart
    import labpatterns
    pat = patterns_from(fit_set)
    weights = fit_placement(fit_set)
    arrow_eval(test_set, None, 'first version (hand-set weights)')
    arrow_eval(test_set, pat, 'learned patterns (%s)' % pat.source)
    saved = labchart.PLACEMENT, labchart.ARROWS, labchart._PLACEMENT_W, labpatterns._model
    try:
        labchart.PLACEMENT, labchart.ARROWS = 'onsets', 'feet'
        first = evaluate(test_set, 'first version: %d held-out songs' % len(test_set))
        labchart.PLACEMENT, labchart.ARROWS, labchart._PLACEMENT_W, labpatterns._model = 'learned', 'patterns', weights, pat
        new = evaluate(test_set, 'learned placement and arrows: same songs')
    finally:
        labchart.PLACEMENT, labchart.ARROWS, labchart._PLACEMENT_W, labpatterns._model = saved
    return first, new


# ---------------------------------------------------------------------------- beat grid benchmark (labbeat)

GRID_OUT = os.path.join(HERE, 'data', 'lab-train', 'grid')


def grid_one(args):
    """Everything the phase/downbeat benchmark needs for one official song, cached as one .npz: the onset
    envelope and snare/hi-hat band flux (labaudio.envelopes), detect_tempo's answer with and without the band
    flux, wavestrip's loudness and chroma, DDC salience for all five difficulties (float16) and the truth."""
    folder, rel, out = args
    dst = os.path.join(out, _song_id(rel) + '.npz')
    if os.path.isfile(dst):
        return rel, 'cached'
    try:
        import chartsync
        import ddcplace
        import labaudio
        import simfile
        import wavestrip
        wavestrip.CACHE = os.path.join(out, 'wave-cache')
        song = simfile.load_song(folder, rel)
        if not song or not song.music:
            return rel, 'no song'
        tm = song.timing
        if len(tm.bpms) != 1 or tm.stops or tm.delays or tm.warps:
            return rel, 'tempo changes'
        env, beat, dt = labaudio.envelopes(song.music)
        det_bpm, comb_phase = labaudio.detect_tempo(env, dt, None)
        _, phase = labaudio.detect_tempo(env, dt, beat)
        wave = wavestrip.analyse(song.music) or {}
        a, rate = chartsync._decode(song.music)
        sal = ddcplace.salience((a / 32768.0).astype(np.float32), difficulties=(0, 1, 2, 3, 4))
        meta = {'rel': rel, 'title': song.title, 'bpm': float(tm.bpms[0][1]), 'offset': float(tm.offset),
                'length': len(env) * dt, 'dt': dt, 'det_bpm': det_bpm, 'comb_phase': comb_phase, 'phase': phase}
        np.savez_compressed(dst, meta=json.dumps(meta), env=env.astype(np.float32), beat=beat.astype(np.float32),
                            loud=np.asarray(wave.get('env', np.zeros(0)), np.float32),
                            pitch_class=np.asarray(wave.get('pitch_class', np.zeros(0)), np.int8),
                            pitch_strength=np.asarray(wave.get('pitch_strength', np.zeros(0)), np.float32),
                            sal=sal.astype(np.float16))
        return rel, 'ok'
    except Exception as e:
        return rel, 'error: %r' % e


def grid_build(out, every=4, limit=None, workers=8):
    import multiprocessing as mp
    os.makedirs(out, exist_ok=True)
    todo = candidates()[::every]
    todo = todo[:limit] if limit else todo
    print('%d official songs (every %s of %d steady-tempo candidates)' % (len(todo), _nth(every), len(candidates())))
    t0, counts = time.time(), {}
    with mp.Pool(workers, initializer=_low_priority) as pool:
        for i, (rel, res) in enumerate(pool.imap_unordered(grid_one, [(f, r, out) for f, r in todo])):
            counts[res.split(':')[0]] = counts.get(res.split(':')[0], 0) + 1
            if res.startswith('error') or (i + 1) % 25 == 0:
                print('%4d/%d %.0fs  %s  %s' % (i + 1, len(todo), time.time() - t0, rel, res), flush=True)
    print('analysed in %.0fs:' % (time.time() - t0), counts)


def _nth(n):
    return {1: 'song', 2: '2nd', 3: '3rd'}.get(n, '%dth' % n)


def _fold(x, p):
    return (x + p / 2) % p - p / 2


def _phase_error(beat_time, spb_d, offset, spb_t, at):
    """Detected beat grid vs the official one near song time `at`, folded to half a beat (s; > 0 = late)."""
    return _fold(((beat_time - at) % spb_d) - ((-offset - at) % spb_t), spb_t)


def _bpm_class(det, truth):
    if abs(det - truth) < 0.005:
        return 'exact'
    if abs(det - truth) <= 0.1:
        return 'within 0.1'
    if abs(det * 2 - truth) <= 0.1:
        return 'half'
    if abs(det / 2 - truth) <= 0.1:
        return 'double'
    if abs(det * 1.5 - truth) <= 0.1 or abs(det / 1.5 - truth) <= 0.1:
        return 'x1.5'
    return 'other'


def grid_rows(out):
    """One dict per cached song: bpm class, phase errors of the old and new methods, downbeat results."""
    import labbeat
    rows = []
    for f in sorted(os.listdir(out)):
        if not f.endswith('.npz'):
            continue
        with np.load(os.path.join(out, f)) as z:
            d = {k: z[k] for k in z.files}
        m = json.loads(str(d['meta']))
        bpm_t, off, L = m['bpm'], m['offset'], m['length']
        bpm_d, phase, comb = m['det_bpm'], m['phase'], m['comb_phase']
        spb_t, spb_d = 60.0 / bpm_t, 60.0 / bpm_d
        r = {'rel': m['rel'], 'group': m['rel'].split('/')[0], 'bpm_t': bpm_t, 'bpm_d': bpm_d, 'spb': spb_t,
             'bpm_class': _bpm_class(bpm_d, bpm_t)}
        rows.append(r)
        if abs(bpm_d - bpm_t) > 0.1:
            continue
        sal, loud, pc, ps = d['sal'].astype(np.float32), d['loud'], d['pitch_class'], d['pitch_strength']
        at = L / 2                                       # compare mid-song so a 0.02 BPM difference cannot matter
        # old: band-flux phase, loudness-rise downbeat (labaudio.analyse)
        beats = labbeat.beats_from(phase + labbeat.BIAS, spb_d, L)
        down = int(np.argmax(labbeat.loudness_rise_votes(labbeat.per_beat_loudness(loud, beats, spb_d))))
        r['old_phase_err'] = _phase_error(phase + labbeat.BIAS, spb_d, off, spb_t, at)
        r['old_down'] = (down - (-int(np.round((beats[0] + off) / spb_t))) % 4) % 4
        # new: DDC choice + DDC fine phase, combined downbeat vote (labbeat.grid_start)
        p1, info = labbeat.choose_phase(bpm_d, comb, L, sal, phase)
        r['flux_right'] = abs(r['old_phase_err']) <= spb_t / 4
        r['ddc_right'] = abs(_phase_error(p1 + labbeat.BIAS, spb_d, off, spb_t, at)) <= spb_t / 4
        r['ddc_margin'] = info.get('margin', 0.0)
        t0, info = labbeat.grid_start(bpm_d, comb, L, sal, loud, pc, ps, flux_phase=phase)
        pf = info['phase']
        r['new_phase_err'] = _phase_error(pf + labbeat.BIAS, spb_d, off, spb_t, at)
        beats = labbeat.beats_from(pf + labbeat.BIAS, spb_d, L)
        r['new_down'] = (info['down'] - (-int(np.round((beats[0] + off) / spb_t))) % 4) % 4
        r['windows'] = labbeat.phase_by_window(sal, bpm_d, pf, L)
    return rows


def grid_report(rows):
    groups = sorted({r['group'] for r in rows}) + ['ALL']

    def pick(g):
        return [r for r in rows if g == 'ALL' or r['group'] == g]

    def pc(xs):
        return '%5.1f%%' % (100.0 * np.mean(xs)) if len(xs) else '  n/a '

    print('\n=== BPM: detect_tempo vs the simfile (%d songs)' % len(rows))
    keys = ('exact', 'within 0.1', 'half', 'double', 'x1.5', 'other')
    print('%-14s %5s  ' % ('group', 'n') + ' '.join('%10s' % k for k in keys))
    for g in groups:
        rs = pick(g)
        print('%-14s %5d  ' % (g, len(rs)) + ' '.join('%10s' % pc([r['bpm_class'] == k for r in rs]) for k in keys))
    ok = [r for r in rows if 'old_phase_err' in r]
    print('\n=== beat phase, songs with the BPM within 0.1 (%d): error at mid-song vs the official beats' % len(ok))
    print('%-14s %5s  %-38s  %-38s' % ('', '', 'old: band flux (labaudio.analyse)', 'new: DDC choice + DDC fine (labbeat)'))
    print('%-14s %5s  %s  %s' % ('group', 'n', '<=20ms  <=1/8beat  half-flip  p5/50/95', '<=20ms  <=1/8beat  half-flip  p5/50/95'))
    for g in groups:
        rs = [r for r in pick(g) if 'old_phase_err' in r]
        cells = []
        for key in ('old_phase_err', 'new_phase_err'):
            e = np.array([r[key] for r in rs])
            spb = np.array([r['spb'] for r in rs])
            flip = np.abs(np.abs(e) - spb / 2) < 0.025
            pcs = np.percentile(1000 * e[~flip], [5, 50, 95]).round(0) if (~flip).any() else [0, 0, 0]
            cells.append('%s  %s     %s   %+4.0f/%+4.0f/%+4.0f' % (pc(np.abs(e) <= 0.02), pc(np.abs(e) <= spb / 8), pc(flip), *pcs))
        print('%-14s %5d  %s  %s' % (g, len(rs), cells[0], cells[1]))
    fr, dr = np.array([r['flux_right'] for r in ok]), np.array([r['ddc_right'] for r in ok])
    print('beat/off-beat choice: band flux right %s, DDC right %s; they disagree on %d songs (DDC right %d, flux right %d), both wrong %d'
          % (pc(fr), pc(dr), int((fr != dr).sum()), int((dr & ~fr).sum()), int((fr & ~dr).sum()), int((~fr & ~dr).sum())))
    marg = np.array([r['ddc_margin'] for r in ok])
    for th in (0.1, 0.3):
        print('  DDC margin < %.1f: %d songs, DDC right %s, flux right %s; margin >= %.1f: %d songs, DDC right %s'
              % (th, (marg < th).sum(), pc(dr[marg < th]), pc(fr[marg < th]), th, (marg >= th).sum(), pc(dr[marg >= th])))
    print('\n=== downbeat, songs whose phase is right (within 1/8 beat): which official beat of 4 was called "1"')
    print('%-14s   %-34s   %-34s' % ('', 'old: loudness rise, on its own grid', 'new: loudness + novelty + chroma votes'))
    print('%-14s   %s   %s' % ('group', '  n   right   half   +1beat  -1beat', '  n   right   half   +1beat  -1beat'))
    for g in groups:
        cells = []
        for key, pe in (('old_down', 'old_phase_err'), ('new_down', 'new_phase_err')):
            rs = [r for r in pick(g) if pe in r and abs(r[pe]) <= r['spb'] / 8]
            ds = np.array([r[key] for r in rs])
            cells.append('%3d  %s %s %s %s' % (len(rs), pc(ds == 0), pc(ds == 2), pc(ds == 1), pc(ds == 3)))
        print('%-14s   %s   %s' % (g, cells[0], cells[1]))
    print('\n=== whole grid right (phase within 1/8 beat and the downbeat right), songs with the BPM within 0.1')
    for g in groups:
        rs = [r for r in pick(g) if 'old_phase_err' in r]
        old = [abs(r['old_phase_err']) <= r['spb'] / 8 and r['old_down'] == 0 for r in rs]
        new = [abs(r['new_phase_err']) <= r['spb'] / 8 and r['new_down'] == 0 for r in rs]
        print('%-14s n=%3d  old %s  new %s' % (g, len(rs), pc(old), pc(new)))
    dev = [abs(1000 * w[1]) for r in ok for w in r['windows'] if w[2] >= 1.5]
    if dev:
        print('\n=== grid steadiness (labbeat.phase_by_window, 20 s windows): |window phase - song phase| p50/p95/max = %.0f/%.0f/%.0f ms on %d windows'
              % (np.percentile(dev, 50), np.percentile(dev, 95), max(dev), len(dev)))
    print('\ntempo misses:')
    for r in rows:
        if r['bpm_class'] not in ('exact', 'within 0.1'):
            print('  %-50s official %7.2f  detected %7.2f  (%s)' % (r['rel'], r['bpm_t'], r['bpm_d'], r['bpm_class']))


def grid(out, every=4, limit=None, workers=8):
    """Benchmark labbeat's phase and downbeat choice against official charts: build the cache, then report."""
    grid_build(out, every, limit, workers)
    rows = grid_rows(out)
    grid_report(rows)
    return rows


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('cmd', choices=['build', 'cues', 'calibrate', 'eval', 'fit', 'grid'])
    ap.add_argument('--out')
    ap.add_argument('--limit', type=int)
    ap.add_argument('--every', type=int, default=4, help='grid: take every Nth candidate song')
    ap.add_argument('--workers', type=int, default=8)
    o = ap.parse_args()
    if o.out is None:
        o.out = GRID_OUT if o.cmd == 'grid' else DEFAULT_OUT
    if o.cmd == 'grid':
        grid(o.out, o.every, o.limit, o.workers)
    elif o.cmd == 'build':
        build(o.out, o.limit, o.workers)
    elif o.cmd == 'cues':
        build_cues(o.out, o.workers)
    elif o.cmd == 'calibrate':
        calibrate(load(o.out))
    elif o.cmd == 'eval':
        compare(*split(load(o.out)))
    elif o.cmd == 'fit':
        w = fit_placement(load(o.out))
        dst = os.path.join(HERE, 'data-static', 'lab_placement.json')
        with open(dst, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(w, f, indent=1)
        print('wrote', dst)
