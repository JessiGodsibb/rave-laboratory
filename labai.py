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
- For a new chart or a big change use generate; it follows the music's rhythm and reuses rhythms when the music \
repeats. Say what should change with adjust words, which the generator sizes for the chart's level: "more holds" = \
{"holds":"more"}, "blue notes" = {"blue_notes":"more"}, "fewer jacks" = {"jacks":"fewer"}, "too many footswitches" \
= {"crossovers":"avoid"}, "switches / crossovers" = {"crossovers":"allow"}, "easier" / "too hard" = {"steps": \
"fewer"}. Keep the level the player asked for (meter); "more varied" never means more steps or a harder chart. \
Use a new seed for "try again".
- Which part of the music the steps follow: official charts put 8th-note off-beats on the vocals and melody and \
16ths on the snare; the generator has learned that. When the player wants a section to follow something \
("step to the lyrics in the verse", "follow the violin in the bridge", "the chorus should hit the drums"), use \
generate with {"follow": "vocals" | "instruments" | "melody" | "drums"} and from_measure/to_measure for that section.
- VARIETY compares the open chart's arrows with official charts at its level and names what is off. "Boring", \
"no step variance", "just back and forth", "stomping": regenerate with {"variety":"more"} (plus {"jacks":"fewer"} if \
VARIETY says there are too many). "Too varied", "too random", "there should be patterns": {"variety":"less"}, which \
brings motifs back when the music repeats. Never fix variety by raising repeat.
- Building difficulties from each other ("motifs in Basic should build", "apply this chart's motifs to the other \
levels", "don't generate fresh"): generate each other difficulty with "base" set to the chart the player likes. A \
harder chart keeps all its steps and adds more; an easier one keeps the steps that level would have. Build upward \
in order (Basic from Beginner, Difficult from Basic...) when the player wants every level to grow from the same motifs.
- Learning from the player: when they record or write a pattern and want the rest like it, use fill_from on those \
measures (it copies them where the music comes back and makes new measures with the same rhythm style and arrow \
habits). To make a section move like other measures without copying them, generate with like_measures.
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


# ---------------------------------------------------------------------------- small local models

# Ollama models (qwen3:8b here) copied the example numbers from the full prompt into every chart and answered whole-
# chart feedback with a one-measure edit. They get this shorter prompt: only words, no numbers to copy.
LOCAL_SYSTEM = """You help a player edit a DDR step chart (4 panels: L D U R) in Rave Laboratory's Lab mode.
Reply with ONE JSON object and nothing else: {"say": "1-2 short sentences", "actions": [ ... ]}

Difficulties: Beginner, Easy (shown as BASIC), Medium (DIFFICULT), Hard (EXPERT), Challenge.
meter = the level number. Use exactly the level the player says: "difficult 9" = {"difficulty":"Medium","meter":9}.

Actions:
{"do":"generate","difficulty":"Easy","meter":5}
   makes or remakes a whole chart from the song. Optional:
   "adjust": what the player wants changed, in words. Keys: steps, holds, jumps, jacks, blue_notes, sixteenths:
             "more" | "fewer" | "none"; variety: "more" | "less"; crossovers: "allow" | "avoid";
             follow: "vocals" | "instruments" | "melody" | "drums" (which part of the music the steps follow).
   "base": "Easy"   build this chart on another difficulty's chart so its motifs carry over
   "from_measure": 20, "to_measure": 36   remake only those measures
{"do":"write","measure":12,"notes":"1 L | 2 D | 3 UR | 4 R~2"}   replace one measure (beat, then panels; ~2 = hold 2 beats)
{"do":"clear","from_measure":1,"to_measure":8}
{"do":"chart","difficulty":"Medium","meter":9}   switch to (or create) a difficulty
{"do":"repeat","from_measure":5,"to_measure":8}   copy a passage to every place the music repeats it
{"do":"fill_from","from_measure":5,"to_measure":8}   keep the player's measures and fill the rest like them
{"do":"shift_beats","beats":0.5}   only when the player says the arrows are half a beat or a beat off

How to answer:
- Feedback about the whole chart ("more holds", "too many footswitches", "too hard", "boring", "too random",
  "more varied") = generate the open chart again with adjust. Do not answer it with a single write.
- "more holds" = {"holds":"more"}. "too many footswitches" or "too many crossovers" = {"crossovers":"avoid"}.
  "boring", "more varied", "back and forth" = {"variety":"more"}. "too varied", "needs patterns" = {"variety":"less"}.
  "too hard", "unplayable", "too many steps" = {"steps":"fewer"}. "blue notes" = {"blue_notes":"more"}.
  "follow the singing / lyrics" = {"follow":"vocals"}; "the violin / guitar / synth" = {"follow":"instruments"};
  both = {"follow":"melody"}; "the drums / snare" = {"follow":"drums"}. For one section add from_measure/to_measure.
- "More varied" never means more steps or a higher level. Keep the level unless the player asks to change it.
- Use write only for a change the player points at in one or two measures.
"""

_LONG_SECTIONS = ('SONG MAP', 'CUES', 'PATTERNS', 'REFERENCE', 'TARGET')


def compact_context(text, notes_chars=1500):
    """The context block without its long parts (song map, cues, patterns, references) and with only the chart
    measures around the editor's cursor or selection, for small local models."""
    import re as _re
    m = _re.search(r'measures (\d+)-(\d+) selected', text)
    c = _re.search(r'cursor at measure (\d+)', text)
    if m:
        lo, hi = int(m.group(1)) - 4, int(m.group(2)) + 4
    else:
        n = int(c.group(1)) if c else 1
        lo, hi = n - 8, n + 8
    body, sep, player = text.partition('\n\nPLAYER: ')
    out, skip, in_notes, kept = [], False, False, 0
    for line in body.split('\n'):
        head = line.split(':', 1)[0] if line and not line.startswith(' ') else None
        if line.startswith('NOTES:'):
            in_notes, skip = True, False
            out.append('NOTES (measures %d-%d around the cursor):' % (max(1, lo), hi))
            continue
        if in_notes:
            mm = _re.match(r'm(\d+): ', line)
            if mm and lo <= int(mm.group(1)) <= hi and kept + len(line) <= notes_chars:
                out.append(line)
                kept += len(line) + 1
            continue
        if head is not None:
            skip = head.startswith(_LONG_SECTIONS)
        if not skip:
            out.append(line)
    return '\n'.join(out) + (sep + player if sep else '')


# ---------------------------------------------------------------------------- the player's own words

# whole words only ("hardest", "difficult 16ths", "exactly" are not difficulties)
_DIFF_WORDS = (('beginner', 'Beginner'), ('beg', 'Beginner'), ('bg', 'Beginner'), ('basic', 'Easy'), ('easy', 'Easy'),
               ('light', 'Easy'), ('difficult', 'Medium'), ('diff', 'Medium'), ('medium', 'Medium'), ('standard', 'Medium'),
               ('expert', 'Hard'), ('exper', 'Hard'), ('ex', 'Hard'), ('hard', 'Hard'), ('heavy', 'Hard'),
               ('challenge', 'Challenge'), ('chal', 'Challenge'), ('oni', 'Challenge'))
# a number that is a count or an ordinal, not a level
_NOT_LEVEL = (r'(?!\s*(?:th|st|nd|rd|s\b|%|levels?|lvls?|measures?|bars?|beats?|notes?|arrows?|steps?|holds?|jumps?|'
              r'freezes?|jacks?|times|more|less|lower|higher|up|down|seconds?|secs?)\b)')
_NEG = r"(?:not|no|without|don'?t|do not|never|isn'?t|wasn'?t|stop|less)"
_HOLD = r'(?:holds?|freezes?|hold notes|freeze arrows)'
_SWITCH = r'(?:foot ?switch\w*|switch\w*|crossovers?|cross-?overs?)'
_BLUE = r'(?:blue|8th|eighth|off-?beat)\w*'
_INTENTS = [
    # (adjust key, word, pattern); the first match per key wins and a match right after a negation does not count
    # ("without making it harder"). Only things said about the chart as a whole: "double freeze on Y" is a spot
    # edit, "some holds are too long" is about holds already there.
    ('holds', 'fewer', r"\b(no more|no further|not any more|stop adding|don'?t add( any)?( more)?) %s" % _HOLD),
    ('holds', 'none', r'\bno %s\b' % _HOLD),
    ('holds', 'fewer', r'\b(fewer|less|too many|remove some) %s' % _HOLD),
    ('holds', 'more', r'\b(more|add( some| a few| more)?|needs?( some| a few| more)?|could use( some| a few| more)?|'
                      r'should (be|have)( some| a few| more)?|want( some| a few| more)?|not enough|hardly any) %s\b(?!\s+(are|is|feel|seem|look|were)\b)' % _HOLD),
    ('crossovers', 'avoid', r"\b(no more|stop adding|don'?t add( any)?( more)?|too many|fewer|less|no|without|remove|"
                            r'(lots of|a lot of|so many) [\w ]{0,12}?)\s*%s' % _SWITCH),
    ('crossovers', 'allow', r"\b(add|some|more|with|don'?t fear|allow|want)( blue)? %s" % _SWITCH),
    ('variety', 'less', r'\btoo (vari|varr|random|chaotic|scattered|all over|much variety)|\b(no|needs?|should be|more|some) '
                        r'(recognizable )?patterns?\b|\bless vari|\bmore repetitive\b|\bmore repeating\b'),
    ('variety', 'more', r'\bmore var(i|r)|\bvar(y|i|r)\w* (it |them |things |the \w+ )?up\b|\bboring\b|\brepetitive\b|'
                        r'\bback and forth\b|\bforward and back\b|\bjust stomp|\bstomping\b|\b(no|more|lacks?|needs?) '
                        r'(step )?variance\b|\bstep variance\b|\bsame (arrows?|patterns?|steps?)\b|\b(more|not enough|'
                        r'needs?|lacks?|increase the) variety\b|\bnot varied enough\b'),
    ('steps', 'fewer', r'\b(is|feels|plays|way|much|a lot|bit|far|too much) harder than\b|\b(near(ly)? )?unplayable\b|'
                       r'\btoo (hard|dense|busy|difficult)\b|\btoo many steps\b|\bfewer steps\b|\beasier\b(?! than)'),
    ('steps', 'more', r'\b(is|feels|plays|way|much|a lot|bit|far) easier than\b|\btoo (easy|sparse|light)\b|\bmore steps\b|'
                      r'\bdenser\b|\bharder\b(?! than)'),
    ('blue_notes', 'fewer', r"\b(no more|stop adding|don'?t add( any)?( more)?) %s" % _BLUE),
    ('blue_notes', 'none', r'\bno %s' % _BLUE),
    ('blue_notes', 'fewer', r'\b(fewer|less|too many) %s' % _BLUE),
    ('blue_notes', 'more', r"\b(more|add( some| a few| more)?|could use( some| a few| more)?|want( some| a few| more)?|"
                           r"don'?t fear|not enough) %s" % _BLUE),
    ('jumps', 'fewer', r"\b(no more|stop adding|don'?t add( any)?( more)?) jumps?\b"),
    ('jumps', 'none', r'\bno jumps?\b'),
    ('jumps', 'fewer', r'\b(fewer|less|too many) jumps?\b'),
    ('jumps', 'more', r'\b(more|add( some| a few| more)?|want( some| a few| more)?|not enough) jumps?\b'),
    ('jacks', 'fewer', r"\b(no more|stop adding|don'?t add( any)?( more)?|fewer|less|too many|no) jacks?\b|\btoo much\b[^.!?]{0,30}\bjack"),
    ('jacks', 'more', r'\b(more|add( some| a few| more)?|want( some| a few| more)?) jacks?\b'),
]
_LOCAL_SCOPE = (r'\b(measures? \d+|bars? \d+|m\d+|at the (end|start|beginning|top)|(near|towards?) the (end|start|beginning)|'
                r'(first|last|final|second) (half|\d+ (measures?|bars?))|the (chorus|verse|intro|outro|bridge|drop|break|'
                r'breakdown|ending|hook|solo|stream|pre-?chorus|section)|this (part|measure|section|bar|spot)|that '
                r'(part|measure|section|bar|spot)|(chorus|verse|intro|outro|bridge|drop|breakdown|hook|solo)\b)')
_REGEN = r'\b(re-?generate|generate|redo|remake|start over|from scratch|new chart|make (a|an|the) \w*\s*chart|create|clear)\b'
_LEVEL_VERB = (r'\b(?:up it to|(?:spice|zest|bump|amp|turn) (?:it |this )?up to|make it|change it to|set it to|bump it to|'
               r'amp it to|turn it into|target \w+ to|as an?)\s+(?:an?\s+)?(?:level\s+)?(\d{1,2})\b' + _NOT_LEVEL)
_TOPIC = {'holds': r'\b(holds?|freezes?)\b', 'jumps': r'\bjumps?\b', 'jacks': r'\bjacks?\w*\b',
          'blue_notes': r'\b(blue|8th|eighth|off-?beat)', 'sixteenths': r'\b(16th|sixteenth|yellow)',
          'variety': r'\b(vari\w*|vary|varr\w*|boring|repetitive|random|patterns?|monoton\w*|stomp\w*)\b',
          'crossovers': r'\b(foot ?switch\w*|switch\w*|crossovers?|cross-?overs?)\b',
          'steps': r'\b((more|fewer|less|too many|too few) steps|step rate|dense|density|busy|sparse|unplayable|too (hard|easy)|harder|easier)\b',
          'follow': r'\b(vocal\w*|sing\w*|voice|lyric\w*|words|drums?|kick|snare|percussion|violin|guitar|piano|synth\w*|strings|melody|instrument\w*|riff)\b'}
_FOLLOW_CUE = r'\b(follow|following|on|to|match|matching|pay attention to|track|hit|with)( the)?( \w+)? '
_FOLLOW_WORDS = [('vocals', r'(vocals?|singing|singer\w*|voice|lyrics?|lyrical \w+|words)\b'),
                 ('instruments', r'(violin|guitar|piano|synth\w*|strings?|instruments?|riff|horns?)\b'),
                 ('melody', r'(melody|tune)\b'), ('drums', r'(drums?|kick|snare|percussion|hi-?hats?)\b')]


def _negated(t, start):
    import re as _re
    return bool(_re.search(r'\b%s\b(\s+\w+){0,2}\s*$' % _NEG, t[max(0, start - 30):start]))


def intent(text):
    """What the player's message itself asks for: {'adjust': {key: word}, 'levels': [(difficulty, level)],
    'named': difficulties mentioned, 'meter': a new level for the open chart or None, 'local': True when it
    points at a part of the chart, 'regen': True when it asks for a chart to be made}."""
    import re as _re
    t = ' '.join(str(text or '').lower().split())
    adjust = {}
    for key, word, pat in _INTENTS:
        if key in adjust:
            continue
        for m in _re.finditer(pat, t):
            starts_negative = m.group(0).startswith(('no ', 'not ', "don't", 'dont', 'stop', 'without'))
            if starts_negative or not _negated(t, m.start()):
                adjust[key] = word
                break
    words = '|'.join(w for w, _ in _DIFF_WORDS)
    lookup = dict(_DIFF_WORDS)
    levels, named = [], set()

    def add(d, lv):
        lv = int(lv)
        if 1 <= lv <= 19 and d not in [x for x, _ in levels]:
            levels.append((d, lv))
    for m in _re.finditer(r'\b(%s)\s+from\s+\d{1,2}\s+to\s+(\d{1,2})\b' % words, t):          # "difficult from 9 to 7"
        add(lookup[m.group(1)], m.group(2))
    for m in _re.finditer(r'\b(%s)\b\s*(?:level\s*|lvl\s*|chart\s*|to\s+(?:an?\s+)?)?\(?(\d{1,2})\b\)?%s' % (words, _NOT_LEVEL), t):
        add(lookup[m.group(1)], m.group(2))
    for m in _re.finditer(r'\b(\d{1,2})\s*(%s)\b' % words, t):                               # "2bg", "9 difficult"
        add(lookup[m.group(2)], m.group(1))
    for m in _re.finditer(r'\blevel\s+(\d{1,2})\s+(%s)\b' % words, t):                       # "level 17 challenge"
        add(lookup[m.group(2)], m.group(1))
    for m in _re.finditer(r'\b(%s)\b' % words, t):
        if m.group(1) not in ('hard', 'easy', 'light', 'heavy', 'ex', 'diff', 'standard'):    # also ordinary words
            named.add(lookup[m.group(1)])
    named.update(d for d, _ in levels)
    hits = {name for name, pat in _FOLLOW_WORDS if _re.search(_FOLLOW_CUE + pat, t)}
    if 'vocals' in hits and _re.search(r'\b(and|&|plus)\s+(the\s+)?(violin|guitar|piano|synth\w*|strings?|instruments?)', t):
        hits.add('instruments')
    if hits:
        pitched = hits - {'drums'}
        adjust['follow'] = ('melody' if {'vocals', 'instruments'} <= pitched or 'melody' in pitched
                            else sorted(pitched)[0] if pitched else 'drums')
    regen = bool(_re.search(_REGEN, t))
    meter = None
    m = _re.search(_LEVEL_VERB, t)
    if m is None and regen and not levels:
        m = _re.search(r'\blevel\s+(\d{1,2})\b' + _NOT_LEVEL, t)                               # "generate a new level 5 chart"
    if m and 1 <= int(m.group(1)) <= 19:
        meter = int(m.group(1))
    return {'adjust': adjust, 'levels': levels, 'named': named, 'meter': meter,
            'local': bool(_re.search(_LOCAL_SCOPE, t)), 'regen': regen}


_STYLE_OF = {'holds': ('freezes',), 'jumps': ('jumps',), 'jacks': ('jacks',), 'blue_notes': ('offbeats',),
             'sixteenths': ('sixteenths',), 'steps': ('density',), 'crossovers': ('crossovers',),
             'variety': ('variety', 'motif_repeat', 'repeat'), 'follow': ('layer',)}


def apply_intent(text, actions, open_chart, local=False):
    """Make the actions agree with what the player wrote. With Claude (local=False) only gaps are filled: a level
    the model left out, an adjust word for something the player asked and the model did not touch; the model's
    own values stand. With a small local model (local=True) the player's words decide: the model's extras on
    topics the player did not mention and chart switches nobody asked for are left out, levels are the ones named,
    whole-chart feedback that got no generate becomes one, a new level for the open chart remakes it, and named
    difficulties that got no generate are made. Returns (actions, notes for the log)."""
    import re as _re
    it = intent(text)
    t = ' '.join(str(text or '').lower().split())
    open_diff, open_meter = open_chart
    acts = [dict(a) for a in (actions or []) if isinstance(a, dict)]
    notes = []
    levels = dict(it['levels'])
    # "make it 6" is about the open chart unless the message names another difficulty for it
    meter_open = it['meter'] if not any(d != open_diff for d, _ in it['levels']) else None

    def norm(d):
        try:
            return labchart._norm_diff(d)
        except ValueError:
            return None

    def do_of(a):
        return str(a.get('do', '')).lower()

    # models sometimes send the adjust words as an action of their own: fold them into the generate (or drop them)
    loose = {}
    for a in acts:
        if do_of(a) == 'adjust':
            loose.update({k: v for k, v in a.items() if k != 'do'})
    if loose:
        acts = [a for a in acts if do_of(a) != 'adjust']
    for a in acts:
        if do_of(a) == 'generate':
            adj = a.get('adjust')
            if not isinstance(adj, dict):
                if adj:
                    notes.append('could not read adjust %r' % (adj,))
                adj = {}
            a['adjust'] = dict(loose, **adj) if loose else adj
            if not a['adjust']:
                a.pop('adjust')
    if local:
        kept = []
        for a in acts:
            do = do_of(a)
            if do == 'generate':
                adj = a.get('adjust') or {}
                a['adjust'] = {k: v for k, v in adj.items() if k in _TOPIC and _re.search(_TOPIC[k], t)}
                if not a['adjust']:
                    a.pop('adjust', None)
                if a.pop('style', None):
                    notes.append('left out the model\'s own style numbers')
            if do == 'chart':
                d = norm(a.get('difficulty'))
                if d and d != open_diff and d not in it['named']:
                    notes.append('did not switch to %s (not asked)' % simfile.DIFF_NAMES.get(d, d))
                    continue
                if d in levels:
                    a['meter'] = levels[d]
                elif d == open_diff and meter_open:
                    a['meter'] = meter_open
            if do == 'set_meter' and meter_open:
                a['meter'] = meter_open
            kept.append(a)
        acts = kept

    # levels the player named; a generate without a difficulty works on the chart the actions have switched to
    running = open_diff
    gens = []
    for a in acts:
        do = do_of(a)
        if do == 'chart' and norm(a.get('difficulty')):
            running = norm(a.get('difficulty'))
        if do != 'generate':
            continue
        gens.append(a)
        given = a.get('difficulty')
        d = norm(given) if given else running
        if d is None:
            continue                       # an unknown difficulty: apply_actions says so
        a['difficulty'] = d
        if d == open_diff and meter_open:
            want = meter_open              # "expert 12 is too hard, make it 11": the new level wins
        else:
            want = levels.get(d)
        if want and a.get('meter') != want and (local or not a.get('meter')):
            if a.get('meter'):
                notes.append('%s level %d as you asked (not %s)' % (simfile.DIFF_NAMES.get(d, d), want, a.get('meter')))
            a['meter'] = want
        if a.get('base') and norm(a['base']) == d:
            a.pop('base')
        if it['adjust'] and (d == open_diff or len(gens) == 1):
            adj = dict(a.get('adjust') or {})
            style = dict(a.get('style') or {}) if isinstance(a.get('style'), dict) else {}
            for key, word in it['adjust'].items():
                if local or key not in adj:
                    adj[key] = word
                    for sk in _STYLE_OF.get(key, ()):
                        style.pop(sk, None)
            a['adjust'] = adj
            if style:
                a['style'] = style
            else:
                a.pop('style', None)
    if it['adjust'] and gens:
        notes.append(', '.join('%s %s' % kv for kv in it['adjust'].items()))
    if local:
        whole = it['adjust'] and not it['local']
        touched = {norm(a.get('difficulty') or open_diff) for a in acts if do_of(a) in ('generate', 'fill_from')}
        relevel = meter_open and meter_open != open_meter and not it['local']
        if (whole or relevel) and open_diff not in touched:
            # a new level means new steps, not just a new number on the same chart
            acts = [a for a in acts if do_of(a) not in ('write', 'add', 'remove', 'set_meter')
                    and not (do_of(a) == 'chart' and norm(a.get('difficulty')) == open_diff)]
            act = {'do': 'generate', 'difficulty': open_diff, 'meter': meter_open or open_meter}
            if it['adjust'] and not it['local']:
                act['adjust'] = dict(it['adjust'])
            acts.append(act)
            notes.append('remade the whole chart%s%s' % (' at level %d' % meter_open if relevel else '',
                                                        (': ' + ', '.join('%s %s' % kv for kv in act.get('adjust', {}).items()))
                                                        if act.get('adjust') else ''))
        if it['regen'] and not it['local']:
            for d, lv in it['levels']:
                if d not in touched and not any(norm(a.get('difficulty')) == d for a in acts if do_of(a) == 'generate'):
                    acts.append({'do': 'generate', 'difficulty': d, 'meter': lv})
                    notes.append('generated %s %d as you asked' % (simfile.DIFF_NAMES.get(d, d), lv))
    return acts, notes


def claude_available():
    if os.environ.get('ANTHROPIC_API_KEY') or os.environ.get('ANTHROPIC_AUTH_TOKEN') or os.environ.get('ANTHROPIC_PROFILE'):
        return True
    home = os.path.expanduser('~')
    return any(os.path.isdir(os.path.join(home, p)) for p in ('.config/anthropic', 'AppData/Roaming/anthropic'))


PROVIDERS = ['auto', 'claude-code', 'claude', 'ollama', 'built-in']


def provider_chain(setting):
    """Providers to try in order. Claude Code picked by hand still falls back to Ollama, then the built-in generator,
    when it cannot answer (signed out, no network), saying why, instead of leaving the player with an error."""
    if setting == 'claude-code':
        return ['claude-code', 'ollama', 'built-in']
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
        words = labchart.variety_words(chart.notes, chart.meter)
        if words:
            lines.append('VARIETY (open chart vs official charts at level %d): %s' % (chart.meter, words))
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
    out = ['REFERENCE (charts from the player\'s library that play like level %d, near %.0f BPM: official ones and the '
           'household\'s favourites; style only, do not copy):' % (meter, project.bpm)]
    for e in ex:
        fav = e.get('fav')
        out.append('  "%s" %s, %.0f BPM%s:' % (e['title'], simfile.DIFF_NAMES.get(e['diff'], e['diff']), e['bpm'],
                                              ' (a favourite here: played %d times by %d players)' % tuple(fav) if fav else ''))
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
        if model in ('claude-opus-5-5', 'claude-sonnet-5-5', 'claude-fable-5-2', 'claude-opus-5'):
            # thinking is always on for these; effort sets how long they think (Opus 5.5 defaults to medium,
            # Fable 5.2 starts at high). Server-side fallbacks re-run a declined request on another model.
            effort = 'high' if model == 'claude-fable-5-2' else 'medium'
            resp = client.beta.messages.create(betas=['server-side-fallback-2026-07-01'], fallbacks='default',
                                               output_config={'effort': effort}, **kwargs)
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

    def __init__(self, setting, claude_model, history, context, user_text, claude_code_model='claude-opus-5-5',
                 open_chart=None, intent_text=None):
        self.setting, self.claude_model, self.claude_code_model = setting, claude_model, claude_code_model
        self.history, self.context, self.user_text = history, context, user_text
        self.intent_text = intent_text or user_text       # an automatic follow-up still answers the player's request
        self.open_chart = open_chart or ('Easy', 5)       # (difficulty, level) open in the editor
        self.say, self.actions, self.error = '', [], None
        self.notes = []                                   # what the player's own words changed (shown in the log)
        self.signed_out = False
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
                    # a small local model gets a short prompt and the context without the long parts
                    local = [dict(m) for m in msgs]
                    local[-1]['content'] = compact_context(local[-1]['content'])
                    text, err, model = _ask_ollama(LOCAL_SYSTEM, local)
                    self.label = 'Ollama (%s)' % (model or '?')
                else:
                    self.label = 'built-in generator'
                    self.say, self.actions = builtin_reply(self.intent_text)
                    self.actions, self.notes = apply_intent(self.intent_text, self.actions, self.open_chart, local=True)
                    break
                if err:
                    if err.startswith(claudecode.LOGIN_HELP):
                        self.signed_out = True
                    if last:
                        self.error = err
                    else:
                        skipped.append(err)
                    continue
                self.say, self.actions = parse_reply(text)
                if not self.say and not self.actions:
                    self.error = 'The model reply could not be read.'
                else:
                    self.actions, self.notes = apply_intent(self.intent_text, self.actions, self.open_chart,
                                                            local=provider == 'ollama')
                break
            if skipped and not self.error:
                self.say = '(%s)\n%s' % (' '.join(skipped), self.say)
        except Exception as e:           # never let the chat take the game down
            self.error = 'Chat failed: %s' % e
        self.done = True


def builtin_reply(text):
    """No AI available: whole-chart requests go to the built-in generator (apply_intent reads the player's words for
    the level and the changes); anything pointing at a part of the chart is left to the mouse, never answered by
    remaking the whole chart."""
    it = intent(text)
    t = str(text or '').lower()
    if it['local']:
        return ('No AI model is available right now, and the built-in generator only makes whole charts: change '
                'those measures with the mouse, or sign in to Claude Code / start Ollama for spot changes.'), []
    if it['levels']:
        return ('No AI model is available, so I used the built-in generator.'), \
            [{'do': 'generate', 'difficulty': d, 'meter': lv} for d, lv in it['levels']]
    if it['regen'] or it['adjust'] or it['meter'] or re.search(r'\b(again|easier|harder|start|make a chart)\b', t):
        return ('No AI model is available, so I used the built-in generator. Install and sign in to Claude Code '
                '(uses your Claude plan) or start Ollama to chat about changes.'), [{'do': 'generate'}]
    return ('No AI model is available right now (sign in to Claude Code, or start Ollama). '
            'Try "generate easy level 4", "easier", "more freezes" or edit with the mouse.'), []
