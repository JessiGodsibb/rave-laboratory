"""Step placement scores from Dance Dance Convolution (Donahue, Lipton & McAuley, ICML 2017).

DDC's placement model reads a log-Mel spectrogram and says, 100 times a second, how likely a human charter
would put a step there. The weights come from github.com/chrisdonahue/ddc_onset (MIT, see
data-static/ddc_placement-LICENSE.txt), converted once to data-static/ddc_placement.npz. The model is small
(two conv layers, three dense), so it runs here in numpy with no PyTorch; the output matches the original
PyTorch module to within float rounding.

salience(samples)  ->  array [len(difficulties), frames], 0..1, frame f at f / 100 s
"""
import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

import paths

RATE = 44100
FRAME_RATE = 100
HOP = RATE // FRAME_RATE
FFTS = (1024, 2048, 4096)
DIFFICULTIES = ('Beginner', 'Easy', 'Medium', 'Hard', 'Challenge')   # the model's 5 conditioning classes
CONTEXT = 7                    # frames either side the first conv layer sees
_W = None


def available():
    try:
        _weights()
        return True
    except Exception:
        return False


def _weights():
    global _W
    if _W is None:
        with np.load(paths.resource('data-static/ddc_placement.npz')) as z:
            _W = {k: z[k].astype(np.float32) for k in z.files}
    return _W


def spectrogram(a):
    """Log-Mel spectrogram [frames, 80, 3] of mono 44.1 kHz samples, one frame per 10 ms centred on the hop.
    (The original's 'zero-phase' half swap is a circular shift, which leaves the power spectrum as it is.)"""
    w = _weights()
    a = np.asarray(a, np.float32)
    frames = -(-(len(a) + FFTS[0] // 2) // HOP)
    out = np.empty((frames, 80, len(FFTS)), np.float32)
    for i, n in enumerate(FFTS):
        padded = np.concatenate([np.zeros(n // 2, np.float32), a, np.zeros(n, np.float32)])
        view = sliding_window_view(padded, n)[::HOP][:frames]
        win, mel = w['window_%d' % n], w['mel_%d' % n]
        for s in range(0, frames, 2048):
            spec = np.fft.rfft(view[s:s + 2048] * win, axis=1)
            power = (spec.real ** 2 + spec.imag ** 2).astype(np.float32)
            out[s:s + 2048, :, i] = np.log(power @ mel + 1e-16)
    return out


def _conv_relu_pool(x, w, b):
    """x [C, T, F], w [O, C, kt, kf] -> relu(conv) max-pooled by 3 along F: [O, T-kt+1, (F-kf+1)//3]."""
    o, c, kt, kf = w.shape
    patches = sliding_window_view(x, (kt, kf), axis=(1, 2))              # C, T', F', kt, kf
    y = np.tensordot(w, patches, axes=([1, 2, 3], [0, 3, 4])) + b[:, None, None]
    y = np.maximum(y, 0)
    f = y.shape[2] // 3 * 3
    return y[:, :, :f].reshape(o, y.shape[1], f // 3, 3).max(axis=3)


def placement(spec, difficulties=(4,), chunk=1024):
    """Placement scores [len(difficulties), frames] from a spectrogram made by spectrogram()."""
    w = _weights()
    x = (spec - w['norm_mean']) / w['norm_std']
    x = np.pad(x.transpose(2, 0, 1), ((0, 0), (CONTEXT, CONTEXT), (0, 0)))          # 3, T+14, 80
    t_all = spec.shape[0]
    d0w, d0b = w['dense0_weight'], w['dense0_bias']
    feat_w = d0w[:, :1120].T                                                          # 1120, 256
    out = np.empty((len(difficulties), t_all), np.float32)
    for a in range(0, t_all, chunk):
        b = min(t_all, a + chunk)
        c = _conv_relu_pool(x[:, a:b + 2 * CONTEXT], w['conv0_weight'], w['conv0_bias'])
        c = _conv_relu_pool(c, w['conv1_weight'], w['conv1_bias'])                    # 20, n+6, 8
        c = c.transpose(1, 2, 0).reshape(c.shape[1], 160)                             # time, freq*channel
        feats = sliding_window_view(c, 7, axis=0).transpose(0, 2, 1).reshape(b - a, 1120)
        h = feats @ feat_w + d0b
        for i, d in enumerate(difficulties):
            h0 = np.maximum(h + d0w[:, 1120 + d], 0)                                  # one-hot difficulty
            h1 = np.maximum(h0 @ w['dense1_weight'].T + w['dense1_bias'], 0)
            logit = h1 @ w['output_weight'][0] + w['output_bias'][0]
            out[i, a:b] = 1.0 / (1.0 + np.exp(-logit))
    return out


def salience(a, difficulties=(4,)):
    return placement(spectrogram(a), difficulties)
