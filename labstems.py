"""Optional: split a song into vocals, drums, bass and other instruments with Demucs (Meta, MIT licence;
github.com/facebookresearch/demucs), so Lab mode knows which layer of the music each onset comes from.

Without PyTorch and Demucs installed this module reports itself unavailable and labcues.layers() falls back to
its harmonic/percussive split (pitched vs struck sounds, which cannot tell a voice from a violin). The game's
packages do not include them (about 3 GB); on a PC with Python, `pip install torch torchaudio demucs` (with the
CUDA build of torch for an NVIDIA card) is enough, and the model weights (about 80 MB) download on first use.

layers(path) -> onset envelopes at 100 Hz, the same names as labcues.layers: vocal (sung syllables, from the
vocal stem), harm (melody and chords: the 'other' stem), bass, perc (the drum stem), kick / snare / hat (bands of
the drum stem). Each is scaled so 1 is a strong onset for that layer in that song.
"""
import os
import subprocess

import numpy as np

RATE, HOP, N_FFT = 44100, 441, 2048
FPS = RATE / HOP
MODEL = 'htdemucs'
_model = None
_why = None
# stem, low Hz, high Hz for each layer
BANDS = {'vocal': ('vocals', 150, 5000), 'harm': ('other', 100, 5000), 'bass': ('bass', 30, 300),
         'perc': ('drums', 30, 11000), 'kick': ('drums', 30, 150), 'snare': ('drums', 150, 1000), 'hat': ('drums', 5000, 11000)}


_found = None


def available():
    """True when PyTorch and Demucs are installed. Only looks them up (importing torch takes seconds, so that
    happens in the analysis job, never on the game's thread)."""
    global _found, _why
    if _found is None:
        import importlib.util
        _found = all(importlib.util.find_spec(m) is not None for m in ('torch', 'demucs'))
        if not _found:
            _why = 'PyTorch and Demucs are not installed'
    return _found


def device():
    import torch
    return 'cuda' if torch.cuda.is_available() else 'cpu'


def _load():
    global _model
    if _model is None:
        from demucs.pretrained import get_model
        _model = get_model(MODEL)
        _model.eval()
    return _model


def _decode_stereo(path):
    import bgvideo
    exe = bgvideo.ffmpeg_path()
    flags = (subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS) if os.name == 'nt' else 0
    raw = subprocess.run([exe, '-v', 'error', '-nostdin', '-i', path, '-ac', '2', '-ar', str(RATE), '-f', 's16le', '-'],
                         capture_output=True, creationflags=flags).stdout
    return (np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0).reshape(-1, 2).T.copy()


def separate(path, status=lambda s: None):
    """{'vocals', 'drums', 'bass', 'other'}: mono float32 stems at 44.1 kHz."""
    import torch
    from demucs.apply import apply_model
    status('Separating vocals, drums and instruments (%s)' % device())
    wav = torch.from_numpy(_decode_stereo(path))
    ref = wav.mean(0)
    mean, std = float(ref.mean()), float(ref.std()) or 1.0
    model = _load()
    with torch.no_grad():
        out = apply_model(model, ((wav - mean) / std)[None], device=device(), split=True, overlap=0.25, progress=False)[0]
    out = out * std + mean
    return {name: out[i].mean(0).cpu().numpy().astype(np.float32) for i, name in enumerate(model.sources)}


def _flux(x, lo, hi):
    from numpy.lib.stride_tricks import sliding_window_view
    k0, k1 = int(lo * N_FFT / RATE), int(hi * N_FFT / RATE) + 1
    frames = (len(x) - N_FFT) // HOP + 1
    if frames < 8:
        return np.zeros(max(0, frames), np.float32)
    window = np.hanning(N_FFT).astype(np.float32)
    view = sliding_window_view(x, N_FFT)[::HOP][:frames]
    mag = np.empty((frames, k1 - k0), np.float32)
    for s in range(0, frames, 2000):
        mag[s:s + 2000] = np.abs(np.fft.rfft(view[s:s + 2000] * window, axis=1))[:, k0:k1]
    ref = float(np.percentile(mag, 99)) or 1.0
    lg = np.log1p(mag * (100.0 / ref))
    flux = np.zeros(frames, np.float32)
    flux[2:] = np.maximum(0.0, lg[2:] - lg[:-2]).sum(axis=1)
    flux = np.convolve(flux, np.array([0.25, 0.5, 0.25], np.float32), mode='same')
    p95 = float(np.percentile(flux, 95))
    return (flux / p95 if p95 > 1e-6 else flux).astype(np.float32)


def layers(path, status=lambda s: None):
    """Onset envelopes per layer from the separated stems, or None when Demucs is not available or fails."""
    if not available():
        return None
    try:
        stems = separate(path, status)
    except Exception as e:                       # out of GPU memory, a broken model download...: fall back
        global _why
        _why = '%s: %s' % (type(e).__name__, e)
        return None
    status('Reading each part\'s rhythm')
    return {name: _flux(stems[stem], lo, hi) for name, (stem, lo, hi) in BANDS.items()}


def why_not():
    return _why or ''
