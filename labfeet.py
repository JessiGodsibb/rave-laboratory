"""Which foot takes each arrow, and the step patterns that makes, for Lab mode charts.

Feet are worked out with a small dynamic program: from Left foot on Left and Right foot on Right, each single
arrow goes to the foot that keeps the whole chart cheapest to dance. A doublestep (the same foot on two panels in
a row) costs the most, then a foot crossing to the far side (crossover), then swapping feet on one panel
(footswitch). Jumps put a foot on each panel, left-most panel for the left foot; a foot holding a freeze stays
put and the other one takes every arrow until the freeze ends.

Pattern names follow the DDR / StepMania community's definitions (ZiV DDR dictionary thread 1769, ddrcommunity.com
"basic patterns", sorae's crossover guide, BrotherMojo's "Charting Beyond The Basics"):
  stairs      4 single arrows touching all panels in one sweep: L D U R, L U D R, R U D L, R D U L
  candle      Up/Down, then a side arrow, then the other of Up/Down, with the same foot going over the middle
  crossover   a side arrow taken by the far foot (Left with the right foot or Right with the left)
  doublestep  the same foot on two different panels in a row (the most common unintended flaw)
  footswitch  the same panel twice in a row with alternating feet
  jack        the same panel twice in a row with the same foot
  drill       5+ arrows alternating between the same two panels
  gallop      two arrows a 16th apart with at least an 8th of space on either side
  quick U/D   Up then Down (or back) less than a beat apart (hard to read at easier levels)
  freeze taps arrows stepped by the other foot while a freeze is held
  stream      a measure or more of steady 8ths or faster
  jump        two panels at once

analyse(notes) -> {'feet': {tick: 'L'|'R'|'LR'}, 'marks': [(tick, name, detail)], 'counts': {name: n}}
"""
TICKS = 48
X = {0: -1.0, 1: 0.0, 2: 0.0, 3: 1.0}           # left-to-right position of each panel
PANEL = 'LDUR'
STAIRS = {(0, 1, 2, 3), (0, 2, 1, 3), (3, 2, 1, 0), (3, 1, 2, 0)}
COST = {'doublestep': 10.0, 'crossover': 4.0, 'lateral': 25.0, 'footswitch': 3.0, 'jack': 0.2}


def _rows(notes):
    rows = {}
    for n in notes:
        if n.kind != 'mine':
            rows.setdefault(n.tick, []).append(n)
    return [(t, sorted(rows[t], key=lambda n: n.col)) for t in sorted(rows)]


def _step_cost(state, foot, col, gap):
    """Cost of `foot` stepping on `col` from state (left panel, right panel, foot that moved last)."""
    lp, rp, last = state
    here, other = (lp, rp) if foot == 'L' else (rp, lp)
    cost = 0.0
    if last == foot:
        if here == col:
            cost += COST['jack']
        elif gap < 2 * TICKS:
            cost += COST['doublestep']                    # long gaps: stepping twice with one foot is fine
        else:
            cost += 0.5
    if other == col:
        cost += COST['footswitch']
    nl, nr = (col, rp) if foot == 'L' else (lp, col)
    if X[nl] > X[nr]:
        cost += COST['lateral'] if (nl, nr) == (3, 0) else COST['crossover']
    return cost, (nl, nr, foot)


def assign(notes):
    """[(tick, cols, feet)] for every row, feet 'L', 'R' or 'LR'."""
    rows = _rows(notes)
    if not rows:
        return []
    ends = {}                                              # col -> tick its freeze ends, per row index
    INF = float('inf')
    states = {(0, 3, None): (0.0, [])}
    last_t = None
    for t, row in rows:
        held = {c for c, e in ends.items() if e > t}
        cols = [n.col for n in row]
        gap = t - last_t if last_t is not None else 99 * TICKS
        new = {}
        for st, (cost, path) in states.items():
            lp, rp, last = st
            options = []
            if len(cols) >= 2:
                a, b = cols[0], cols[-1]
                if X[a] > X[b] or (X[a] == X[b] and a > b):
                    a, b = b, a
                options.append((cost, (a, b, None), 'LR'))
            else:
                col = cols[0]
                for foot in ('L', 'R'):
                    here = lp if foot == 'L' else rp
                    if here in held and here != col:
                        continue                                   # that foot is holding a freeze
                    dc, ns = _step_cost(st, foot, col, gap)
                    options.append((cost + dc, ns, foot))
                if not options:
                    dc, ns = _step_cost(st, 'L' if last == 'R' else 'R', col, gap)
                    options.append((cost + dc + 50.0, ns, ns[2]))
            for c, nxt, f in options:
                if c < new.get(nxt, (INF,))[0]:
                    new[nxt] = (c, path + [(t, cols, f)])
        states = new
        for n in row:
            if n.kind in ('hold', 'roll'):
                ends[n.col] = n.tick + n.length
        last_t = t
    return min(states.values(), key=lambda v: v[0])[1]


def analyse(notes):
    seq = assign(notes)
    marks = []
    holds = [n for n in notes if n.kind in ('hold', 'roll')]
    feet = {t: f for t, _, f in seq}
    singles = [(t, cols[0], f) for t, cols, f in seq if len(cols) == 1]
    prev = None
    for i, (t, cols, f) in enumerate(seq):
        if len(cols) >= 2:
            marks.append((t, 'jump', PANEL[cols[0]] + PANEL[cols[-1]]))
            prev = (t, None, 'LR')
            continue
        col = cols[0]
        if prev and prev[1] is not None:
            pt, pc, pf = prev
            gap = t - pt
            if pc == col:
                marks.append((t, 'jack' if pf == f else 'footswitch', PANEL[col]))
            elif pf == f and gap < 2 * TICKS:
                marks.append((t, 'doublestep', '%s-%s with the %s foot' % (PANEL[pc], PANEL[col], 'left' if f == 'L' else 'right')))
            if {pc, col} == {1, 2} and gap < TICKS:
                marks.append((t, 'quick U/D', PANEL[pc] + '-' + PANEL[col]))
        if (f == 'L' and col == 3) or (f == 'R' and col == 0):
            marks.append((t, 'crossover', '%s with the %s foot' % (PANEL[col], 'left' if f == 'L' else 'right')))
        prev = (t, col, f)
    for i in range(len(singles) - 2):
        (t1, a, f1), (t2, b, f2), (t3, c, f3) = singles[i:i + 3]
        if t3 - t1 <= 3 * TICKS and {a, c} == {1, 2} and b in (0, 3) and f1 == f3 != f2:
            marks.append((t1, 'candle', PANEL[a] + PANEL[b] + PANEL[c]))
    for i in range(len(singles) - 3):
        run = singles[i:i + 4]
        if tuple(c for _, c, _ in run) in STAIRS and run[-1][0] - run[0][0] <= 4 * TICKS:
            marks.append((run[0][0], 'stairs', ''.join(PANEL[c] for _, c, _ in run)))
    i = 0
    while i < len(seq) - 4:                               # drills: quick alternation, no jumps in between
        if len(seq[i][1]) != 1 or len(seq[i + 1][1]) != 1 or seq[i][1] == seq[i + 1][1]:
            i += 1
            continue
        a, b = seq[i][1][0], seq[i + 1][1][0]
        j = i + 1
        while (j + 1 < len(seq) and len(seq[j + 1][1]) == 1 and seq[j + 1][0] - seq[j][0] <= TICKS // 2
               and seq[j + 1][1][0] == (a if (j + 1 - i) % 2 == 0 else b)):
            j += 1
        if j - i + 1 >= 5 and seq[i + 1][0] - seq[i][0] <= TICKS // 2:
            marks.append((seq[i][0], 'drill', '%s%s x%d' % (PANEL[a], PANEL[b], j - i + 1)))
            i = j + 1
        else:
            i += 1
    ticks = [t for t, _, _ in seq]
    for i in range(1, len(ticks)):
        g = ticks[i] - ticks[i - 1]
        if g == TICKS // 4 and (i < 2 or ticks[i - 1] - ticks[i - 2] >= TICKS // 2) \
                and (i + 1 >= len(ticks) or ticks[i + 1] - ticks[i] >= TICKS // 2):
            marks.append((ticks[i - 1], 'gallop', ''))
    run_start = 0
    for i in range(1, len(ticks) + 1):
        if i == len(ticks) or ticks[i] - ticks[i - 1] > TICKS // 2:
            if ticks[i - 1] - ticks[run_start] >= 4 * TICKS and i - run_start >= 8:
                marks.append((ticks[run_start], 'stream', '%d steps' % (i - run_start)))
            run_start = i
    for h in holds:
        taps = [t for t in ticks if h.tick < t < h.tick + h.length]
        others = [n for n in holds if n is not h and n.tick == h.tick]
        if others and h.col < others[0].col:
            marks.append((h.tick, 'double freeze', PANEL[h.col] + PANEL[others[0].col]))
        if taps:
            marks.append((h.tick, 'freeze taps', '%s held, %d taps' % (PANEL[h.col], len(taps))))
    marks.sort(key=lambda m: m[0])
    counts = {}
    for _, name, _ in marks:
        counts[name] = counts.get(name, 0) + 1
    return {'feet': feet, 'marks': marks, 'counts': counts}


PROBLEMS = ('doublestep', 'crossover', 'footswitch', 'quick U/D')


def problems(result, meter):
    """Marks that official DDR charts avoid at this level (from the guides above and the Lab's measurements)."""
    bad = []
    for t, name, detail in result['marks']:
        if name == 'doublestep' or (name == 'crossover' and meter < 8) or (name == 'footswitch' and meter < 10) \
                or (name == 'quick U/D' and meter < 8):
            bad.append((t, name, detail))
    return bad


def by_measure(result, m_from=1, m_to=10 ** 6, measure=4 * TICKS):
    """{measure number: 'stairs LDUR, jump LR, ...'} for the marks in m_from..m_to."""
    out = {}
    for t, name, detail in result['marks']:
        m = t // measure + 1
        if m_from <= m <= m_to:
            beat = (t % measure) / float(TICKS) + 1
            out.setdefault(m, []).append('%s%s @%s' % (name, ' ' + detail if detail else '', ('%.2f' % beat).rstrip('0').rstrip('.')))
    return {m: ', '.join(v) for m, v in out.items()}
