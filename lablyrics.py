"""Timed lyrics for Lab mode songs, so the editor and the assistant know where each line is sung.

Where they come from (first found wins):
  1. an .lrc file in the song's folder. lyrics.lrc is written there after an online lookup: edit it to fix a line.
  2. synchronized lyrics in the song file's tags (ID3 SYLT, or LRC text in a LYRICS / SYNCEDLYRICS tag)
  3. LRCLIB (https://lrclib.net), a free database of synced lyrics, looked up by artist, title and length when
     the machine setting lab_lyrics is 'online'. Only the artist, title and length are sent.

Released-track timings can be off for a song file with a longer or shorter intro, so align() moves them onto the
song's own note onsets (labcues) when that fits clearly better.
"""
import difflib
import glob
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import numpy as np

import labcues

API = 'https://lrclib.net/api/'
AGENT = 'Rave Laboratory (https://github.com/LinuxJessi/rave-laboratory)'
_TAG = re.compile(r'\[(\d+):(\d+(?:[.:]\d+)?)\]')
_WORD = re.compile(r'<\d+:\d+(?:[.:]\d+)?>')


def parse_lrc(text):
    """[(seconds, line)] from LRC text (several time tags per line, [offset:ms] and <word> tags allowed)."""
    shift = 0.0
    m = re.search(r'\[offset:\s*([+-]?\d+)\]', text or '', re.I)
    if m:
        shift = int(m.group(1)) / 1000.0
    out = []
    for raw in (text or '').splitlines():
        tags = _TAG.findall(raw)
        if not tags:
            continue
        words = _WORD.sub('', _TAG.sub('', raw)).strip()
        for mm, ss in tags:
            out.append((round(int(mm) * 60 + float(ss.replace(':', '.')) - shift, 3), words))
    return sorted((t, w) for t, w in out if w)


def to_lrc(lines, about=''):
    head = '[re:%s]\n' % about if about else ''
    return head + ''.join('[%02d:%05.2f]%s\n' % (int(t // 60), t % 60, w) for t, w in lines)


def from_files(folder, music_path):
    files = sorted(glob.glob(os.path.join(folder, '*.lrc')), key=lambda f: os.path.basename(f).lower() != 'lyrics.lrc')
    for f in files:
        try:
            with open(f, encoding='utf-8-sig', errors='replace') as fh:
                lines = parse_lrc(fh.read())
            if lines:
                return lines, os.path.basename(f)
        except OSError:
            pass
    try:
        import mutagen
        tags = mutagen.File(music_path)
    except Exception:
        tags = None
    if tags is None or not getattr(tags, 'tags', None):
        return None, ''
    for key in list(tags.tags.keys()):
        if str(key).startswith('SYLT'):
            frame = tags.tags[key]
            lines = [(round(ms / 1000.0, 3), txt.strip()) for txt, ms in getattr(frame, 'text', []) if txt.strip()]
            if lines:
                return sorted(lines), 'song file tags'
    for key in ('SYNCEDLYRICS', 'LYRICS', 'syncedlyrics', 'lyrics', '\xa9lyr'):
        try:
            val = tags.tags.get(key)
        except Exception:
            val = None
        text = val[0] if isinstance(val, list) and val else val
        if isinstance(text, str) and _TAG.search(text):
            return parse_lrc(text), 'song file tags'
    return None, ''


def _get(url, timeout=10, tries=2):
    """JSON from LRCLIB; a busy server (5xx) or a dropped connection gets one more try after a moment."""
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code < 500 or i + 1 == tries:
                raise
        except (urllib.error.URLError, OSError):
            if i + 1 == tries:
                raise
        time.sleep(1.5)


def _clean(title):
    title = re.sub(r'\s*[\(\[][^\)\]]*(official|video|audio|lyric|visuali[sz]er|remaster|mv|hd)[^\)\]]*[\)\]]', '', title, flags=re.I)
    return re.sub(r'\s+(ft\.?|feat\.?)\s.*$', '', title, flags=re.I).strip()


def from_lrclib(artist, title, length):
    """(lines, 'LRCLIB #id') for the synced lyrics whose track length is closest, or (None, reason)."""
    if not title:
        return None, 'no title'
    title = _clean(title)
    try:
        if artist and length:
            q = urllib.parse.urlencode({'artist_name': artist, 'track_name': title, 'duration': int(round(length))})
            try:
                hit = _get(API + 'get?' + q)
                if hit.get('syncedLyrics'):
                    return parse_lrc(hit['syncedLyrics']), 'LRCLIB #%s' % hit.get('id')
            except (urllib.error.URLError, OSError, ValueError):
                pass                                   # not found or busy: the search below may still have it
        q = urllib.parse.urlencode({'track_name': title, 'artist_name': artist} if artist else {'q': title})
        found = [r for r in _get(API + 'search?' + q) if isinstance(r, dict) and r.get('syncedLyrics')]
    except (urllib.error.URLError, OSError, ValueError) as e:
        return None, 'LRCLIB lookup failed (%s)' % e
    if artist:
        found = [r for r in found if difflib.SequenceMatcher(None, r.get('artistName', '').lower(), artist.lower()).ratio() > 0.6]
    if not found:
        return None, 'LRCLIB has no synced lyrics for it'
    best = min(found, key=lambda r: abs((r.get('duration') or 0) - (length or 0)))
    return parse_lrc(best['syncedLyrics']), 'LRCLIB #%s' % best.get('id')


def align(lines, env, length):
    """Seconds to add to every line so line starts sit on the song's note onsets; 0 unless clearly better."""
    if not lines or env is None or len(env) < 100:
        return 0.0
    # strongest onset from 60 ms before to 150 ms after each moment
    win = np.max(np.lib.stride_tricks.sliding_window_view(np.pad(env, (6, 15)), 22), axis=1)
    starts = np.array([t for t, _ in lines])

    def score(shift):
        f = np.round((starts + shift - labcues.CENTER) * labcues.FPS).astype(int) + 6
        ok = (f >= 0) & (f < len(win))
        return float(win[f[ok]].sum() / len(starts)) if ok.any() else 0.0

    shifts = np.arange(-15.0, 15.0, 0.02)
    shifts = shifts[(starts[0] + shifts >= -0.5) & (starts[-1] + shifts <= length + 0.5)]
    if not len(shifts):
        return 0.0
    scores = np.array([score(s) for s in shifts])
    best = float(shifts[int(scores.argmax())])
    here = score(0.0)
    return round(best, 2) if scores.max() > here * 1.15 + 0.02 and abs(best) >= 0.1 else 0.0


def find(project, env=None, online=True, length=None):
    """Lyrics for a Lab project: {'source', 'shift', 'lines': [[seconds, text]]} (shift already applied to the
    lines), or {'source': '', 'why': ...} when there are none. Writes lyrics.lrc after an online lookup."""
    lines, source = from_files(project.folder, project.music_path())
    fetched = False
    if not lines and online:
        lines, source = from_lrclib(project.artist, project.title, length)
        fetched = bool(lines)
    if not lines:
        return {'source': '', 'why': source or 'no lyrics file', 'lines': []}
    if fetched:
        try:
            with open(os.path.join(project.folder, 'lyrics.lrc'), 'w', encoding='utf-8', newline='\n') as f:
                f.write(to_lrc(lines, source))
            source = 'lyrics.lrc from ' + source
        except OSError:
            pass
    shift = align(lines, env, length or 0) if env is not None else 0.0
    return {'source': source, 'shift': shift, 'lines': [[round(t + shift, 3), w] for t, w in lines]}
