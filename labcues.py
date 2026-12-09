"""Musical cues for Lab mode: where sung syllables and melody notes start, which notes are held, and what each
measure sounds like, so the generator, the editor and the assistant can follow the music rather than loudness alone.

The spectrogram is split into its harmonic part (sustained pitches: voice, synths, guitar) and its percussive part
(drum hits) with median filters (Fitzgerald 2010, "Harmonic/percussive separation using median filtering"). Onsets
in the harmonic part between 150 Hz and 4 kHz are the notes and syllables; a harmonic main pitch that stays put
for a beat or more is a held note, which is where official charts like to put freeze arrows.

cues(samples)  -> {'env': note-onset strength at 100 Hz, 'held': [(start s, end s, midi note)]}
"""
import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

RATE = 44100
HOP = 441                       # 10 ms, the same frames as the DDC scores
N_FFT = 2048
FPS = RATE / HOP
CENTER = N_FFT / 2.0 / RATE     # frame i is centred on i * 10 ms + 23 ms
LO_HZ, HI_HZ = 150.0, 4000.0
MELODY_HZ = (120.0, 1000.0)


def _median(x, width, axis, chunk=1500):
    """Running median along one axis (edges padded), in chunks so memory stays small."""
    half = width // 2
    pad = [(0, 0), (0, 0)]
    pad[axis] = (half, half)
    xp = np.pad(x, pad, mode='edge')
    out = np.empty_like(x)
    for a in range(0, x.shape[0], chunk):
        b = min(x.shape[0], a + chunk)
        if axis == 0:
            win = sliding_window_view(xp[a:b + 2 * half], width, axis=0)
        else:
            win = sliding_window_view(xp[a:b], width, axis=1)
        out[a:b] = np.median(win, axis=-1)
    return out


def cues(a, rate=RATE):
    a = np.asarray(a, np.float32)
    if rate != RATE or len(a) < N_FFT * 4:
        return None
    k0, k1 = int(LO_HZ * N_FFT / RATE), int(HI_HZ * N_FFT / RATE) + 1
    frames = (len(a) - N_FFT) // HOP + 1
    window = np.hanning(N_FFT).astype(np.float32)
    view = sliding_window_view(a, N_FFT)[::HOP][:frames]
    mag = np.empty((frames, k1), np.float32)
    for s in range(0, frames, 2000):
        mag[s:s + 2000] = np.abs(np.fft.rfft(view[s:s + 2000] * window, axis=1))[:, :k1]
    harm = _median(mag, 17, axis=0)                        # steady over ~170 ms: pitched
    perc = _median(mag, 17, axis=1)                        # wide in frequency: hits
    h = mag * (harm ** 2 / (harm ** 2 + perc ** 2 + 1e-12))
    ref = float(np.percentile(h[:, k0:], 99)) or 1.0
    log = np.log1p(h[:, k0:] * (100.0 / ref))
    flux = np.zeros(frames, np.float32)
    flux[2:] = np.maximum(0.0, log[2:] - log[:-2]).sum(axis=1)
    flux = np.convolve(flux, np.array([0.25, 0.5, 0.25], np.float32), mode='same')
    flux /= float(np.percentile(flux, 95)) or 1.0
    # held notes: the loudest harmonic bin in the melody range staying within a semitone, still sounding
    m0, m1 = int(MELODY_HZ[0] * N_FFT / RATE), int(MELODY_HZ[1] * N_FFT / RATE) + 1
    band = h[:, m0:m1]
    peak = band.argmax(axis=1) + m0
    level = band.max(axis=1)
    loud = level > np.percentile(level, 60)
    midi = np.round(69 + 12 * np.log2(np.maximum(peak, 1) * RATE / N_FFT / 440.0)).astype(int)
    held = []
    i = 0
    while i < frames:
        if not loud[i]:
            i += 1
            continue
        j = i + 1
        while j < frames and loud[j] and abs(midi[j] - midi[i]) <= 1 and level[j] > level[i] * 0.35:
            j += 1
        if (j - i) / FPS >= 0.35:
            held.append((round(i / FPS + CENTER, 3), round(j / FPS + CENTER, 3), int(np.median(midi[i:j]))))
        i = j
    return {'env': flux, 'held': held}


def slots(env, t0, spb, measures, win=0.02):
    """Note-onset strength on a plain 16th-note grid [measures, 16] (labtrain.py)."""
    return slots_at(env, t0 + np.arange(measures * 16) / 4.0 * spb, win)


def slots_at(env, times, win=0.02):
    """Note-onset strength at 16th-note slot times [measures, 16] (the highest within 20 ms of each slot), scaled
    against the song's busy parts nearby like the Lab's onset grid."""
    t = np.asarray(times, np.float64)
    measures = len(t) // 16
    out = np.zeros(len(t), np.float32)
    w = int(round(win * FPS))
    for sh in range(-w, w + 1):
        f = np.round((t - CENTER) * FPS).astype(int) + sh
        ok = (f >= 0) & (f < len(env))
        out[ok] = np.maximum(out[ok], env[f[ok]])
    grid = out.reshape(measures, 16)
    if measures:
        local = np.array([np.percentile(grid[max(0, m - 4):m + 5], 95) for m in range(measures)])
        overall = float(np.percentile(grid, 95)) or 1.0
        grid = np.minimum(grid / np.maximum(local, overall * 0.3)[:, None], 1.5)
    return grid


def chroma_per_measure(pitch_class, strength, step, t0, spb, measures):
    """What notes each measure uses on a plain grid (labtrain.py)."""
    starts = t0 + np.arange(measures) * 4 * spb
    return chroma_between(pitch_class, strength, step, starts, starts + 4 * spb)


def chroma_between(pitch_class, strength, step, starts, ends):
    """What notes each measure uses (12 pitch classes, summing to 1), from the waveform strip's chroma, for
    measures running from starts[m] to ends[m] seconds."""
    measures = len(starts)
    out = np.zeros((measures, 12), np.float32)
    if pitch_class is None or not len(pitch_class):
        return out
    for m in range(measures):
        a, b = int(starts[m] / step), int(ends[m] / step)
        a, b = max(0, a), max(0, min(len(pitch_class), b))
        if b > a:
            out[m] = np.bincount(pitch_class[a:b], weights=strength[a:b], minlength=12)[:12]
            out[m] /= out[m].sum() or 1.0
    return out


# ---------------------------------------------------------------------------- layers of the music

LAYERS = ('perc', 'kick', 'snare', 'hat', 'harm', 'vocal')
_LAYER_BANDS = {'perc': (30, 11000, 'p'), 'kick': (30, 150, 'p'), 'snare': (150, 1000, 'p'), 'hat': (5000, 11000, 'p'),
                'harm': (150, 4000, 'h'), 'vocal': (300, 3400, 'h')}


def layers(a, rate=RATE):
    """Onset envelopes at 100 Hz for each layer of the music, by the same harmonic/percussive split as cues():
    perc (every hit), kick (30-150 Hz hits), snare (150-1000 Hz hits), hat (5-11 kHz hits), harm (pitched note
    starts, 150-4000 Hz: voice, lead, chords) and vocal (pitched note starts in the voice's band, 300-3400 Hz).
    Each is scaled so 1 is a strong onset for that layer in that song. On official DDR charts the 8th-note
    off-beats follow the pitched layer (vocals and melody) and the 16ths follow the snare, so the placement
    model reads these (labchart.slot_features)."""
    a = np.asarray(a, np.float32)
    if rate != RATE or len(a) < N_FFT * 4:
        return None
    k1 = int(11000 * N_FFT / RATE) + 1
    frames = (len(a) - N_FFT) // HOP + 1
    window = np.hanning(N_FFT).astype(np.float32)
    view = sliding_window_view(a, N_FFT)[::HOP][:frames]
    mag = np.empty((frames, k1), np.float32)
    for s in range(0, frames, 2000):
        mag[s:s + 2000] = np.abs(np.fft.rfft(view[s:s + 2000] * window, axis=1))[:, :k1]
    harm = _median(mag, 17, axis=0)
    perc = _median(mag, 17, axis=1)
    hm = harm ** 2 / (harm ** 2 + perc ** 2 + 1e-12)
    del harm, perc
    out = {}
    for name in LAYERS:
        lo, hi, part = _LAYER_BANDS[name]
        k0, kk = int(lo * N_FFT / RATE), int(hi * N_FFT / RATE) + 1
        x = mag[:, k0:kk] * (hm[:, k0:kk] if part == 'h' else 1.0 - hm[:, k0:kk])
        ref = float(np.percentile(x, 99)) or 1.0
        lg = np.log1p(x * (100.0 / ref))
        flux = np.zeros(frames, np.float32)
        flux[2:] = np.maximum(0.0, lg[2:] - lg[:-2]).sum(axis=1)
        flux = np.convolve(flux, np.array([0.25, 0.5, 0.25], np.float32), mode='same')
        flux /= float(np.percentile(flux, 95)) or 1.0
        out[name] = flux.astype(np.float32)
    return out


def layer_at(env, times, win=0.02):
    """The highest value of a layer envelope from win before to win after each time."""
    t = np.asarray(times, np.float64)
    out = np.zeros(len(t), np.float32)
    w = int(round(win * FPS))
    base = np.round((t - CENTER) * FPS).astype(int)
    for sh in range(-w, w + 1):
        f = base + sh
        ok = (f >= 0) & (f < len(env))
        out[ok] = np.maximum(out[ok], env[f[ok]])
    return out
