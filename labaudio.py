"""Lab mode audio: bring a song or music video into Songs/Rave Lab/, then find its tempo and beat grid.

import_media()  copies/converts the file (videos: audio pulled out to .ogg, video kept for the background)
frames()        everything about the audio that does not depend on the beat grid (onset envelope, DDC step
                placement scores, note onsets, held notes, loudness, chroma), computed once per song file and
                cached in data/lab-cache
regrid()        the 16th-note grid for one timing (BPM, offset, grid breaks): onset strength, loudness per
                measure, repeated measures, DDC scores, note onsets, held notes, chroma. Fast (tens of ms), so
                the grid is re-read every time the timing changes and can never be stale.
analyse()       first look at a song: tempo (detect_tempo), beat and downbeat (labbeat.py, checked against
                official charts), then regrid()
grid_check()    the chart's beats against the audio's onsets (like chartsync), plus where the beat grid seems
                to move part-way through the song (mashups, edits)

Everything goes through a separate ffmpeg process, like chartsync and wavestrip, so the game's audio never stutters.
"""
import hashlib
import os
import re
import shutil
import subprocess

import numpy as np

import bgvideo
import chartstats
import chartsync
import ddcplace
import labbeat
import labcues
import labstems
import simfile
import wavestrip

import paths

LAB_GROUP = paths.LAB_GROUP
LAB_DIR = paths.LAB_DIR
AUDIO_EXTS = ('.ogg', '.mp3', '.wav', '.flac', '.m4a', '.aac', '.opus', '.wma', '.oga')
KEEP_AUDIO = ('.ogg', '.mp3', '.wav')        # pygame and OutFox both play these as they are
VIDEO_EXTS = bgvideo.VIDEO_EXTS
_FLAGS = (subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS) if os.name == 'nt' else 0
# Audio pulled out of a video keeps the container's start time (an mp4's edit list: 39 ms on one import here), and
# pygame's music.play(start=t) then seeks that much early on every play from the middle of the song, while a play
# from the start is exact. Restamping the audio to start at 0 makes seeks land where the chart expects them.
AUDIO_FILTER = 'aresample=async=1:first_pts=0'


def _ff(args):
    exe = bgvideo.ffmpeg_path()
    if not exe:
        raise RuntimeError('ffmpeg is needed for Lab mode imports')
    r = subprocess.run([exe, '-hide_banner', '-loglevel', 'error', '-nostdin', '-y'] + args,
                       capture_output=True, creationflags=_FLAGS)
    return r.returncode == 0


def safe_name(s):
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', '', s).strip(' .')
    return s[:80] or 'Untitled'


def guess_tags(path):
    """(title, artist) from the file's tags, else from an 'Artist - Title' file name."""
    title = artist = ''
    try:
        import mutagen
        f = mutagen.File(path, easy=True)
        if f is not None and f.tags:
            title = (f.tags.get('title') or [''])[0]
            artist = (f.tags.get('artist') or [''])[0]
    except Exception:
        pass
    stem = os.path.splitext(os.path.basename(path))[0]
    stem = re.sub(r'\s*[\(\[](official|music|lyric|audio|video|hd|4k|mv)[^\)\]]*[\)\]]', '', stem, flags=re.I).strip()
    if not title:
        if ' - ' in stem:
            artist, title = [x.strip() for x in stem.split(' - ', 1)]
        else:
            title = stem
    return title.strip() or 'Untitled', artist.strip()


def kind_of(path):
    ext = os.path.splitext(path)[1].lower()
    return 'video' if ext in VIDEO_EXTS else 'audio' if ext in AUDIO_EXTS else None


def import_media(path, status=lambda s: None):
    """Make Songs/Rave Lab/<title>/ from an audio or video file. Returns the project info dict."""
    kind = kind_of(path)
    if not kind:
        raise ValueError('Not a song or video file: %s' % os.path.basename(path))
    title, artist = guess_tags(path)
    name = safe_name(title if not artist else '%s - %s' % (artist, title))
    folder = os.path.join(LAB_DIR, name)
    n = 2
    while os.path.exists(folder):
        folder = os.path.join(LAB_DIR, '%s (%d)' % (name, n))
        n += 1
    os.makedirs(folder)
    ext = os.path.splitext(path)[1].lower()
    info = {'title': title, 'artist': artist, 'music': '', 'video': '', 'background': '', 'source': os.path.basename(path)}
    if kind == 'audio' and ext in KEEP_AUDIO:
        status('Copying the song')
        info['music'] = 'song' + ext
        shutil.copy2(path, os.path.join(folder, info['music']))
        fix_audio_start(os.path.join(folder, info['music']))     # an .ogg made from a video elsewhere seeks early
    else:
        status('Pulling the audio out of the video' if kind == 'video' else 'Converting the song to .ogg')
        info['music'] = 'song.ogg'
        if not _ff(['-i', path, '-vn', '-sn', '-af', AUDIO_FILTER, '-c:a', 'libvorbis', '-q:a', '6', os.path.join(folder, 'song.ogg')]):
            shutil.rmtree(folder, ignore_errors=True)
            if kind == 'video':
                raise RuntimeError('that video has no sound track. Import the song first, then use Add video in the editor')
            raise RuntimeError('ffmpeg could not read the audio in that file')
    if kind == 'video':
        info['video'] = add_video(folder, path, status)
        if os.path.isfile(os.path.join(folder, 'bg.jpg')):
            info['background'] = 'bg.jpg'
    else:
        status('Looking for cover art')
        if _ff(['-i', path, '-an', '-frames:v', '1', os.path.join(folder, 'bg.jpg')]) and os.path.isfile(os.path.join(folder, 'bg.jpg')):
            info['background'] = 'bg.jpg'
    return folder, info


def add_video(folder, path, status=lambda s: None):
    """Copy a video into the project and grab a still from it for the background image."""
    status('Copying the video')
    name = 'video' + os.path.splitext(path)[1].lower()
    dst = os.path.join(folder, name)
    if os.path.abspath(path) != os.path.abspath(dst):
        shutil.copy2(path, dst)
    length = chartstats.music_length(dst) or 60.0
    _ff(['-ss', '%.2f' % (length * 0.3), '-i', dst, '-frames:v', '1', '-vf', 'scale=1280:-2', os.path.join(folder, 'bg.jpg')])
    return name


# ---------------------------------------------------------------------------- tempo

def _comb_scores(env, dt, bpms, bins=96):
    """For each BPM: how sharply the onset envelope piles up at one phase of the beat."""
    t = np.arange(len(env)) * dt
    out = []
    for bpm in bpms:
        p = 60.0 / bpm
        idx = ((t % p) / p * bins).astype(int) % bins
        hist = np.bincount(idx, weights=env, minlength=bins) / np.maximum(1, np.bincount(idx, minlength=bins))
        # a little smoothing so the peak isn't one noisy bin
        sm = (hist + np.roll(hist, 1) + np.roll(hist, -1)) / 3.0
        k = int(np.argmax(sm))
        out.append((float(sm[k] - np.median(sm)), (k + 0.5) / bins * p))
    return out


def _band_flux(spec, freqs, n, lo, hi, hop):
    f = np.where((freqs >= lo) & (freqs <= hi), spec, 0)
    b = np.fft.irfft(f, n=n).astype(np.float32)
    k = len(b) // hop
    e = np.log1p(np.sqrt((b[:k * hop].reshape(k, hop) ** 2).mean(axis=1)) * 50)
    d = np.maximum(0, np.diff(e, prepend=e[:1]))
    return d / (d.std() or 1.0)


def _envelopes_from(a, rate):
    hop = chartsync.HOP
    env, dt = chartsync._onset_envelope_from(a, rate)
    spec = np.fft.rfft(a)
    freqs = np.fft.rfftfreq(len(a), 1.0 / rate)
    beat = _band_flux(spec, freqs, len(a), 150, 500, hop) + _band_flux(spec, freqs, len(a), 2000, 8000, hop)
    del spec
    n = min(len(env), len(beat))
    return env[:n], beat[:n], dt


def envelopes(path):
    """Onset strength (all bands) plus snare/hi-hat band onsets, 5 ms apart.
    The second one tells the beat from the off-beat: on 10 official DDR songs the 150-500 Hz and
    2-8 kHz bands hit harder on the beat every time, while kick-drum bands did not."""
    a, rate = chartsync._decode(path)
    return _envelopes_from(a, rate)


def _detect(env, dt, bass=None):
    """(bpm, comb phase, phase) in seconds: the comb's strongest beat phase, and the same phase flipped to the
    other half-beat when the snare/hi-hat bands say the comb picked the off-beat. Songs are assumed to keep one
    tempo; the editor can change it."""
    x = env - env.mean()
    lo_lag, hi_lag = int(60.0 / 220 / dt), int(60.0 / 60 / dt)
    f = np.fft.rfft(x, n=1 << int(np.ceil(np.log2(len(x) * 2))))
    ac = np.fft.irfft(np.abs(f) ** 2)[:hi_lag + 1]
    lags = np.arange(lo_lag, hi_lag + 1)
    bpm_at = 60.0 / (lags * dt)
    prior = np.exp(-0.5 * (np.log2(bpm_at / 125.0) / 0.9) ** 2)          # most dance songs sit near 125
    rough = float(bpm_at[int(np.argmax(ac[lo_lag:hi_lag + 1] * prior))])
    while rough < 85:
        rough *= 2
    while rough > 190:
        rough /= 2
    cands = set()
    for base in (rough, rough * 2, rough / 2, rough * 1.5, rough / 1.5):
        if 70 <= base <= 220:
            cands.update(np.round(np.arange(base - 2.0, base + 2.0, 0.02), 2))
    cands = sorted(cands)
    scores = _comb_scores(env, dt, cands)
    best = {}
    for bpm, (s, ph) in zip(cands, scores):
        w = s * np.exp(-0.5 * (np.log2(bpm / 125.0) / 1.0) ** 2)
        if w > best.get('w', -1):
            best = {'w': w, 'bpm': bpm, 'phase': ph, 's': s}
    bpm = best['bpm']
    # snap to a whole or half BPM when that fits about as well (almost every produced song uses one)
    for snap in (round(bpm), round(bpm * 2) / 2.0):
        if abs(snap - bpm) <= 0.15:
            s, ph = _comb_scores(env, dt, [snap])[0]
            if s >= best['s'] * 0.97:
                bpm, best['phase'] = snap, ph
                break
    comb = phase = best['phase']
    if bass is not None:
        # the strongest pulse overall is sometimes the off-beat; snares and hi-hats settle it
        p = 60.0 / bpm
        t = np.arange(len(bass)) * dt
        on = bass[np.abs(((t - phase + p / 2) % p) - p / 2) < 0.025].mean()
        off = bass[np.abs(((t - phase) % p) - p / 2) < 0.025].mean()
        if off > on:
            phase = (phase + p / 2) % p
    return float(bpm), float(comb), float(phase)


def detect_tempo(env, dt, bass=None):
    """(bpm, time of a beat in seconds). Songs are assumed to keep one tempo; the editor can change it."""
    bpm, _, phase = _detect(env, dt, bass)
    return bpm, phase


# ---------------------------------------------------------------------------- per-frame cache

CACHE_DIR = os.path.join(paths.DATA, 'lab-cache')
FRAMES_VERSION = 2          # 2: music layers (labcues.layers)
GRID_VERSION = 4            # bump when regrid() changes, so grids saved by older versions are read again
SWING = 1.5                 # off-beat onsets this much stronger at 2/3 of the beat than at 1/2: a swung song
_MEM = {}                   # cache key -> frames of the song opened last


def _cache_key(path):
    # separated stems or not is part of the key: installing Demucs later re-reads the song once
    ver = '%d%s' % (FRAMES_VERSION, 's' if labstems.available() else '')
    try:
        st = os.stat(path)
        sig = '%s|%d|%d|%s' % (os.path.abspath(path).lower(), st.st_size, int(st.st_mtime), ver)
    except OSError:
        sig = '%s|%s' % (os.path.abspath(path).lower(), ver)
    return hashlib.sha1(sig.encode('utf-8')).hexdigest()


def has_frames(music_path):
    """True when regrid() can run at once (the song's per-frame data is cached)."""
    if not music_path:
        return False
    key = _cache_key(music_path)
    return key in _MEM or os.path.isfile(os.path.join(CACHE_DIR, key + '.npz'))


def frames(music_path, status=lambda s: None, build=True):
    """Everything about the audio that does not depend on the beat grid, computed once per song file and kept in
    data/lab-cache (about 350 KB per song) and in memory: the onset envelope and snare/hi-hat band flux (5 ms),
    DDC step placement scores for all five difficulties (10 ms), note onsets and held notes (labcues), plus the
    waveform strip's loudness and chroma (wavestrip, its own cache). regrid() turns these into the 16th-note
    grid for any timing in tens of milliseconds, so the grid can never be older than the offset it was read for.
    With build=False returns None instead of decoding (a first analysis takes about 20 s: run it in a Job)."""
    key = _cache_key(music_path)
    fr = _MEM.get(key)
    if fr is not None:
        return fr
    path = os.path.join(CACHE_DIR, key + '.npz')
    fr = None
    if os.path.isfile(path):
        try:
            with np.load(path) as z:
                fr = _thaw({k: z[k] for k in z.files})
        except Exception:
            fr = None
    if fr is None:
        if not build:
            return None
        fr = _build_frames(music_path, status)
        os.makedirs(CACHE_DIR, exist_ok=True)
        tmp = path[:-4] + '.tmp.npz'
        np.savez_compressed(tmp, **_freeze(fr))
        os.replace(tmp, path)
    wave = wavestrip.analyse(music_path) or {}
    fr['loud'] = np.asarray(wave.get('env', np.zeros(0)), np.float32)
    fr['pitch_class'] = wave.get('pitch_class')
    fr['pitch_strength'] = wave.get('pitch_strength')
    fr['main_note'] = wave.get('main_note')
    fr['key'] = str(wave.get('key', ''))
    _MEM.clear()                        # the DDC scores are large; keep one song
    _MEM[key] = fr
    return fr


def _build_frames(music_path, status):
    status('Listening to the song')
    a, rate = chartsync._decode(music_path)
    env, beat, dt = _envelopes_from(a, rate)
    fr = {'env': env.astype(np.float32), 'beat': beat.astype(np.float32), 'dt': float(dt), 'length': float(len(env) * dt)}
    af = (a / 32768.0).astype(np.float32)
    if rate == ddcplace.RATE and len(af) and ddcplace.available():
        status('Reading where a charter would put steps')
        fr['sal'] = ddcplace.salience(af, difficulties=range(len(ddcplace.DIFFICULTIES))).astype(np.float32)
    if rate == labcues.RATE:
        status('Listening for notes and held notes')
        c = labcues.cues(af, rate)
        if c:
            fr['cue_env'] = np.asarray(c['env'], np.float32)
            fr['held'] = np.array(c['held'] or np.zeros((0, 3)), np.float32).reshape(-1, 3)
        # which layer of the music each onset belongs to: separated stems when Demucs is installed (vocals really
        # are the voice), else the harmonic/percussive split (pitched vs struck)
        lay, source = None, 'hpss'
        if labstems.available():
            lay = labstems.layers(music_path, status)
            source = 'stems' if lay else 'hpss'
        if lay is None:
            status('Telling the vocals, melody and drums apart')
            lay = labcues.layers(af, rate)
        for name, env in (lay or {}).items():
            fr['L_' + name] = env
        fr['layer_source'] = source
    return fr


_HALF = ('env', 'beat', 'sal', 'cue_env')          # stored as float16: plenty for scores in 0..20


def _half(k):
    return k in _HALF or k.startswith('L_')


def _freeze(fr):
    return {k: (np.asarray(v, np.float16) if _half(k) else np.asarray(v))
            for k, v in fr.items() if k not in ('loud', 'pitch_class', 'pitch_strength', 'main_note', 'key')}


def _thaw(fr):
    return {k: (v.astype(np.float32) if _half(k) else v.item() if v.ndim == 0 else v) for k, v in fr.items()}


def swing_of(fr, timing):
    """How swung the song is: off-beat onsets (hits and notes) at 2/3 of the beat over those at 1/2. Straight songs
    read 0.3-0.9; Everybody Wants to Rule the World (whose official chart puts 28% of its steps on triplets) 2.2."""
    e = fr.get('L_perc')
    h = fr.get('L_harm')
    if e is None or h is None:
        return 0.0
    both = e + h
    beats = _times(timing, np.arange(int(max(0.0, timing.beat_at(0.0))), int(timing.beat_at(fr['length'])) - 1))
    beats = beats[beats > 0]
    if len(beats) < 16:
        return 0.0
    spb = 60.0 / timing.bpms[0][1]
    straight = float(labcues.layer_at(both, beats + spb / 2, 0.015).mean()) or 1e-6
    return round(float(labcues.layer_at(both, beats + spb * 2 / 3, 0.015).mean()) / straight, 2)


def _rank(x):
    o = np.argsort(np.argsort(x, kind='stable'), kind='stable').astype(np.float32)
    return o / max(1, len(x) - 1)


# ---------------------------------------------------------------------------- the grid

def song_timing(bpm, offset, shifts=()):
    """simfile.Timing for a Lab project: one BPM, an offset, and grid breaks [(beat, seconds)]: where the music's
    beat grid moves (a mashup's edited gap, a pause). seconds > 0 is a pause (a STOP in the chart), < 0 a jump
    ahead (a WARP), so the chart beats after the break stay on the music's beats."""
    stops = [(float(b), float(s)) for b, s in (shifts or ()) if s > 0]
    warps = [(float(b), -float(s) * bpm / 60.0) for b, s in (shifts or ()) if s < 0]
    return simfile.Timing(offset, [(0.0, bpm)], stops=stops, warps=warps)


def timing_sig(timing):
    """What regrid() depends on: (bpm, offset, shifts)."""
    bpm = float(timing.bpms[0][1])
    shifts = [[float(b), round(float(v), 3)] for b, v in timing.stops]
    shifts += [[float(b), -round(float(w) * 60.0 / bpm, 3)] for b, w in timing.warps]
    return bpm, round(float(timing.offset), 3), sorted(shifts)


def grid_matches(an, timing):
    """Was this analysis dict read for this timing (and by this version of regrid)?"""
    if not an or an.get('v') != GRID_VERSION:
        return False
    bpm, offset, shifts = timing_sig(timing)
    mine = [[round(float(b), 3), round(float(s), 3)] for b, s in (an.get('shifts') or [])]
    return (abs(float(an.get('bpm', 0)) - bpm) < 1e-3 and abs(float(an.get('offset', 1e9)) - offset) < 6e-4
            and mine == [[round(b, 3), round(s, 3)] for b, s in shifts])


def _times(timing, beats):
    return np.array([timing.time_at(float(b)) for b in beats], np.float64)


def regrid(fr, timing, status=lambda s: None):
    """The 16th-note grid for one timing, from the per-frame data: what the generator, the assistant and the
    editor read. Keys: bpm, offset, shifts, v, length, measures, grid [measures][16] onset strength, loudness
    per measure, same_as (measure that sounds the same, or -1), key, sample_start, chroma [measures][12],
    pitch [measures][16] (main note), ddc [measures][16][5] step placement scores, notes [measures][16] note
    onsets, held [[tick, length]] held notes; _notes_env (not saved) for lining up lyrics."""
    env, dt, length = fr['env'], fr['dt'], fr['length']
    bpm, offset, shifts = timing_sig(timing)
    measures = max(1, int(np.ceil(max(0.0, timing.beat_at(length)) / 4.0)))
    swing = swing_of(fr, timing)
    slot_beats = np.arange(measures * 16) / 4.0
    if swing >= SWING:
        # a swung song: its off-beats sound at 2/3 of the beat, so read (and later write) them there
        k = np.arange(measures * 16) % 4
        slot_beats = np.where(k == 2, np.floor(slot_beats) + 2.0 / 3.0, slot_beats)
    times = _times(timing, slot_beats)
    m_start = times[::16]
    m_end = np.append(m_start[1:], timing.time_at(measures * 4.0))
    # 16th-note onset strength, normalised against the song's own busy parts
    grid = np.array([_peak(env, dt, t, 0.02) for t in times], np.float32).reshape(measures, 16)
    overall = float(np.percentile(grid[grid > 0], 95)) if (grid > 0).any() else 1.0
    local = np.array([np.percentile(grid[max(0, m - 4):m + 5], 95) for m in range(measures)])
    grid /= np.maximum(local, overall * 0.3)[:, None]
    grid = np.minimum(grid, 1.5)
    loud = fr.get('loud')
    loudness = np.zeros(measures, np.float32)
    if loud is not None and len(loud):
        for m in range(measures):
            a, b = int(m_start[m] / 0.01), int(m_end[m] / 0.01)
            seg = loud[max(0, a):max(0, min(len(loud), b))]
            loudness[m] = float(seg.mean()) if len(seg) else 0.0
    # measures that sound like an earlier one (same rhythm shape), for reusing patterns when the music repeats
    same_as = [-1] * measures
    norms = np.linalg.norm(grid, axis=1) + 1e-6
    for m in range(measures):
        for j in range(max(0, m - 64), m):
            if loudness[m] > 0.1 and abs(loudness[m] - loudness[j]) < 0.25 and grid[m] @ grid[j] / (norms[m] * norms[j]) > 0.93:
                same_as[m] = same_as[j] if same_as[j] >= 0 else j
                break
    sample = _loudest_window(loud, 15.0) if loud is not None and len(loud) else max(0.0, length * 0.35)
    chroma = labcues.chroma_between(fr.get('pitch_class'), fr.get('pitch_strength'), wavestrip.PITCH_STEP, m_start, m_end)
    notes = fr.get('main_note')
    lay = {}
    for name in labcues.LAYERS:
        env_l = fr.get('L_' + name)
        if env_l is not None:
            lay[name] = _rank(labcues.layer_at(env_l, times)).reshape(measures, 16).round(2).tolist()
    an = {'bpm': bpm, 'offset': offset, 'shifts': shifts, 'v': GRID_VERSION, 'length': round(length, 2), 'measures': measures,
          'swing': swing, 'swung': bool(swing >= SWING), 'layers': lay, 'layer_source': str(fr.get('layer_source', 'hpss')),
          'grid': grid.round(3).tolist(), 'loudness': loudness.round(3).tolist(), 'same_as': same_as,
          'key': fr.get('key', ''), 'sample_start': round(sample, 2), 'chroma': chroma.round(2).tolist(),
          'pitch': _pitch_at(notes, times, measures) if notes is not None else []}
    sal = fr.get('sal')
    if sal is not None and len(sal):
        an['ddc'] = ddc_slots_at(sal, times).round(3).tolist()
    cue = fr.get('cue_env')
    if cue is not None and len(cue):
        an['notes'] = labcues.slots_at(cue, times).round(3).tolist()
        an['held'] = []
        for s, e, _ in fr.get('held', []):
            if e <= m_start[0]:
                continue
            b0, b1 = timing.beat_at(float(s)), timing.beat_at(float(e))
            an['held'].append([int(round(b0 * 4)) * 12, max(12, int(round((b1 - b0) * 4)) * 12)])
        an['_notes_env'] = cue
    return an


def ddc_slots_at(sal, times):
    """Placement scores [difficulties, frames at 100 Hz] at slot times -> [measures, 16, difficulties], each slot
    taking the highest score from 10 ms before to 20 ms after it (the model's peaks sit on the step or just after)."""
    f = np.round(np.asarray(times) * ddcplace.FRAME_RATE).astype(int)
    out = np.zeros((len(f), sal.shape[0]), np.float32)
    for shift in (-1, 0, 1, 2):
        ff = f + shift
        ok = (ff >= 0) & (ff < sal.shape[1])
        out[ok] = np.maximum(out[ok], sal[:, ff[ok]].T)
    return out.reshape(len(f) // 16, 16, sal.shape[0])


def ddc_slots(sal, t0, spb, measures):
    """The same on a plain grid (labtrain.py)."""
    return ddc_slots_at(sal, t0 + np.arange(measures * 16) / 4.0 * spb)


def analyse(music_path, status=lambda s: None, bpm=None, offset=None, shifts=None):
    """First look at a song (bpm and offset None): tempo, then the beat and the downbeat by labbeat.grid_start,
    which was right on 77% of official charts against 62% for loudness alone (`python labtrain.py grid`).
    With a bpm and offset (and grid breaks): just the grid for that timing. Returns regrid()'s dict plus
    'grid_info' (how sure the beat/off-beat choice was) on a first look."""
    fr = frames(music_path, status)
    info = None
    if bpm is None or offset is None:
        status('Listening for the beat')
        bpm_d, comb, flux = _detect(fr['env'], fr['dt'], fr['beat'])
        bpm = float(bpm) if bpm else bpm_d
        t0, info = labbeat.grid_start(bpm, comb, fr['length'], fr.get('sal'), fr.get('loud'), fr.get('pitch_class'),
                                      fr.get('pitch_strength'), flux_phase=flux)
        offset, shifts = round(-t0, 3), []
    status('Reading the rhythm')
    an = regrid(fr, song_timing(float(bpm), float(offset), shifts or []), status)
    if info:
        an['grid_info'] = {'source': info.get('source', ''), 'margin': round(float(info.get('margin', 0.0)), 3),
                           'downbeat_votes': info.get('votes', {})}
    return an


# ---------------------------------------------------------------------------- checks

def grid_lag(fr, timing, note_times=()):
    """The chart against the audio, chartsync.measure's way but from the cached onset envelope: how many ms the
    beats (and the chart's notes, when given) sit after the onsets. lag > 0: the arrows come early; move them
    later with offset -= lag/1000. 'confident' follows chartsync's rules."""
    env, dt, length = fr['env'], fr['dt'], fr['length']
    bpm = timing.bpms[0][1]
    first = max(0.0, timing.beat_at(0.0))
    beats = _times(timing, np.arange(int(first), int(timing.beat_at(length)) + 1))
    beats = beats[(beats >= 0) & (beats < length)]
    reach = int(min(120, 0.4 * 60000.0 / max(bpm, 1.0)))
    lags = np.arange(-reach, reach + 1) / 1000.0

    def best(times):
        scores = []
        for lag in lags:
            i = np.round((times + lag) / dt).astype(int)
            i = i[(i >= 0) & (i < len(env))]
            scores.append(env[i].mean() if len(i) else 0.0)
        scores = np.array(scores)
        k = int(np.argmax(scores))
        return lags[k] * 1000.0, float(scores[k] / (np.median(scores) or 1.0))
    if len(beats) < 8:
        return {'lag_ms': 0, 'confident': False, 'reason': 'too short'}
    lag_beats, strength_b = best(beats)
    ntimes = np.array(sorted({round(float(t), 4) for t in note_times if 0 <= t < length}))
    if len(ntimes) >= 30:
        lag_notes, strength = best(ntimes)
    else:
        lag_notes, strength = lag_beats, strength_b
    lag = (lag_beats + lag_notes) / 2.0 + chartsync.DETECTOR_BIAS_MS
    agree = abs(lag_beats - lag_notes)
    confident = ((agree <= 20 and strength >= 1.5) or (agree <= 5 and strength >= 1.3)) \
        and abs(lag) <= 90 and abs(lag_notes) < reach - 2 and abs(lag_beats) < reach - 2
    return {'lag_ms': int(round(lag)), 'confident': bool(confident), 'beats_ms': int(round(lag_beats)),
            'notes_ms': int(round(lag_notes)), 'strength': round(strength, 2)}


def window_shifts(fr, timing, window=20.0, step=0.005):
    """Does the beat grid hold through the whole song? For each `window` seconds: how far (s) DDC's step scores
    say the music's beats are from the chart's beats, searched over a whole beat, plus a confidence (peak over
    median score; below 1.5 the window has too few steps to say). [(start, shift, conf)]. A mashup or an edited
    gap shows as a jump that then holds (labbeat.grid_breaks); on official songs 89% of confident windows agree
    with the whole song within 15 ms."""
    sal = fr.get('sal')
    length = fr['length']
    if sal is None or not len(sal) or length <= 0:
        return []
    bpm = timing.bpms[0][1]
    spb = 60.0 / bpm
    beats = _times(timing, np.arange(int(max(0.0, timing.beat_at(0.0))), int(timing.beat_at(length)) + 1))
    offs = np.arange(-0.5 * spb, 0.5 * spb, step)
    out = []
    for a in np.arange(0.0, length - window / 2, window):
        kk = beats[(beats >= a) & (beats < a + window)]
        if len(kk) < 8:
            continue
        sc = np.array([labbeat.ddc_interp(sal, kk + o).mean() for o in offs])
        j = int(np.argmax(sc))
        out.append((float(a), float(offs[j]), float(sc[j] / (np.median(sc) or 1e-6))))
    return out


def offbeat_margin(fr, timing):
    """Does a charter's grid sit on these beats or half a beat away? DDC's Beginner/Easy scores on the chart's
    beats against the half-beat-shifted grid: (half - on) / max, so > 0 means the off-beat fits better. On
    official charts a margin of 0.3 or more picked the right side 98% of the time (labbeat.choose_phase)."""
    sal, length = fr.get('sal'), fr['length']
    if sal is None or not len(sal):
        return 0.0
    spb = 60.0 / timing.bpms[0][1]
    beats = _times(timing, np.arange(int(max(0.0, timing.beat_at(0.0))), int(timing.beat_at(length)) + 1))
    beats = beats[(beats >= 0) & (beats < length)]
    if len(beats) < 8:
        return 0.0
    on, off = float(labbeat.ddc_at(sal, beats).mean()), float(labbeat.ddc_at(sal, beats + spb / 2).mean())
    return round((off - on) / max(on, off, 1e-6), 3)


def grid_check(fr, timing, note_times=()):
    """Everything the editor and the assistant get to see about the grid against the music: {'lag_ms',
    'confident', ..., 'offbeat': margin (> 0.3: the steps probably sit on the off-beat), 'breaks':
    [[time, shift_s, shift_beats]], 'windows': [[start, shift, conf]]}."""
    out = grid_lag(fr, timing, note_times)
    win = window_shifts(fr, timing)
    spb = 60.0 / timing.bpms[0][1]
    out['windows'] = [[round(a, 1), round(s, 3), round(c, 2)] for a, s, c in win]
    out['breaks'] = [[round(t, 1), round(s, 3), round(b, 2)] for t, s, b in labbeat.grid_breaks(win, spb)]
    out['offbeat'] = offbeat_margin(fr, timing)
    return out


def audio_start(path):
    """Seconds the file's audio timeline starts at (a container start time, 0 for a clean file)."""
    return bgvideo.probe_start(path)


def needs_start_fix(path):
    """Does this song file seek early? Only files whose timeline starts late (audio pulled out of a video before
    2026-09-24, or a dropped .ogg made that way). An mp3's 25 ms decoder delay is normal and seeks exactly."""
    return bool(path) and os.path.isfile(path) and not path.lower().endswith('.mp3') and audio_start(path) >= 0.005


def fix_audio_start(path, video=None):
    """Make a song file's timeline start at 0 so pygame's play(start=t) lands on t. Measured with a sample-exact
    capture: such a file seeked 42 ms early, and asking for a later start did not help, so the file itself is
    rewritten: pulled out of its video again with AUDIO_FILTER (exact) when the project has one, else a lossless
    remux (within 3 ms). Returns True when the file was rewritten."""
    if not needs_start_fix(path):
        return False
    tmp = path + '.fixed' + os.path.splitext(path)[1]
    if video and os.path.isfile(video) and path.lower().endswith('.ogg'):
        ok = _ff(['-i', video, '-vn', '-sn', '-af', AUDIO_FILTER, '-c:a', 'libvorbis', '-q:a', '6', tmp])
    else:
        ok = _ff(['-i', path, '-c:a', 'copy', '-avoid_negative_ts', 'make_zero', '-start_at_zero', tmp])
    if not ok or not os.path.isfile(tmp) or os.path.getsize(tmp) < 1000:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False
    os.replace(tmp, path)
    bgvideo.forget_start(path)
    return True


def _peak(env, dt, t, win=0.025):
    a, b = int((t - win) / dt), int((t + win) / dt) + 1
    if b <= 0 or a >= len(env):
        return 0.0
    return float(env[max(0, a):min(len(env), b)].max())


def _loudest_window(loud, secs):
    n = int(secs / 0.01)
    if loud is None or len(loud) <= n:
        return 0.0
    c = np.cumsum(np.insert(loud, 0, 0))
    sums = c[n:] - c[:-n]
    return round(float(np.argmax(sums[: len(sums) - n // 2]) * 0.01), 2)


def _pitch_at(notes, times, measures):
    idx = (np.asarray(times) / wavestrip.PITCH_STEP).astype(int)
    ok = (idx >= 0) & (idx < len(notes))
    out = np.zeros(len(idx), np.int32)
    out[ok] = np.asarray(notes)[idx[ok]]
    return out.reshape(measures, 16).tolist()
