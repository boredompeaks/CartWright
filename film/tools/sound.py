"""Synthesises public/soundtrack.wav from src/events.json. No samples: every sound is generated here."""
import json, pathlib, wave
import numpy as np

ROOT = pathlib.Path(__file__).resolve().parent.parent
E = json.loads((ROOT / "src/events.json").read_text())
SR = 44100


def film(t):
    """Scene time to film time: the same holds as src/time.ts."""
    t = np.asarray(t, float); y = t.copy()
    for a, b, extra in E["holds"]: x = np.clip((t - a) / (b - a), 0, 1); y = y + extra * x ** 3 * (x * (6 * x - 15) + 10)
    return y


N = int(round(float(film(E["duration"])) * 30) / 30 * SR)
mix = np.zeros((N, 2)); send = np.zeros((N, 2))
rs = np.random.default_rng(7)
T = lambda d: np.arange(int(d * SR)) / SR
db = lambda x: 10 ** (x / 20)


def band(x, lo, hi):
    f = np.fft.rfftfreq(len(x), 1 / SR); X = np.fft.rfft(x)
    g = 1 / (1 + (lo / np.maximum(f, 1)) ** 4) / (1 + (f / hi) ** 4)
    return np.fft.irfft(X * g, len(x))


def noise(d, lo=20, hi=18000):
    x = band(rs.standard_normal(int(d * SR)), lo, hi); return x / (np.abs(x).max() + 1e-9)


def put(x, at, gain=0.0, pan=0.0, rev=0.25, raw=False):
    i = int((at if raw else float(film(at))) * SR)
    if i < 0: x = x[-i:]; i = 0
    x = x[: max(0, N - i)] * db(gain)
    st = np.stack([x * np.cos((pan + 1) * np.pi / 4), x * np.sin((pan + 1) * np.pi / 4)], 1) * 1.2
    mix[i:i + len(x)] += st; send[i:i + len(x)] += st * rev


def boom(d=1.2, f0=110, f1=34, k=6):
    t = T(d); f = f1 + (f0 - f1) * np.exp(-t * 18)
    return .5 * np.tanh(2.6 * np.sin(2 * np.pi * np.cumsum(f) / SR) * np.exp(-t * k))


def clang(base, d=1.6, k=3.0, ratios=(1, 1.51, 2.27, 2.76, 3.9, 5.4, 7.1, 9.3)):
    t = T(d); y = sum(np.sin(2 * np.pi * base * r * t + rs.random() * 6) * np.exp(-t * k * (1 + i * 0.55)) / (1 + i * 0.45) for i, r in enumerate(ratios))
    return y / np.abs(y).max()


def click(d=0.05, lo=1500, hi=9000): return noise(d, lo, hi) * np.exp(-T(d) * 90)
def thud(d=0.4, lo=40, hi=500): return noise(d, lo, hi) * np.exp(-T(d) * 14)


def whoosh(d, peak=0.6, lo=200, hi=5000):
    t = T(d); a = noise(d, lo, hi * 0.35); b = noise(d, lo * 3, hi); x = t / d
    env = np.where(x < peak, (x / peak) ** 2.4, np.maximum(0, 1 - (x - peak) / (1 - peak)) ** 1.8)
    return (a * (1 - env) + b * env) * env


# --- bed: low drone that shifts under each act, with a slow pulse
grid = np.linspace(0, E["duration"], 20000); t = np.interp(np.arange(N) / SR, film(grid), grid)  # scene time per sample
notes = [(0, 36.7), (5.6, 41.2), (13.4, 36.7), (21.8, 32.7), (28.8, 41.2), (35.0, 36.7), (48.35, 30.9), (57.0, 36.7)]
f = np.interp(t, *zip(*[(a, n) for i, (s, n) in enumerate(notes) for a in (s, (notes[i + 1][0] - 0.4) if i + 1 < len(notes) else E["duration"])]))
ph = 2 * np.pi * np.cumsum(f) / SR
drone = np.sin(ph) * .6 + np.sin(ph * 2.003 + .4) * .32 + np.sin(ph * 3.01) * .13 + np.sin(ph * 4.02 + 1) * .07 * (1 + np.sin(t * .9))
air = band(rs.standard_normal(N), 180, 900); air /= np.abs(air).max()
lev = np.interp(t, [0, .5, 3, 5, 13, 14.4, 21.4, 22.4, 28, 28.8, 30.5, 30.62, 30.94, 31.3, 35, 48.3, 50, 56.05, 56.2, 56.68, 56.9, 59, 65.2, 67.9], [0, .3, .5, .7, .7, .4, .6, .8, .45, .8, .9, .04, .04, .7, .5, .6, .8, .9, .05, .05, .9, .7, .5, 0])
for c in range(2): mix[:, c] += drone * lev * .17 + np.roll(air, c * 3000) * lev * .05
def pulse(a, b, bpm, g, acc=0):
    a, b = float(film(a)), float(film(b)); s = a
    while s < b:
        put(boom(.25, 70, 42, 16), s, g + acc * (s - a) / (b - a), rev=.1, raw=True); put(click(.03, 5000, 12000), s + 30 / bpm, g - 12, rs.uniform(-.4, .4), .2, raw=True); s += 60 / bpm
pulse(6.2, 12.0, 116, -13); pulse(23.7, 27.2, 116, -15); pulse(28.8, 30.45, 174, -11, 5); pulse(37.0, 47.2, 104, -17); pulse(50.8, 55.9, 116, -14, 3)

# --- 1 roast / 2 stack / 3 mark
for k, g, p in (("own", -7, -.4), ("your", -13, .5), ("store", -7, .2), ("still", -13, -.3)):
    put(whoosh(.6, .85), E[k] - .52, g - 5, p); put(thud(.4, 40, 700), E[k], g, p); put(boom(.5, 120, 50, 10), E[k], g - 3)
put(whoosh(.8, .9), E["rent"] - .74, -8); put(boom(1.8, 120, 30, 3), E["rent"], -1, rev=.5); put(clang(95, 1.4), E["rent"], -15); put(noise(1.2, 60, 900) * np.exp(-T(1.2) * 4), E["rent"], -13)
put(whoosh(1.7, .8, 120, 6000), E["dotPass"] - 1.36, -5); put(boom(1, 80, 30, 4), E["dotPass"], -6, rev=.5)
for k, p in (("plugins", -.4), ("prayers", .45), ("sheet", -.3)):
    put(whoosh(.55, .85), E[k] - .47, -12, p); put(clang(210, .7, 7), E[k], -19, p); put(boom(.5, 100, 45, 9), E[k], -8, p)
put(whoosh(.5, .8), E["logoSmash"] - .42, -8)
for i in range(22): put(clang(500 + rs.random() * 900, .4, 12), E["logoSmash"] + rs.random() ** 1.6 * .9, -25 - rs.random() * 6, rs.uniform(-.8, .8), .4)
put(boom(.8, 110, 40, 6), E["logoSmash"], -6)
for i in range(9): put(clang(150 + 22 * i, .7, 6), 10.15 + i * .145, -17, np.sin(i * 2) * .6, .4); put(click(.05, 900, 6000), 10.15 + i * .145, -12)
put(boom(1.4, 90, 34, 3.4), E["logoLock"], -6, rev=.5); put(whoosh(1.9, .72, 100, 6500), E["hubPass"] - 1.37, -4); put(boom(1.2, 70, 28, 3), E["hubPass"], -5, rev=.5)

# --- 4 developer
s = E["typeStart"]
while s < E["enter"] - .35: put(click(.04, 1200, 6500), s, -17 - rs.random() * 5, .15, .12); put(thud(.05, 150, 900), s, -21, .15, .1); s += .045 + rs.random() * .055
put(click(.07, 500, 5000), E["enter"], -5, .1, .2); put(thud(.25, 60, 600), E["enter"], -5, .1); put(whoosh(1.5, .5, 120, 1800), E["enter"], -17)
for i in range(12): put(np.sin(2 * np.pi * (1300 + 60 * (i % 3)) * T(.035)) * np.exp(-T(.035) * 90), E["termStart"] + (i / 11) ** .85 * (E["url"] - .35 - E["termStart"]), -23, .2, .2)
for j, fr in enumerate((659, 988)): put(np.sin(2 * np.pi * fr * T(.8)) * np.exp(-T(.8) * 6), E["url"] + j * .09, -19, .1, .5)
put(whoosh(1.7, .8, 90, 7000), E["urlPass"] - 1.36, -2); put(boom(2.6, 75, 25, 1.7), E["urlPass"], -3, rev=.7); put(noise(3, 60, 500) * np.exp(-T(3) * 1.5), E["urlPass"], -16, rev=.6)

# --- 5 database / 6 race
put(whoosh(1.0, .8), E["whip"] - .02, -5, -.4); put(boom(.8, 100, 38, 6), 24.62, -5, rev=.4); put(clang(130, 1, 5), 24.62, -18)
put(whoosh(.9, .5, 100, 2200), 25.35, -17, .2); put(whoosh(.9, .5, 100, 2200), 26.4, -17); put(np.sin(2 * np.pi * 440 * T(1.2)) * np.exp(-T(1.2) * 4) * .7, E["stockFocus"], -19, rev=.6)
put(thud(.4, 40, 800), E["raceWord"], -7, -.4); put(clang(120, 1, 5), E["raceWord"] + .2, -12, .2); put(boom(.9, 120, 38, 5), E["raceWord"] + .2, -4)
s = E["raceGo"] + .1
while s < E["grab"]:
    u = (s - E["raceGo"]) / 2; put(thud(.12, 90, 1400), s, -11, -.7 * (1 - u), .2); put(thud(.12, 90, 1100), s + .06, -13, .7 * (1 - u), .2); s += .155
# near-silence, then the wall gives
put(boom(1.2, 130, 32, 4), E["burst"], -1, rev=.4); put(noise(1.1, 200, 7000) * np.exp(-T(1.1) * 5), E["burst"], -7)
for i in range(26): put(thud(.09, 200, 3500), E["burst"] + .15 + rs.random() ** 1.3 * 1.3, -17 - rs.random() * 8, rs.uniform(-.8, .8), .3)
put(boom(2, 140, 28, 2.6), E["lockShut"], 1, rev=.5); put(clang(172, 2.6, 2.0), E["lockShut"], -4, rev=.6); put(click(.08, 800, 9000), E["lockShut"], -2); put(clang(640, .5, 9), E["lockShut"] + .03, -13)
put(clang(260, 1.2, 4), E["bonk"], -8, .3, .5); put(thud(.3, 60, 900), E["bonk"], -4, .3); put(thud(.4, 40, 500), E["bonk"] + .62, -7, .6)
tt = T(1.0); put(np.sin(2 * np.pi * np.cumsum(330 + 550 * (tt ** 1.5)) / SR) * np.sin(np.pi * tt) ** 1.5 * .6, E["morph"], -17, rev=.7)
for j, fr in enumerate((1318, 1976, 2637)): put(np.sin(2 * np.pi * fr * T(1.2)) * np.exp(-T(1.2) * 5), E["catch"] + j * .03, -22, -.2, .6)
for i in range(7): put(thud(.1, 90, 900), 33.6 + i * .24, -17, -.3 - i * .06)
put(whoosh(1.2, .68, 120, 6000), E["whip2"] - .1, -4, .4); put(boom(.8, 100, 36, 6), 36.12, -6, rev=.4)

# --- 7 refund
for a, b in ((37.1, 39.0), (40.4, 42.1), (45.9, 47.3)):
    s = a
    while s < b: put(thud(.1, 90, 1000), s, -15, np.interp(s, [37, 39, 42, 46, 47.3], [-.6, 0, .5, .5, 0]), .25); s += .28
for i in range(6): put(click(.05, 400, 4000), 39.22 + i * .06, -17)
put(clang(230, .8, 6), E["plateOut"], -13, rev=.4); put(noise(.5, 500, 5000) * np.sin(np.pi * T(.5) / .5), E["plateOut"], -21)
def buzz(g):
    x = T(.42); y = np.sign(np.sin(2 * np.pi * 98 * x)) * .5 + np.sign(np.sin(2 * np.pi * 104 * x)) * .5; return band(y, 60, 2200) * np.minimum(1, (.42 - x) * 30) * db(g)
for k, g in (("tap1", 0), ("tap2", 3)):
    put(clang(310, .5, 9), E[k], -12, .45); put(thud(.2, 60, 900), E[k], -5, .45); put(buzz(g), E[k] + .05, -13, .45, .4); put(boom(1, 100, 32, 5), E[k] + .04, -6 + g, .2, .4)
put(clang(310, .5, 9), E["tap3"], -12, .45); put(thud(.2, 60, 900), E["tap3"], -7, .45)
for j, fr in enumerate((523, 659, 784, 1047)): put((np.sin(2 * np.pi * fr * T(1.4)) + .25 * np.sin(4 * np.pi * fr * T(1.4))) * np.exp(-T(1.4) * 4), E["tap3"] + .06 + j * .07, -17, .4, .6)
for i in range(8): put(click(.04, 1500, 7000), E["write"] + .06 + i * .065, -14, .35)
put(clang(196, 1.4, 4), E["snap"], -7, rev=.5); put(boom(.8, 120, 42, 6), E["snap"], -3); put(click(.06), E["snap"], -5)

# --- 8 trapdoor / 9 anvil
put(clang(88, 1.2, 4), E["trap"], -6, rev=.5); put(thud(.5, 40, 1200), E["trap"], -2); fall = E["land"] - E["trap"]
put(whoosh(fall, .92, 90, 3600), E["trap"], -4); put(boom(1.6, 90, 28, 3), E["land"], -2, rev=.6); put(clang(140, .9, 5), E["land"] + .05, -12)
x = T(1.3); put(np.sin(2 * np.pi * np.cumsum(50 + 46 * x) / SR) * np.minimum(1, x * 4) * np.minimum(1, (1.3 - x) * 5), 50.0, -13, rev=.4)
for i, k in enumerate(("hit1", "hit2", "hit3", "hit4")):
    big = i == 3; g = i * 1.6 + (3 if big else 0)
    put(whoosh(.34, .92, 100, 3000), E[k] - .32, -12); put(boom(3.4 if big else 1.8, 150, 24 if big else 31, 1.3 if big else 2.8), E[k], -3 + g, rev=.7)
    put(clang(205 - i * 14, 3.2, 1.6), E[k], -8 + g * .6, rev=.7); put(click(.1, 600, 10000), E[k], -4 + g * .5); put(noise(2.2, 1800, 11000) * np.exp(-T(2.2) * (2 if big else 4.5)), E[k], -17 + g)
    if i < 3: put(clang(150, .6, 7), (50.0 if i == 0 else E[("hit1", "hit2")[i - 1]] + .42) + .4, -16)
put(noise(3.4, 40, 700) * np.exp(-T(3.4) * 1.1), E["hit4"], -5, rev=.6); put(whoosh(1.6, .5, 90, 4200), 56.95, -8)

# --- 10 outro
for i in range(9): put(clang(150 + 20 * i, .8, 6), 58.6 + i * .11, -19, np.sin(i * 2) * .6, .5)
put(boom(2.4, 90, 32, 2), E["outroLock"], -4, rev=.6); put(clang(147, 3, 1.4, (1, 1.5, 2, 3, 4)), E["outroLock"], -15, rev=.8)
for j, fr in enumerate((73.4, 110, 146.8, 220, 293.7, 370)):
    x = T(4.4); put(np.sin(2 * np.pi * fr * x + j) * np.minimum(1, x * 1.6) * np.minimum(1, (4.4 - x) / 2.2), 59.5, -21 - j * 1.2, (-1) ** j * .4, .6)

# the plain lines: what it is, sold once, the test, the link
for at, g in ((11.0, -13), (11.2, -16), (33.0, -14), (33.4, -9), (50.5, -13), (E["free"] + .1, -13)): put(whoosh(.4, .85), at - .3, g - 6); put(thud(.35, 40, 700), at + .1, g); put(boom(.5, 100, 45, 9), at + .1, g)
put(whoosh(.6, .85), E["card"] - .1, -12); put(boom(1.8, 100, 34, 3), E["card"] + .45, -6, rev=.6); put(clang(220, 2.4, 1.8, (1, 1.5, 2, 3)), E["card"] + .45, -19, rev=.8)
for j, fr in enumerate((73.4, 146.8, 220, 293.7, 440)):
    x = T(4.4); put(np.sin(2 * np.pi * fr * x + j) * np.minimum(1, x * 3) * np.minimum(1, (4.4 - x) / 2.6), E["card"] + .3, -21 - j * 1.2, (-1) ** j * .4, .6)

# --- one room for everything: convolution reverb, then a soft limiter
L = int(2.6 * SR); it = np.arange(L) / SR
wet = np.zeros_like(send); M = 1 << int(np.ceil(np.log2(N + L)))
for c in range(2):
    ir = band(rs.standard_normal(L), 120, 5200) * np.exp(-it * 2.7); ir /= np.sqrt((ir ** 2).sum())
    wet[:, c] = np.fft.irfft(np.fft.rfft(send[:, c], M) * np.fft.rfft(ir, M), M)[:N]
y = mix + wet * .55; y = np.stack([band(y[:, c], 30, 17000) for c in range(2)], 1)
y /= np.percentile(np.abs(y), 99.3); y = np.tanh(y * 1.05) * .76  # headroom: AAC overshoots on the hits
y[-int(.5 * SR):] *= np.linspace(1, 0, int(.5 * SR))[:, None]
with wave.open(str(ROOT / "public/soundtrack.wav"), "wb") as w:
    w.setnchannels(2); w.setsampwidth(2); w.setframerate(SR); w.writeframes((np.clip(y, -1, 1) * 32767).astype("<i2").tobytes())
print("ok", y.shape, "peak", np.abs(y).max().round(3))
