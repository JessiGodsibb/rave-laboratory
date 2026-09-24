"""Lab mode chat: talk to Claude or a local Ollama model about the chart that is open in the editor.

The model sees the song's shape (BPM, loudness per measure, repeated measures), the open chart in a compact
text form, and where the editor cursor/selection is. It answers with JSON: something to say, plus edit
actions (labchart.ACTION_HELP) that the editor applies as one undoable step.

Provider 'auto' uses Claude Code when it is installed (the player's Claude subscription, no API credits), then the
Claude API when a key is set up, then Ollama when it is running, then the built-in generator only.
If a provider fails in auto mode the next one answers, and the reply says why.
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

import glob

import claudecode
import coach
import labchart
import labfeet
import labpatterns
import paths
import simfile

NOTES_PATH = os.path.join(paths.DATA, 'design-notes.jsonl')

SYSTEM = """You are the step-chart assistant inside Rave Laboratory's Lab mode, a DDR-style editor for a 4-panel pad \
(Left, Down, Up, Right). You and the player edit the chart together; they can also drag arrows with the mouse.

Every message from the player comes with the current song and chart. Measures are numbered from 1, four beats each.
Chart notation, one measure: "1 L | 1.5 D | 2 UR | 3 R~2 | 4 *U"
  beat within the measure (1, 1.5, 2.25, 3+1/3 for triplets), then panels: several letters = a jump,
  ~N after a panel = freeze arrow N beats long, ^N = roll, * before a panel = mine. "-" = empty measure.

Reply with ONE JSON object and nothing else:
{"say": "short friendly reply, 1-3 sentences, plain text", "actions": [ ... ]}
Actions (leave the list empty when just talking):
""" + labchart.ACTION_HELP + """

How to work:
- For a new chart or a big change ("easier", "more jumps", "fewer freezes") use generate with style values; it follows \
the music's rhythm and repeats patterns when the music repeats. Use a new seed for "try again".
- For precise changes to a few measures use write (or copy/transform). Only write measures that exist in the song.
- Levels (official DDR medians): 1-3 beginner (0.7-1.1 steps per second, on the beat), 4-6 easy (1.3-1.9, on the \
beat), 7-9 medium (2.2-2.8, some 8th notes), 10-12 (3.1-3.9, a third 8ths), 13+ hard (4.4+, 16ths).
- What makes charts feel good for these players: steps on the beat, the same rhythm and arrows reused when the music \
repeats, some jacks (same arrow twice) are fine, no crossovers or twisted stances below level 10, no quick 8th-note \
Up/Down swaps below level 8, feet returning to Left/Right, freezes on held notes and long vocals.
- TARGET gives official DDR medians for the open chart's level at this song's tempo; when you write measures, stay \
close to its steps per measure and shares. REFERENCE, when present, shows a few measures from official charts in the \
player's library at that level and a similar tempo: follow how their rhythms and arrows move. Style only: never copy \
them into this song.
- LYRICS (when present) are the song's timed lyrics: measure, beat and line. Use them to find where words and \
chants are sung. When a motif must come back every time a lyric or riff returns, use the repeat action instead of \
guessing measure numbers.
- CUES list, for measures near the cursor, the beats where the step placement model (fitted on official DDR charts, \
reading the audio) expects steps at this level, and held notes (good freeze spots). You cannot hear the song: \
trust LYRICS and CUES over the loudness map for timing.
- PATTERNS is how a DDR player's feet would dance the open chart (stairs, candles, crossovers, doublesteps, jacks, \
freeze taps...) and the problems official charts avoid at this level. Fix listed problems when you touch those \
measures. Rules from the charting guides: no doublesteps; crossovers only from level 8 unless the player asks; \
the other foot taps while a freeze is held; switch which foot holds freezes; start freezes where a note is held.
- PLAYER NOTES are what the player typed (F2) after playtests and while editing; LAST PLAYTEST is their most recent \
run of this song, measure by measure: misses and goods show where the steps are hard or wrong, and its late/early \
flags are relative to the rest of that run. Treat both as feedback on the STEPS and act on them without being asked \
twice. They are never a reason to change the offset (see TIMING).
- The generate action places steps with a model fitted on 915 official DDR songs and picks arrows the way the \
official charts in the player's library move; you do not need training data of your own.
- TIMING. You cannot hear the song, and a playtest cannot tell you whether the chart is on the music: players step \
to the ARROWS, so a whole-run late or early median is the player's own habit or the machine (PLAYER TIMING shows \
their usual habit next to this run). Never change the song offset because of a median, a per-measure late/early \
flag, misses, or a feeling that the chart "drifts": a chart at one BPM cannot drift (a wrong BPM shows as trouble \
that grows through the song; say so and ask before touching bpm). Only these may move the beat grid:
  1. the player says the arrows are off by half a beat, a beat, or half a measure, or wants the steps on a different \
pulse: use shift_beats with exactly that amount and say which way the arrows moved;
  2. GRID CHECK reports a confident error of 15 ms or more: use sync_grid, which applies the measured correction \
exactly. Never pick a number of milliseconds yourself;
  3. GRID CHECK says the beat grid moves part-way through the song (a mashup, an edited gap) and the player confirms \
it by ear: use split_grid at the measure where it changes.
  If GRID CHECK says in sync and the player still feels off, look at the steps instead (jacks, off-beats, steps \
where nothing plays, the level) or ask which pulse they are hearing. set_song has no offset.
- RECORDED measures were stepped to the music by the player: shift_beats and split_grid keep them on the music \
while the rest of the chart moves with the grid.
- If the player asks about something in the song (a drop, the chorus), use LYRICS, then the loudness map.
- Mention measure numbers in "say" so the player can find your change."""


def claude_available():
    if os.environ.get('ANTHROPIC_API_KEY') or os.environ.get('ANTHROPIC_AUTH_TOKEN') or os.environ.get('ANTHROPIC_PROFILE'):
        return True
    home = os.path.expanduser('~')
    return any(os.path.isdir(os.path.join(home, p)) for p in ('.config/anthropic', 'AppData/Roaming/anthropic'))


PROVIDERS = ['auto', 'claude-code', 'claude', 'ollama', 'built-in']


def provider_chain(setting):
    """Providers to try in order."""
    if setting in PROVIDERS[1:]:
        return [setting]
    chain = []
    if claudecode.installed():
        chain.append('claude-code')
    if claude_available():
        chain.append('claude')
    return chain + ['ollama', 'built-in']


def pick_provider(setting):
    return provider_chain(setting)[0]


def context_block(project, diff, cursor_measure, selection, runs_dirs=(), player='', sync=None):
    an = project.analysis or {}
    chart = project.chart(diff)
    charts = ', '.join('%s %d (%d arrows)%s' % (c.diff, c.meter, len(c.notes), ' <- open' if c.diff == diff else '')
                       for c in project.charts) or 'none yet'
    breaks = ''
    if getattr(project, 'shifts', None):
        breaks = ', grid breaks at ' + ', '.join('m%d (%+.3f s)' % (int(b) // 4 + 1, v) for b, v in project.shifts)
    lines = ['SONG: "%s"%s, %.2f BPM, offset %.3f s%s, %.0f s long, %d measures%s' % (
        project.title, ' by ' + project.artist if project.artist else '', project.bpm, project.offset, breaks,
        an.get('length', 0), an.get('measures', 0), ', key ' + an['key'] if an.get('key') else ''),
        'SONG MAP (measure:loudness 0-9, =mN sounds like measure N): ' + labchart.song_map(project),
        'CHARTS: ' + charts]
    if chart is not None:
        lines.append('OPEN CHART: %s level %d, stats %s' % (diff, chart.meter, json.dumps(chart.stats(project.bpm))))
    else:
        lines.append('OPEN CHART: %s (empty, not created yet)' % diff)
    where = 'EDITOR: cursor at measure %d' % cursor_measure
    if selection:
        where += ', player has measures %d-%d selected' % selection
    lines.append(where)
    meter = chart.meter if chart is not None else labchart.DEFAULT_METER.get(diff, 5)
    lines.append('TARGET for level %d at %.0f BPM (official DDR medians): %s' % (
        meter, project.bpm, labchart.level_target(meter, project.bpm)))
    lines += reference_lines(project, meter)
    lo, hi = (selection[0] - 2, selection[1] + 2) if selection else (cursor_measure - 6, cursor_measure + 14)
    lo, hi = max(1, lo), min(max(an.get('measures', 0), 1), hi)
    lines += lyric_lines(project)
    lines += cue_lines(project, diff, meter, lo, hi)
    if chart is not None and chart.notes:
        lines += pattern_lines(chart, meter, lo, hi)
    lines += note_lines(project)
    run = last_run(project, runs_dirs)
    lines += playtest_lines(project, runs_dirs, run)
    lines += player_timing_lines(project, runs_dirs, player, run)
    lines += grid_check_lines(project, sync if sync is not None else getattr(project, 'sync', None))
    if getattr(project, 'recorded', None):
        lines.append('RECORDED: the player stepped measures %s themselves in free mode; keep them unless asked.'
                     % ', '.join('%d-%d' % tuple(r) for r in project.recorded[-6:]))
    if chart is not None and chart.notes:
        lines.append('NOTES:\n' + labchart.chart_digest(project, chart, cursor_measure))
    return '\n'.join(lines)


def _mb(project, t):
    tick = project.tick_of_time(t)
    return 'm%d b%s' % (tick // labchart.MEASURE + 1, labchart._num(round((tick % labchart.MEASURE) / 12.0) / 4.0 + 1))


def lyric_lines(project):
    ly = project.lyrics or {}
    if not ly.get('lines'):
        return []
    out = ['LYRICS (%s; measure and beat where each line starts):' % ly.get('source', '')]
    out += ['  %s %s' % (_mb(project, t), w) for t, w in ly['lines'] if t >= -1]
    return out


def cue_lines(project, diff, meter, lo, hi):
    an = project.analysis or {}
    if not an.get('grid'):
        return []
    probs = labchart.slot_probs(an, diff, meter)
    richer = labchart.slot_probs(an, 'Challenge' if meter + 3 >= 10 else diff, min(19, meter + 3))
    held = {}
    for tick, length in an.get('held') or []:
        held.setdefault(tick // labchart.MEASURE + 1, []).append(
            'b%s~%s' % (labchart._num((tick % labchart.MEASURE) / float(labchart.TICKS) + 1), labchart._num(length / float(labchart.TICKS))))
    out = []
    for m in range(lo, hi + 1):
        bits = []
        if probs is not None and m - 1 < len(probs):
            beats = [labchart._num(k / 4.0 + 1) for k in range(16) if probs[m - 1][k] >= 0.4]
            if beats:
                bits.append('steps likely on ' + ' '.join(beats))
            if richer is not None and m - 1 < len(richer):
                more = [labchart._num(k / 4.0 + 1) for k in range(16) if richer[m - 1][k] >= 0.4]
                if more and more != beats:
                    bits.append('at level %d: %s' % (min(19, meter + 3), ' '.join(more)))
        if m in held:
            bits.append('held note ' + ' '.join(held[m]))
        if bits:
            out.append('  m%d: %s' % (m, ' · '.join(bits)))
    return ['CUES (measures %d-%d, level %d):' % (lo, hi, meter)] + out if out else []


def pattern_lines(chart, meter, lo, hi):
    r = labfeet.analyse(chart.notes)
    counts = ', '.join('%s %d' % kv for kv in sorted(r['counts'].items(), key=lambda kv: -kv[1]))
    out = ['PATTERNS (open chart): %s' % (counts or 'none')]
    bad = labfeet.problems(r, meter)
    if bad:
        worst = {}
        for t, name, detail in bad:
            worst.setdefault(name, []).append(str(t // labchart.MEASURE + 1))
        out.append('  problems at level %d: %s' % (meter, '; '.join('%s in m%s' % (k, ','.join(sorted(set(v), key=int)[:12]))
                                                                      for k, v in worst.items())))
    for m, text in sorted(labfeet.by_measure(r, lo, hi).items()):
        out.append('  m%d: %s' % (m, text))
    return out


def note_lines(project, n=6):
    try:
        with open(NOTES_PATH, encoding='utf-8') as f:
            notes = [json.loads(line) for line in f if line.strip()]
    except (OSError, ValueError):
        return []
    mine = [x for x in notes if x.get('song') == project.rel and x.get('note')][-n:]
    if not mine:
        return []
    out = ['PLAYER NOTES (F2, oldest first):']
    for x in mine:
        where = x.get('screen', '')
        if x.get('song_time') not in (None, '') and where != 'results':
            where += ' at %s' % _mb(project, float(x['song_time']))
        out.append('  [%s, %s%s%s] %s' % (x.get('time', ''), where, ', ' + x['chart'] if x.get('chart') else '',
                                          ', score %s' % x['score'] if x.get('score') else '', x['note']))
    return out


def _read_run(path):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def last_run(project, runs_dirs):
    """The player's most recent run of this song (any difficulty), or None."""
    safe = ''.join(ch if ch.isalnum() else '_' for ch in project.rel)[-60:]
    files = []
    for d in runs_dirs or ():
        files += glob.glob(os.path.join(d, '*-%s*.json' % safe))
    return _read_run(max(files, key=os.path.getmtime)) if files else None


def player_baseline(runs_dirs, exclude_rel, n=8):
    """Medians (ms, > 0 = late) of the player's last n full runs on OTHER songs: how they usually step."""
    files = []
    for d in runs_dirs or ():
        files += glob.glob(os.path.join(d, '*.json'))
    files.sort(key=os.path.getmtime, reverse=True)
    out = []
    for f in files:
        if len(out) >= n:
            break
        if f.endswith('-partial.json'):
            continue
        run = _read_run(f)
        if not run or run.get('partial') or run.get('autoplay') or run.get('rel') == exclude_rel:
            continue
        t = run.get('timing') or {}
        if t.get('n', 0) >= 40:
            out.append(float(t['median_ms']))
    return out


def _ms(v):
    return 'on time' if abs(v) < 1 else '%d ms %s' % (round(abs(v)), 'late' if v > 0 else 'early')


def player_timing_lines(project, runs_dirs, player, run):
    """The player's usual timing next to this run's, so a whole-run shift is never read as chart error."""
    if not run or not (run.get('timing') or {}).get('n'):
        return []
    base = player_baseline(runs_dirs, project.rel)
    who = player or 'This player'
    med = float(run['timing'].get('median_ms', 0) or 0)
    if base:
        usual = sorted(base)[len(base) // 2]
        line = 'PLAYER TIMING: %s usually steps %s (median of %d recent full runs on other songs); on this run %s, so %s than usual.' % (
            who, _ms(usual), len(base), _ms(med), ('%d ms later' % round(med - usual)) if med - usual >= 1 else
            ('%d ms earlier' % round(usual - med)) if usual - med >= 1 else 'the same')
    else:
        line = 'PLAYER TIMING: %s stepped %s on this run (no other runs to compare with).' % (who, _ms(med))
    line += (' Players step to the ARROWS, so a whole-run shift is the player or the machine, never the beat grid: do not '
             'change the offset for it. Only GRID CHECK and the player\'s ears can show the chart is off the music.')
    return [line]


def grid_check_lines(project, sync):
    """The chart measured against the music (labaudio.grid_check), the only chart-vs-music evidence the model gets."""
    if not sync:
        return ['GRID CHECK: not measured yet (the song is still being analysed); do not change the offset.']
    lag = sync.get('lag_ms', 0)
    if sync.get('confident') and abs(lag) >= 15:
        line = ('GRID CHECK (chart beats vs audio onsets): the arrows are %d ms %s against the music (confident: use '
                'sync_grid, it applies exactly this).' % (abs(lag), 'EARLY' if lag > 0 else 'LATE'))
    elif sync.get('confident'):
        line = 'GRID CHECK (chart beats vs audio onsets): in sync (%+d ms).' % lag
    else:
        line = ('GRID CHECK (chart beats vs audio onsets): %+d ms but NOT confident (weak onsets): mention it, do not shift; '
                'ask the player to check by ear.' % lag)
    out = [line]
    if sync.get('offbeat', 0) >= 0.3:
        out.append('  the beats may be on the OFF-beat: a charter\'s steps fit the grid half a beat away (margin %.2f, right 98%% of '
                   'the time on official songs). Ask the player whether the arrows feel half a beat off; if so, shift_beats 0.5 '
                   '(or -0.5).' % sync['offbeat'])
    for t, secs, beats in sync.get('breaks') or []:
        m = int(project.tick_of_time(float(t)) // labchart.MEASURE + 1)
        out.append('  the beat grid seems to move %+.3f s (%+.2f beat) from around %d:%02d (about measure %d): a mashup or an '
                   'edit. Ask the player to confirm by ear, then split_grid at the measure where it changes.'
                   % (secs, beats, int(t) // 60, int(t) % 60, m))
    return out


def playtest_lines(project, runs_dirs, run=None):
    run = run if run is not None else last_run(project, runs_dirs)
    if not run:
        return []
    c = run.get('counts', {})
    t = run.get('timing') or {}
    head = 'LAST PLAYTEST (%s, %s %s%s): %s' % (
        run.get('time', ''), run.get('diff', ''), run.get('meter', ''), ', stopped part way' if run.get('partial') else '',
        ', '.join('%s %d' % (k, c[k]) for k in ('marvelous', 'perfect', 'great', 'good', 'miss', 'ok', 'ng') if c.get(k)))
    med_all = float(t.get('median_ms', 0) or 0) if t else 0.0
    if t:
        head += '; spread %.0f ms (the whole-run timing is in PLAYER TIMING)' % t.get('stdev_ms', 0)
    out = [head]
    chart = project.chart(run.get('diff')) if run.get('diff') else None
    if chart is not None and chart.notes:
        # the judge scores a step against the nearest arrow in that column, so on fast same-arrow repeats an
        # early step counts as late on the previous arrow: timing numbers mean little on such charts
        by_col = {}
        for n in chart.notes:
            if n.kind != 'mine':
                by_col.setdefault(n.col, []).append(project.time_of_tick(n.tick))
        close = total = 0
        for ts in by_col.values():
            ts.sort()
            for a, b in zip(ts, ts[1:]):
                total += 1
                close += b - a < 0.25
        if total and close / total > 0.3:
            out.append('  (this chart has many fast same-arrow repeats: an early step can be scored as late on the previous '
                       'arrow, so its timing numbers are unreliable)')
    per = {}
    for time_s, judge, off in run.get('steps') or []:
        m = project.tick_of_time(time_s) // labchart.MEASURE + 1
        d = per.setdefault(m, {'miss': 0, 'good': 0, 'great': 0, 'n': 0, 'off': []})
        d['n'] += 1
        if judge in d:
            d[judge] += 1
        if off is not None:
            d['off'].append(off)
    trouble = []
    for m in sorted(per):
        d = per[m]
        bits = ['%d %s' % (d[k], k) for k in ('miss', 'good') if d[k]]
        if len(d['off']) >= 3:
            med = sorted(d['off'])[len(d['off']) // 2] - med_all
            if abs(med) >= 45:
                bits.append('%d ms %s than the rest of the run' % (abs(med), 'later' if med > 0 else 'earlier'))
        if bits:
            trouble.append('m%d %s' % (m, ', '.join(bits)))
    for ng in run.get('freeze_ng') or []:
        trouble.append('%s freeze N.G.' % _mb(project, ng))
    if trouble:
        out.append('  trouble (later/earlier is relative to that run; the whole-run shift is the player, see PLAYER TIMING): '
                   + '; '.join(trouble[:30]))
    elif run.get('steps'):
        out.append('  no trouble spots')
    return out


def reference_lines(project, meter, n=3):
    ex = labpatterns.examples(meter, project.bpm, n, project.title)
    if not ex:
        return []
    out = ['REFERENCE (official charts from the player\'s library that play like level %d, near %.0f BPM; style only, '
           'do not copy):' % (meter, project.bpm)]
    for e in ex:
        out.append('  "%s" %s, %.0f BPM:' % (e['title'], simfile.DIFF_NAMES.get(e['diff'], e['diff']), e['bpm']))
        out += ['    bar %d: %s' % (i + 1, m) for i, m in enumerate(e['measures'])]
    return out


def parse_reply(text):
    """Find the JSON object in a model reply. Returns (say, actions)."""
    text = re.sub(r'<think>.*?</think>', '', text or '', flags=re.S).strip()
    m = re.search(r'```(?:json)?\s*(\{.*\})\s*```', text, re.S)
    raw = m.group(1) if m else text[text.find('{'):text.rfind('}') + 1] if '{' in text else ''
    try:
        d = json.loads(raw)
        if isinstance(d, dict):
            acts = d.get('actions') or []
            return str(d.get('say') or '').strip(), acts if isinstance(acts, list) else [acts]
    except ValueError:
        pass
    return text[:1200], []


# ---------------------------------------------------------------------------- providers

def _ask_claude(model, system, messages):
    try:
        import anthropic
    except ImportError:
        return None, 'Claude needs the anthropic package: pip install anthropic'
    client = anthropic.Anthropic(timeout=240.0)
    kwargs = dict(model=model, max_tokens=16000, system=system, messages=messages)
    try:
        if model == 'claude-opus-5':
            # thinking is on by default; medium effort keeps replies quick. Fallbacks re-run a declined request.
            resp = client.beta.messages.create(betas=['server-side-fallback-2026-07-01'], fallbacks='default',
                                               output_config={'effort': 'medium'}, **kwargs)
        elif model == 'claude-sonnet-5':
            resp = client.messages.create(thinking={'type': 'adaptive'}, output_config={'effort': 'medium'}, **kwargs)
        else:
            resp = client.messages.create(**kwargs)
    except anthropic.AuthenticationError:
        return None, 'auth'
    except anthropic.PermissionDeniedError:
        return None, 'Claude: this API key cannot use %s.' % model
    except anthropic.NotFoundError:
        return None, 'Claude: model %s was not found.' % model
    except anthropic.RateLimitError:
        return None, 'Claude: rate limited, try again in a minute.'
    except anthropic.APIStatusError as e:
        return None, 'Claude: API error %s.' % e.status_code
    except anthropic.APIConnectionError:
        return None, 'Claude: could not reach the API (network?).'
    except TypeError as e:
        if 'authentication' in str(e).lower():
            return None, 'auth'
        return None, 'Claude: unexpected request error (%s)' % e
    if resp.stop_reason == 'refusal':
        return None, 'Claude declined to answer that one.'
    text = '\n'.join(b.text for b in resp.content if b.type == 'text').strip()
    if resp.stop_reason == 'max_tokens' and '}' not in text[-5:]:
        return None, 'Claude ran out of room writing that; try a smaller range of measures.'
    return (text or None), (None if text else 'Claude returned no text.')


def _ask_ollama(system, messages):
    cfg = coach.load_config()
    url = cfg['ollama_url'].rstrip('/')
    models = coach.ollama_models(url)
    if models is None:
        return None, 'Ollama is not running at %s.' % url, ''
    general = [m for m in models if not re.search(r'coder|code|vl|vision|embed|llava', m, re.I)]
    model = cfg.get('lab_model') or cfg.get('ollama_model') or (general or models or [''])[0]
    if not model:
        return None, 'Ollama has no models installed (try: ollama pull qwen3:8b).', ''
    body = json.dumps({'model': model, 'stream': False, 'format': 'json', 'think': False,
                       'options': {'temperature': 0.4, 'num_ctx': 16384},
                       'messages': [{'role': 'system', 'content': system}] + messages}).encode()
    req = urllib.request.Request(url + '/api/chat', data=body, headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            text = json.load(r).get('message', {}).get('content', '')
    except (urllib.error.URLError, OSError, ValueError) as e:
        return None, 'Ollama request failed: %s' % e, model
    return (text or None), (None if text else 'Ollama returned no text.'), model


class ChatRequest:
    """One turn in a background thread. The editor polls .done, then reads .say / .actions / .error."""

    def __init__(self, setting, claude_model, history, context, user_text, claude_code_model='claude-sonnet-5'):
        self.setting, self.claude_model, self.claude_code_model = setting, claude_model, claude_code_model
        self.history, self.context, self.user_text = history, context, user_text
        self.say, self.actions, self.error = '', [], None
        self.label = ''
        self.done = False
        self.started = time.perf_counter()
        self.followup = None          # set by the editor after a "show" action
        threading.Thread(target=self._run, daemon=True).start()

    def _messages(self):
        msgs = []
        for h in self.history[-16:]:
            if h.get('role') in ('user', 'assistant') and h.get('text'):
                text = h['text'] + ('\n[applied: %s]' % '; '.join(h['log']) if h.get('log') else '')
                if msgs and msgs[-1]['role'] == h['role']:
                    msgs[-1]['content'] += '\n' + text
                else:
                    msgs.append({'role': h['role'], 'content': text})
        while msgs and msgs[0]['role'] != 'user':
            msgs.pop(0)
        turn = self.context + '\n\nPLAYER: ' + self.user_text
        if msgs and msgs[-1]['role'] == 'user':
            msgs[-1]['content'] += '\n\n' + turn
        else:
            msgs.append({'role': 'user', 'content': turn})
        return msgs

    def _run(self):
        try:
            msgs = self._messages()
            chain = provider_chain(self.setting)
            skipped = []
            for i, provider in enumerate(chain):
                last = i == len(chain) - 1
                text = err = None
                if provider == 'claude-code':
                    self.label = 'Claude Code (%s)' % self.claude_code_model
                    text, err = claudecode.ask(self.claude_code_model, SYSTEM, claudecode.transcript(msgs), name='lab')
                elif provider == 'claude':
                    self.label = 'Claude API (%s)' % self.claude_model
                    text, err = _ask_claude(self.claude_model, SYSTEM, msgs)
                    if err == 'auth':
                        err = 'Claude API: no valid API key (set ANTHROPIC_API_KEY and restart the game).'
                elif provider == 'ollama':
                    text, err, model = _ask_ollama(SYSTEM, msgs)
                    self.label = 'Ollama (%s)' % (model or '?')
                else:
                    self.label = 'built-in generator'
                    self.say, self.actions = builtin_reply(self.user_text)
                    break
                if err:
                    if last:
                        self.error = err
                    else:
                        skipped.append(err)
                    continue
                self.say, self.actions = parse_reply(text)
                if not self.say and not self.actions:
                    self.error = 'The model reply could not be read.'
                break
            if skipped and not self.error:
                self.say = '(%s)\n%s' % (' '.join(skipped), self.say)
        except Exception as e:           # never let the chat take the game down
            self.error = 'Chat failed: %s' % e
        self.done = True


def builtin_reply(text):
    """No AI available: understand a few plain requests so the buttons still work."""
    t = text.lower()
    diff = next((d for key, d in (('beginner', 'Beginner'), ('basic', 'Easy'), ('easy', 'Easy'), ('medium', 'Medium'),
                                  ('difficult', 'Medium'), ('hard', 'Hard'), ('expert', 'Hard'), ('challenge', 'Challenge'))
                 if re.search(r'\b%s\b' % key, t)), None)
    m = re.search(r'\b(?:level|lv|meter)\s*(\d{1,2})\b', t)
    act = {'do': 'generate'}
    if diff:
        act['difficulty'] = diff
    if m:
        act['meter'] = int(m.group(1))
    style = {}
    if 'easier' in t:
        style['density'] = 0.75
    if 'harder' in t or 'more steps' in t:
        style['density'] = 1.3
    if 'more jump' in t:
        style['jumps'] = 0.15
    if 'no jump' in t or 'fewer jump' in t:
        style['jumps'] = 0.0
    if 'more freeze' in t:
        style['freezes'] = 0.15
    if 'no freeze' in t or 'fewer freeze' in t:
        style['freezes'] = 0.0
    if style:
        act['style'] = style
    if any(w in t for w in ('generate', 'make', 'chart', 'again', 'easier', 'harder', 'jump', 'freeze', 'start')):
        return ('No AI model is available, so I used the built-in generator. Install and sign in to Claude Code '
                '(uses your Claude plan) or start Ollama to chat about changes.'), [act]
    return ('No AI model is available right now (sign in to Claude Code, or start Ollama). '
            'Try "generate easy level 4", "easier", "more freezes" or edit with the mouse.'), []
