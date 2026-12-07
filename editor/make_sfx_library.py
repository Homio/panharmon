#!/usr/bin/env python3
"""阶段 7d：离线音效库合成（26 个，48kHz/16bit/stereo WAV）。

说明：CTO 验收标准要求 Freesound CC0 下载，但 Freesound API 无凭证
不可用（search/download 均需 token，实测 401），Kenney/archive.org
直链亦不可达。故本库为 numpy/scipy 程序化合成：零版权风险、可复现，
目录结构与文件接口和真实音效库一致——后续拿到 Freesound API 凭证后
把 wav 文件按同名替换进 sfx_library/ 即可，无需改任何代码。
分类：env=环境 / trans=转场 / emph=强调 / amb=氛围。
"""
import wave
from pathlib import Path

import numpy as np
from scipy import signal

SR = 48000
OUT = Path(__file__).resolve().parent / "sfx_library"


def _write(name, stereo, peak=0.7):
    """stereo: (n,2) float [-1,1] 前的原始幅度；归一到 peak 后写 wav。"""
    d = OUT / name.split("/")[0]
    d.mkdir(parents=True, exist_ok=True)
    x = np.asarray(stereo, dtype=np.float64)
    if x.ndim == 1:
        x = np.stack([x, x], axis=1)
    m = np.max(np.abs(x)) or 1.0
    x = x / m * peak
    # 10ms 首尾防咔哒
    f = int(0.010 * SR)
    env = np.ones(x.shape[0])
    env[:f] = np.linspace(0, 1, f)
    env[-f:] = np.linspace(1, 0, f)
    x *= env[:, None]
    pcm = (x * 32767).astype(np.int16)
    p = OUT / f"{name}.wav"
    with wave.open(str(p), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())
    print(f"[sfx] {name}.wav  {pcm.shape[0] / SR:.2f}s")
    return p


def t(dur):
    return np.arange(int(dur * SR)) / SR


def bp(x, lo, hi, order=4):
    """bandpass"""
    sos = signal.butter(order, [lo, hi], btype="band", fs=SR, output="sos")
    return signal.sosfiltfilt(sos, x)


def lp(x, fc, order=4):
    return signal.sosfiltfilt(
        signal.butter(order, fc, btype="low", fs=SR, output="sos"), x)


def hp(x, fc, order=4):
    return signal.sosfiltfilt(
        signal.butter(order, fc, btype="high", fs=SR, output="sos"), x)


def env_ad(n, a, d):
    """attack/decay 包络"""
    e = np.exp(-np.arange(n) / (d * SR))
    na = int(a * SR)
    if na > 0:
        ramp = np.linspace(0, 1, na)
        e[:na] *= ramp[:len(e)]
    return e


rng = np.random.default_rng(20260929)

# ================= env 环境 =================
# 雨声：白噪低通 + 随机雨滴脉冲
n = int(4 * SR)
rain = lp(rng.standard_normal(n), 4500) * 0.6
for _ in range(90):
    p = rng.integers(0, n - 800)
    rain[p:p + 400] += np.linspace(1, 0, 400) * rng.standard_normal(400) * 0.5
_write("env/rain_soft", rain * 0.8)

# 阵风：布朗噪声 + 4s 包络起伏
n = int(4.5 * SR)
wind = bp(np.cumsum(rng.standard_normal(n)), 80, 900)
e = (0.5 + 0.5 * np.sin(2 * np.pi * np.linspace(0, 1.7, n))) ** 2
_write("env/wind_gust", wind / (np.max(np.abs(wind)) / 0.6) * e)

# 鸟鸣：8 段 FM 啁啾
n = int(3 * SR)
birds = np.zeros(n)
for f0 in (2400, 3100, 2800, 3500, 2600, 3300, 2900, 3200):
    p = rng.integers(0, n - SR // 2)
    d = rng.uniform(0.12, 0.3)
    tt = np.arange(int(d * SR)) / SR
    f = f0 + 600 * np.sin(2 * np.pi * 9 * tt)
    chirp = np.sin(2 * np.pi * np.cumsum(f) / SR) * env_ad(len(tt), 0.01, d)
    birds[p:p + len(tt)] += chirp * 0.8
_write("env/birds", hp(birds, 1200))

# 水滴：1500→400Hz 快速滑音 + 尾音
d = 0.28
tt = t(d)
f = 1500 * np.exp(-tt * 8) + 380
drop = np.sin(2 * np.pi * np.cumsum(f) / SR) * np.exp(-tt * 14)
_write("env/water_drop", drop + 0.2 * np.sin(2 * np.pi * 480 * tt) *
       np.exp(-tt * 10))

# 溪流：带通噪声稳态 + 微起伏
n = int(3.5 * SR)
stream = bp(rng.standard_normal(n), 300, 5200) * \
    (0.7 + 0.3 * np.sin(2 * np.pi * 2.3 * t(3.5)) ** 2)
_write("env/stream", stream)

# 夜虫：4.2kHz 脉冲串
n = int(3 * SR)
crick = np.zeros(n)
for st in np.arange(0.1, 2.8, 0.42):
    for k in range(7):
        p = int((st + k * 0.02) * SR)
        if p + 60 < n:
            tt = np.arange(60) / SR
            crick[p:p + 60] += np.sin(2 * np.pi * 4200 * tt) * \
                np.exp(-tt * 300)
_write("env/night_crickets", crick)

# ================= trans 转场 =================
# whoosh：带通中心扫频（分段滤波近似）
def _whoosh(dur, sweep):
    n = int(dur * SR)
    x = rng.standard_normal(n)
    out = np.zeros(n)
    segs = 24
    for i in range(segs):
        a, b = i * n // segs, (i + 1) * n // segs + 1
        c = sweep(np.interp((a + b) / 2 / n, [0, 1], [0, 1]))
        out[a:min(b, n)] = bp(x[a:min(b, n)], c * 0.6, c * 1.6)[:min(b, n) - a]
    e = np.sin(np.linspace(0, np.pi, n)) ** 1.5
    return out * e

_write("trans/whoosh_soft", _whoosh(1.2, lambda u: 400 + 2000 * u))
_write("trans/whoosh_fast", _whoosh(0.55, lambda u: 600 + 3200 * u))

# 上升 riser
d = 2.4
tt = t(d)
riser = np.sin(2 * np.pi * np.cumsum(180 * 2 ** (tt / d * 3.5)) / SR)
riser += bp(rng.standard_normal(len(tt)), 800, 6000) * (tt / d) ** 2 * 1.2
_write("trans/riser_up", riser * (tt / d) ** 1.3)

# 下滑 sweep
d = 1.4
tt = t(d)
sw = np.sin(2 * np.pi * np.cumsum(1900 * 2 ** (-tt / d * 3.6)) / SR)
_write("trans/sweep_down", sw * np.exp(-tt * 0.8))

# 磁带停：音高下滑 + 抖动
d = 1.1
tt = t(d)
f = 440 * np.exp(-tt * 3) + 60
tape = np.sin(2 * np.pi * np.cumsum(f * (1 + 0.02 * np.sin(2 * np.pi * 13 * tt))) / SR)
_write("trans/tape_stop", tape * np.exp(-tt * 2.2))

# 翻页：高通噪声脉冲 + 噼啪
d = 0.6
tt = t(d)
pg = hp(rng.standard_normal(len(tt)), 2500) * np.exp(-tt * 12)
for _ in range(14):
    p = rng.integers(0, len(tt) - 200)
    pg[p:p + 120] += rng.standard_normal(120) * 0.7
_write("trans/page_turn", pg)

# ================= emph 强调 =================
# ding（1568Hz + 泛音）
d = 1.2
tt = t(d)
ding = (np.sin(2 * np.pi * 1568 * tt) +
        0.4 * np.sin(2 * np.pi * 3136 * tt) +
        0.15 * np.sin(2 * np.pi * 4704 * tt)) * np.exp(-tt * 4)
_write("emph/ding", ding)

# chime（三音阶错落）
d = 1.6
tt = t(d)
chime = np.zeros(len(tt))
for i, f in enumerate((523.25, 659.25, 783.99)):
    p = int(i * 0.09 * SR)
    seg = (np.sin(2 * np.pi * f * tt[:len(tt) - p]) +
           0.3 * np.sin(2 * np.pi * f * 2.76 * tt[:len(tt) - p])) * \
        np.exp(-tt[:len(tt) - p] * 3.2)
    chime[p:] += seg
_write("emph/chime", chime)

# pop
d = 0.16
tt = t(d)
f = 300 * np.exp(-tt * 18) + 90
pop = np.sin(2 * np.pi * np.cumsum(f) / SR) * np.exp(-tt * 22)
pop[:80] += rng.standard_normal(80) * 0.3
_write("emph/pop", pop)

# click
d = 0.06
tt = t(d)
click = hp(rng.standard_normal(len(tt)), 3000) * np.exp(-tt * 90)
click += np.sin(2 * np.pi * 1000 * tt) * np.exp(-tt * 120) * 0.8
_write("emph/click", click)

# sparkle（高频碎闪）
n = int(1.8 * SR)
sp = np.zeros(n)
for _ in range(26):
    p = rng.integers(0, n - 2000)
    f = rng.uniform(1800, 6200)
    dd = rng.uniform(0.03, 0.1)
    tt = np.arange(int(dd * SR)) / SR
    sp[p:p + len(tt)] += np.sin(2 * np.pi * f * tt) * np.exp(-tt * 40) * \
        rng.uniform(0.4, 1)
_write("emph/sparkle", sp)

# boom_soft（55Hz 下潜）
d = 1.3
tt = t(d)
f = 90 * np.exp(-tt * 2.5) + 48
boom = np.sin(2 * np.pi * np.cumsum(f) / SR) * np.exp(-tt * 2.0)
boom += lp(rng.standard_normal(len(tt)), 300) * np.exp(-tt * 18) * 0.6
_write("emph/boom_soft", boom)

# punch
d = 0.3
tt = t(d)
f = 130 * np.exp(-tt * 14) + 55
punch = np.sin(2 * np.pi * np.cumsum(f) / SR) * np.exp(-tt * 9)
punch += bp(rng.standard_normal(len(tt)), 150, 2500) * np.exp(-tt * 40) * 0.7
_write("emph/punch", punch)

# bell_temple（非谐分音）
d = 2.2
tt = t(d)
bell = sum(a * np.sin(2 * np.pi * fr * tt) * np.exp(-tt * dk)
           for fr, a, dk in ((523, 1.0, 1.8), (1244, 0.5, 1.2),
                             (2210, 0.25, 0.8), (3310, 0.12, 0.5)))
_write("emph/bell_temple", bell)

# ================= amb 氛围 =================
# pad_warm
d = 4.5
tt = t(d)
pad = sum(np.sin(2 * np.pi * f * tt + ph)
          for f, ph in ((220, 0), (277.2, 1.1), (329.6, 2.3), (440, 0.5)))
pad *= 0.5 + 0.5 * np.sin(2 * np.pi * 0.35 * tt) ** 2
_write("amb/pad_warm", lp(pad, 4000))

# drone_dark
d = 5
tt = t(d)
drone = (np.sin(2 * np.pi * 55 * tt) + np.sin(2 * np.pi * 58.3 * tt) +
         0.4 * np.sin(2 * np.pi * 110 * tt))
drone += lp(rng.standard_normal(len(tt)), 400) * 0.5
_write("amb/drone_dark", drone * (0.6 + 0.4 * np.sin(2 * np.pi * 0.15 * tt)))

# shimmer
d = 4
tt = t(d)
shim = sum(np.sin(2 * np.pi * f * tt + rng.uniform(0, 6)) *
           (0.5 + 0.5 * np.sin(2 * np.pi * rng.uniform(0.2, 0.8) * tt))
           for f in (1568, 2093, 2637, 3136))
_write("amb/shimmer", shim * 0.6)

# pulse_soft（90bpm）
d = 4
tt = t(d)
pulse = np.zeros(len(tt))
for st in np.arange(0, 3.8, 60 / 90):
    p = int(st * SR)
    seg_t = np.arange(min(int(0.5 * SR), len(tt) - p)) / SR
    pulse[p:p + len(seg_t)] += np.sin(2 * np.pi * 110 * seg_t) * \
        np.exp(-seg_t * 7) * (1 - np.exp(-seg_t * 60))
_write("amb/pulse_soft", lp(pulse, 1200))

# hum_low
d = 3
tt = t(d)
hum = np.sin(2 * np.pi * 50 * tt) + 0.5 * np.sin(2 * np.pi * 100 * tt)
_write("amb/hum_low", hum * 0.8)

# vinyl_crackle
n = int(3.5 * SR)
vinyl = lp(rng.standard_normal(n), 6000) * 0.12
for _ in range(220):
    p = rng.integers(0, n - 40)
    k = int(rng.integers(3, 30))
    vinyl[p:p + k] += rng.standard_normal(k) * rng.uniform(0.2, 0.9)
_write("amb/vinyl_crackle", vinyl)

total = len(list(OUT.rglob("*.wav")))
print(f"\nSFX_LIBRARY_DONE total={total}")
