"""
Turn a 30 s song preview into a background bed for one video (pure Python + FFmpeg for decoding only:
the render worker has no numpy, and its FFmpeg has no EQ or crossfade filters).

  1. trim the preview's own fade-in/fade-out
  2. vocal-pocket EQ: a gentle dip around 2.1 kHz, where speech consonants live
  3. loudness curve -> the strongest section (usually the chorus or drop)
  4. arrange: that section lands on the story's climax, and the bed is joined where the music best matches
     itself (onset correlation), so there is normally one musical crossfade instead of restarts from 0:00
"""
from __future__ import annotations

import math
import wave
from array import array
from pathlib import Path

SR = 48000
HOP = SR // 50  # 20 ms analysis step
EQ_HZ, EQ_DB, EQ_Q = 2120.0, -3.5, 1.4  # about 1.5-3 kHz
PEAK_S = 4.0  # length of the "strongest section" window
XFADE_S = 1.5


# ---------------------------------------------------------------- wav helpers (16-bit stereo)
def read_wav(path: Path) -> array:
    with wave.open(str(path), "rb") as w:
        assert w.getframerate() == SR and w.getnchannels() == 2 and w.getsampwidth() == 2
        a = array("h")
        a.frombytes(w.readframes(w.getnframes()))
    return a


def write_wav(path: Path, a: array) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(a.tobytes())


def _clip16(x: float) -> int:
    return -32768 if x < -32768 else 32767 if x > 32767 else int(x)


# ---------------------------------------------------------------- analysis
def envelope(a: array) -> list[float]:
    """RMS per 20 ms hop (every 4th frame is plenty for loudness)."""
    out = []
    for i in range(0, len(a) - 2 * HOP + 1, 2 * HOP):
        c = a[i : i + 2 * HOP : 8]
        out.append(math.sqrt(sum(x * x for x in c) / len(c)))
    return out


def db(x: float) -> float:
    return 20 * math.log10(max(x, 1e-3) / 32768)


def mean_db(env: list[float], i: int, j: int) -> float:
    seg = env[max(0, i) : max(0, j)]
    return db(math.sqrt(sum(x * x for x in seg) / len(seg))) if seg else -90.0


def trim_fades(a: array) -> array:
    """Drop the store's fade-in/out: edges more than 9 dB under the clip's average."""
    env = envelope(a)
    floor = mean_db(env, 0, len(env)) - 9
    n, k = len(env), 10  # 200 ms smoothing
    i = next((i for i in range(0, n - k) if mean_db(env, i, i + k) >= floor), 0)
    j = next((j for j in range(n, k, -1) if mean_db(env, j - k, j) >= floor), n)
    return a[2 * HOP * i : 2 * HOP * j] if (j - i) > 500 else a


def strongest(env: list[float]) -> int:
    """Hop index where the strongest section starts: loud for PEAK_S, with a bonus for a sudden lift."""
    w, pre = int(PEAK_S * 50), 100
    best, at = -1e9, 0
    for i in range(0, len(env) - w, 5):
        loud = mean_db(env, i, i + w)
        lift = min(8.0, max(0.0, loud - mean_db(env, i - pre, i))) if i >= pre else 0.0
        if loud + 0.6 * lift > best:
            best, at = loud + 0.6 * lift, i
    # snap to the steepest rise close by, so the hit itself lands on the cue
    near = range(max(3, at - 25), min(len(env) - 10, at + 50))
    return max(near, key=lambda i: mean_db(env, i, i + 6) - mean_db(env, i - 3, i)) if near else at


def _onsets(env: list[float]) -> list[float]:
    return [0.0] + [max(0.0, db(b) - db(a)) for a, b in zip(env, env[1:])]


def _corr(x: list[float], y: list[float]) -> float:
    mx, my = sum(x) / len(x), sum(y) / len(y)
    num = sum((p - mx) * (q - my) for p, q in zip(x, y))
    den = math.sqrt(sum((p - mx) ** 2 for p in x) * sum((q - my) ** 2 for q in y))
    return num / den if den else 0.0


# ---------------------------------------------------------------- EQ
def vocal_pocket(a: array) -> array:
    """RBJ peaking filter, both channels."""
    A, w0 = 10 ** (EQ_DB / 40), 2 * math.pi * EQ_HZ / SR
    al, c = math.sin(w0) / (2 * EQ_Q), math.cos(w0)
    a0 = 1 + al / A
    b0, b1, b2, a1, a2 = (1 + al * A) / a0, -2 * c / a0, (1 - al * A) / a0, -2 * c / a0, (1 - al / A) / a0
    out = array("h", bytes(2 * len(a)))
    for ch in (0, 1):
        z1 = z2 = 0.0
        res = array("h", bytes(len(a)))
        for i, x in enumerate(a[ch::2]):
            y = b0 * x + z1
            z1 = b1 * x - a1 * y + z2
            z2 = b2 * x - a2 * y
            res[i] = -32768 if y < -32768 else 32767 if y > 32767 else int(y)
        out[ch::2] = res
    return out


def level(a: array, env: list[float]) -> array:
    """Bring quiet passages up to the clip's average (so a soft verse is heard under speech) and only
    halve the loud ones (so the chorus still lifts)."""
    ref, half = mean_db(env, 0, len(env)), 75
    gap = [ref - mean_db(env, i - half, i + half) for i in range(len(env))]
    gains = [10 ** (min(9.0, d if d > 0 else 0.5 * d) / 20) for d in gap] or [1.0]
    out = array("h", bytes(2 * len(a)))
    for h in range(0, (len(a) + 2 * HOP - 1) // (2 * HOP)):
        g = gains[min(h, len(gains) - 1)]
        i = h * 2 * HOP
        out[i : i + 2 * HOP] = array("h", [_clip16(x * g) for x in a[i : i + 2 * HOP]])
    return out


# ---------------------------------------------------------------- arrangement
def plan(env: list[float], total_s: float, climax_s: float) -> list[tuple[float, float]]:
    """[(start in video, start in preview)] for each clip, in seconds. The strongest section is placed at
    climax_s; whatever comes before and after is filled with the best-matching part of the preview."""
    n, xf = len(env), int(XFADE_S * 50)
    total, peak = int(total_s * 50) + 1, strongest(env)
    ons = _onsets(env)
    cue = min(max(int(climax_s * 50), 0), total)
    main_at, main_from = cue - peak, 0
    if main_at < 0:  # the climax comes sooner than the peak does: start part-way into the preview
        main_at, main_from = 0, peak - cue
    clips = [(main_at, main_from)]

    def join_score(old_pos: int, new_pos: int) -> float:
        k = min(xf * 2, n - old_pos, n - new_pos)
        if k < xf:
            return -9.0
        level = abs(mean_db(env, old_pos, old_pos + k) - mean_db(env, new_pos, new_pos + k))
        return _corr(ons[old_pos : old_pos + k], ons[new_pos : new_pos + k]) - 0.04 * level

    while clips[0][0] > 0:  # fill backwards to 0:00
        at, frm = clips[0]
        need = at + xf  # this earlier clip must run to the end of the crossfade
        if need <= n:
            s = max(range(0, n - need + 1, 2), key=lambda s: join_score(s + at, frm) + 0.02 * mean_db(env, s, s + 100))
            clips.insert(0, (0, s))
        else:  # story much longer than the preview: use a long stretch and keep going
            use = n - xf - 1
            clips.insert(0, (at - use, 0))
    while clips[-1][0] + (n - clips[-1][1]) < total:  # fill forwards to the end
        at, frm = clips[-1]
        old_end = n - xf
        new_at = at + old_end - frm
        rest = min(total - new_at, n - 1)
        s = max(range(0, max(1, n - max(rest, 3 * xf)), 2), key=lambda s: join_score(old_end, s))
        clips.append((new_at, s))
    return [(a / 50, f / 50) for a, f in clips]


def arrange(a: array, clips: list[tuple[float, float]], total_s: float) -> array:
    """Equal-power crossfades at each join."""
    total, xf = int(total_s * SR), int(XFADE_S * SR)
    out = array("h", bytes(4 * total))
    frames = len(a) // 2
    for k, (at_s, from_s) in enumerate(clips):
        at, frm = round(at_s * SR), round(from_s * SR)
        n = min(frames - frm, total - at)
        if n <= 0:
            continue
        if k == 0:
            out[2 * at : 2 * (at + n)] = a[2 * frm : 2 * (frm + n)]
            continue
        x = min(xf, n)
        for i in range(x):
            t = i / x
            g_in, g_out = math.sin(math.pi / 2 * t), math.cos(math.pi / 2 * t)
            for ch in (0, 1):
                o, s = 2 * (at + i) + ch, 2 * (frm + i) + ch
                out[o] = _clip16(out[o] * g_out + a[s] * g_in)
        out[2 * (at + x) : 2 * (at + n)] = a[2 * (frm + x) : 2 * (frm + n)]
    return out


def build(preview_wav: Path, out_wav: Path, total_s: float, climax_s: float) -> dict:
    """preview_wav: 48 kHz 16-bit stereo. Writes a `total_s` bed; returns what was done."""
    a = vocal_pocket(trim_fades(read_wav(preview_wav)))
    env = envelope(a)  # plan on the natural dynamics, before levelling
    peak = strongest(env)
    clips = plan(env, total_s, climax_s)
    a = level(a, env)
    write_wav(out_wav, arrange(a, clips, total_s))
    return {"preview_s": round(len(env) / 50, 1), "peak_at_s": round(peak / 50, 1), "climax_s": round(climax_s, 1), "joins": len(clips) - 1,
            "clips": [[round(x, 2) for x in c] for c in clips],
            "peak_lift_db": round(mean_db(env, peak, peak + 200) - mean_db(env, 0, len(env)), 1)}
