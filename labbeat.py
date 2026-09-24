"""Beat phase and downbeat for Lab mode, checked against official DDR charts.

labaudio.detect_tempo() finds the tempo and a beat phase from the onset envelope, then settles beat vs off-beat
with snare/hi-hat band flux; labaudio.analyse() then picks which beat of four is the downbeat from where the
music gets suddenly louder. This module improves both choices with DDC's step placement scores (ddcplace.py)
and the song's harmony, and holds the benchmark that measured them (`python labtrain.py grid`).

Measured on 233 steady-tempo official DDR A20 / World / Classics songs (every 4th song of the library, truth =
the simfile's own OFFSET and BPM; `python labtrain.py grid` prints the tables, 2026-09-23):

  tempo   detect_tempo within 0.1 BPM on 94.8% (221/233); the rest are octave / x1.5 misses (4 of them are
          songs outside its 70-220 BPM range) and 2 near misses (180 -> 182.2, 190 -> 190.9)
  phase   (221 songs with the tempo right, error at mid-song vs the official beats)
          band flux (before):     half-beat flips 8.6%,  within 1/8 beat 88.7%, within 20 ms 76.0%
          DDC choice + fine (now): half-beat flips 2.7%,  within 1/8 beat 95.0%, within 20 ms 88.2%
  downbeat (songs whose phase is right; 0 = the official measure line)
          loudness rise (before): right 69.4%   half a measure off 12.8%   one beat off 17.8%   (196 songs)
          combined vote (now):    right 81.0%   half a measure off  5.2%   one beat off 13.9%   (210 songs)
  whole grid (phase within 1/8 beat and the downbeat right): 61.5% -> 76.9% of the 221

Time conventions: `phase` is the time of a beat in seconds as detect_tempo() returns it (before the
DETECTOR_BIAS_MS shift that analyse() adds); `sal` is ddcplace.salience() for all five difficulties,
[5, frames at 100 Hz]; `loud` is wavestrip's loudness at 10 ms; `pitch_class`/`pitch_strength` are wavestrip's
chroma at 20 ms.
"""
import numpy as np

import chartsync

BIAS = chartsync.DETECTOR_BIAS_MS / 1000.0       # the onset detector reads this much early
DDC_BIAS = 0.004                                 # DDC's peaks sit this much after the official step (median)
NOVELTY_BEATS = 8


def beats_from(beat_time, spb, length):
    """Every beat from beat_time to the end of the song."""
    return beat_time + np.arange(max(0, int((length - beat_time) / spb))) * spb


def ddc_at(sal, times, channels=(0, 1)):
    """Mean DDC score of `channels` at each time: the highest from 10 ms before to 20 ms after, the same
    window labaudio.ddc_slots uses (the model's peaks sit on the step or just after)."""
    f = np.round(np.asarray(times) * 100).astype(int)
    s = sal[list(channels)].mean(axis=0)
    out = np.zeros(len(f), np.float32)
    for sh in (-1, 0, 1, 2):
        ff = f + sh
        ok = (ff >= 0) & (ff < len(s))
        out[ok] = np.maximum(out[ok], s[ff[ok]])
    return out


def ddc_interp(sal, times, channels=(0, 1)):
    """DDC score at any time, interpolated between its 10 ms frames."""
    s = sal[list(channels)].mean(axis=0)
    x = np.asarray(times) * 100.0
    i = np.floor(x).astype(int)
    fr = x - i
    ok = (i >= 0) & (i + 1 < len(s))
    out = np.zeros(len(x), np.float32)
    out[ok] = s[i[ok]] * (1 - fr[ok]) + s[i[ok] + 1] * fr[ok]
    return out


def phase_scores(sal, bpm, phase, length):
    """(on, off): mean Beginner+Easy DDC score on the beats at `phase` and on the half-beat-shifted grid."""
    spb = 60.0 / bpm
    on = ddc_at(sal, beats_from(phase + BIAS, spb, length)).mean()
    off = ddc_at(sal, beats_from((phase + spb / 2) % spb + BIAS, spb, length)).mean()
    return float(on), float(off)


def choose_phase(bpm, phase, length, sal=None, flux_phase=None):
    """Beat or off-beat: the phase (as detect_tempo returns it) whose beats a charter would step on.

    `phase` is either candidate (the comb's or the band-flux one); `sal` is the DDC salience. Where a charter
    would put Beginner/Easy steps is the beat: on 221 official songs (tempo right) the DDC choice was right
    96.4% of the time and the band-flux choice 89.6% (the two disagreed on 23 songs; DDC was right on 19,
    flux on 4). With a margin >= 0.3 (181 of the 221) DDC was right 98.3%; below 0.1 (9 songs) only 66.7%,
    so a small margin means "cannot tell" (ASGORE in the Lab is a tie: 0.073 vs 0.073).
    Without `sal` the band-flux phase (or `phase`) is kept.
    Returns (phase, {'on', 'off', 'source'})."""
    spb = 60.0 / bpm
    if sal is None or not len(sal) or length <= 0:
        p = flux_phase if flux_phase is not None else phase
        return float(p), {'source': 'flux'}
    on, off = phase_scores(sal, bpm, phase, length)
    if off > on:
        phase = (phase + spb / 2) % spb
        on, off = off, on
    return float(phase), {'on': on, 'off': off, 'source': 'ddc', 'margin': (on - off) / max(on, off, 1e-6)}


def fine_phase(sal, bpm, phase, length, reach=0.15, step=0.002):
    """Move `phase` to where the DDC Beginner+Easy scores line up best within `reach` beats of it (2 ms steps,
    interpolated), less DDC_BIAS. Sharper than the onset-envelope comb: against official charts the error was
    within 20 ms on 88.2% of songs (5th/50th/95th percentile -8/-1/+21 ms) vs 76.0% (-3/+6/+31 ms) for the
    envelope phase, with the same half-beat flip rate (2.7%). Returns the phase in detect_tempo's convention
    (before BIAS); without `sal` it returns `phase` unchanged."""
    if sal is None or not len(sal) or length <= 0:
        return float(phase)
    spb = 60.0 / bpm
    k = np.arange(max(1, int(length / spb)))
    offs = np.arange(-reach * spb, reach * spb + 1e-9, step)
    scores = np.array([ddc_interp(sal, phase + BIAS + o + k * spb).mean() for o in offs])
    return float(phase + offs[int(np.argmax(scores))] - DDC_BIAS)


def per_beat_loudness(loud, beats, spb):
    return np.array([loud[int(t / 0.01):int((t + spb) / 0.01)].mean() if int(t / 0.01) < len(loud) else 0.0
                     for t in beats]) if loud is not None and len(loud) else np.zeros(len(beats))


def chroma_per_beat(pitch_class, pitch_strength, beats, spb, step=0.02):
    out = np.zeros((len(beats), 12), np.float32)
    if pitch_class is None or not len(pitch_class):
        return out
    for i, t in enumerate(beats):
        a, b = max(0, int(t / step)), max(0, min(len(pitch_class), int((t + spb) / step)))
        if b > a:
            out[i] = np.bincount(pitch_class[a:b], weights=pitch_strength[a:b], minlength=12)[:12]
            out[i] /= out[i].sum() or 1.0
    return out


def loudness_rise_votes(per_beat):
    """labaudio.analyse()'s vote: the beat after each of the 8 biggest beat-to-beat loudness rises."""
    votes = np.zeros(4)
    if len(per_beat) < 9:
        return votes
    rise = np.diff(per_beat)
    for i in np.argsort(rise)[::-1][:8]:
        votes[(i + 1) % 4] += rise[i]
    return votes


def chroma_change_votes(chroma):
    """Chords change on downbeats: mean harmonic change landing on each beat of four."""
    votes = np.zeros(4)
    if len(chroma) < 5:
        return votes
    n = np.linalg.norm(chroma, axis=1) + 1e-6
    change = 1 - (chroma[1:] * chroma[:-1]).sum(axis=1) / (n[1:] * n[:-1])
    for i, c in enumerate(change):
        votes[(i + 1) % 4] += c
    cnt = np.array([len(range(k, len(chroma), 4)) for k in range(4)], float)
    return votes / np.maximum(cnt, 1)


def novelty_votes(feat, K=NOVELTY_BEATS, top=8):
    """Sections start on downbeats: Foote-style novelty on per-beat features (how different the K beats after a
    beat are from the K beats before it), the 8 strongest peaks voting for their beat of four."""
    n = len(feat)
    votes = np.zeros(4)
    if n < 2 * K + 3:
        return votes
    c = np.cumsum(np.vstack([np.zeros((1, feat.shape[1])), feat]), axis=0)
    before = (c[K:n - K + 1] - c[0:n - 2 * K + 1]) / K            # rows K..n-K: mean of feat[i-K:i]
    after = (c[2 * K:n + 1] - c[K:n - K + 1]) / K                  # mean of feat[i:i+K]
    nov = np.zeros(n)
    nov[K:n - K + 1] = np.linalg.norm(after - before, axis=1)
    peaks = [i for i in range(1, n - 1) if nov[i] > 0 and nov[i] >= nov[i - 1] and nov[i] >= nov[i + 1]]
    peaks.sort(key=lambda i: -nov[i])
    for i in peaks[:top]:
        votes[i % 4] += nov[i]
    return votes


def _norm(v):
    v = np.asarray(v, float) - min(np.min(v), 0.0)
    v = v - v.min()
    return v / (v.sum() or 1.0)


def downbeat_votes(beats, spb, loud=None, sal=None, pitch_class=None, pitch_strength=None):
    """All three votes for which of beats[0..3] is a downbeat, each normalised to sum to 1."""
    per_beat = per_beat_loudness(loud, beats, spb)
    chroma = chroma_per_beat(pitch_class, pitch_strength, beats, spb)
    cols = [per_beat / (per_beat.max() or 1.0), chroma]
    if sal is not None and len(sal):
        cols += [ddc_at(sal, beats, (0,)), ddc_at(sal, beats, (4,))]
    feat = np.column_stack([c if c.ndim == 2 else c[:, None] for c in cols])
    return {'loudness': _norm(loudness_rise_votes(per_beat)),
            'novelty': _norm(novelty_votes(feat)),
            'chroma': _norm(chroma_change_votes(chroma))}


def choose_downbeat(beats, spb, loud=None, sal=None, pitch_class=None, pitch_strength=None):
    """Which of beats[0..3] is a downbeat (0..3), plus the votes.
    The loudness-rise vote alone (the old method) was right on 69.4% of 196 official songs whose phase it had
    right; adding the novelty and chroma-change votes made it 81.0% of 210 (half a measure off: 12.8% -> 5.2%,
    one beat off 17.8% -> 13.9%)."""
    v = downbeat_votes(beats, spb, loud, sal, pitch_class, pitch_strength)
    total = v['loudness'] + v['novelty'] + v['chroma']
    return int(np.argmax(total)), v


def phase_by_window(sal, bpm, phase, length, window=20.0, step=0.005):
    """Does the beat grid hold through the whole song?  For each `window` seconds: how far (s) the DDC scores
    say the beats really are from `phase + BIAS` + n*spb, searched over a whole beat, plus a confidence
    (peak over median score; below 1.5 the window has too few steps to say).  Returns [(start, shift, conf)].
    A song edited from two pieces shows a jump: ASGORE (Lab) reads 0 ms until 58 s and -255 ms (half a beat at
    115.27 BPM) from 66 s on, which is why one offset could never fit both halves.  On 221 official songs
    (one grid throughout) 88.7% of the 1243 confident windows agree with the whole-song phase within 15 ms and
    8.4% sit near the half-beat (mostly intros and breakdowns where DDC prefers the off-beat); 68% of songs
    have every window within 25 ms."""
    out = []
    if sal is None or not len(sal) or length <= 0:
        return out
    spb = 60.0 / bpm
    k = np.arange(max(1, int(length / spb)))
    offs = np.arange(-0.5 * spb, 0.5 * spb, step)
    for a in np.arange(0.0, length - window / 2, window):
        kk = k[(k * spb + phase >= a) & (k * spb + phase < a + window)]
        if len(kk) < 8:
            continue
        sc = np.array([ddc_interp(sal, phase + BIAS + o + kk * spb).mean() for o in offs])
        j = int(np.argmax(sc))
        out.append((float(a), float(offs[j]), float(sc[j] / (np.median(sc) or 1e-6))))
    return out


def grid_breaks(windows, spb, min_shift=0.06, before=2, after=3):
    """Hints that the beat grid moves part-way through the song: places in phase_by_window()'s output where the
    shift changes by at least `min_shift` s (or 1/8 beat if that is more) and the new shift then holds for
    `after` windows, having held for `before` windows until then. A single window on the off-beat is normal
    (a breakdown where DDC prefers the off-beat) and is not reported. Returns [(time, shift_s, shift_beats)].
    Only a hint for the editor: on 221 official songs (one grid throughout) it fires on 4 (1.8%: IMPLANTATION,
    Hideaway, Kilonova, Lucy), each a 40-60 s intro that DDC reads on the off-beat followed by the rest of the
    song on the beat; stricter rules (shift within 30 ms of half a beat, sustained to the end of the song, every
    window confident) fire on exactly the same 4, and the same rules find the ASGORE break at 60 s
    (-252 ms = -0.48 beat).  Nothing in the DDC scores separates those intros from a real edit, so a break must
    be shown, not applied."""
    w = [(a, s) for a, s, conf in windows if conf >= 1.5]
    lim = max(min_shift, spb / 8)
    out = []
    for i in range(before, len(w) - after + 1):
        pre, post = [s for _, s in w[i - before:i]], [s for _, s in w[i:i + after]]
        if (abs(np.mean(post) - np.mean(pre)) >= lim and max(pre) - min(pre) < lim / 2
                and max(post) - min(post) < lim / 2):
            d = float(np.mean(post) - np.mean(pre))
            if not out or w[i][0] - out[-1][0] > after * (w[1][0] - w[0][0] if len(w) > 1 else 20.0):
                out.append((float(w[i][0]), d, d / spb))
    return out


def grid_start(bpm, phase, length, sal=None, loud=None, pitch_class=None, pitch_strength=None, flux_phase=None):
    """The whole choice: (t0, info) where t0 is the time of beat 0 (so offset = -t0), at or just before the
    music starts, given detect_tempo's bpm and phase."""
    spb = 60.0 / bpm
    phase, info = choose_phase(bpm, phase, length, sal, flux_phase)
    phase = fine_phase(sal, bpm, phase, length)
    beat_time = phase + BIAS
    beats = beats_from(beat_time, spb, length)
    down, votes = choose_downbeat(beats, spb, loud, sal, pitch_class, pitch_strength)
    t_down = beat_time + down * spb
    t0 = t_down - np.ceil(t_down / (4 * spb)) * 4 * spb
    info.update({'phase': phase, 'down': down, 'votes': {k: v.round(3).tolist() for k, v in votes.items()}})
    return float(t0), info
