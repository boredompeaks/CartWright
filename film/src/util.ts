import * as THREE from 'three';

export const clamp = (x: number, a = 0, b = 1) => Math.min(b, Math.max(a, x));
export const lerp = (a: number, b: number, k: number) => a + (b - a) * k;
/** 0..1 linear progress of t between a and b */
export const prog = (t: number, a: number, b: number) => clamp((t - a) / (b - a));
export const smooth = (x: number) => x * x * (3 - 2 * x);
export const smoother = (x: number) => x * x * x * (x * (6 * x - 15) + 10);
export const S = (t: number, a: number, b: number) => smoother(prog(t, a, b));
export const outExpo = (x: number) => (x >= 1 ? 1 : 1 - Math.pow(2, -10 * x));
export const inCubic = (x: number) => x * x * x;
export const outCubic = (x: number) => 1 - Math.pow(1 - x, 3);
export const outBack = (x: number, s = 1.4) => 1 + (s + 1) * Math.pow(x - 1, 3) + s * Math.pow(x - 1, 2);

export const rng = (seed: number) => () => {
  seed = (seed + 0x6d2b79f5) | 0;
  let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
  t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
  return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
};

/** Shape-preserving cubic through [time, value] keys: never overshoots a key. */
export const pchip = (xs: number[], ys: number[]) => {
  const n = xs.length;
  const h: number[] = [], d: number[] = [], m: number[] = new Array(n).fill(0);
  for (let i = 0; i < n - 1; i++) {
    h[i] = xs[i + 1] - xs[i];
    d[i] = (ys[i + 1] - ys[i]) / h[i];
  }
  for (let i = 1; i < n - 1; i++) {
    if (d[i - 1] * d[i] > 0) {
      const w1 = 2 * h[i] + h[i - 1], w2 = h[i] + 2 * h[i - 1];
      m[i] = (w1 + w2) / (w1 / d[i - 1] + w2 / d[i]);
    }
  }
  return (x: number) => {
    if (x <= xs[0]) return ys[0];
    if (x >= xs[n - 1]) return ys[n - 1];
    let i = 0;
    while (x > xs[i + 1]) i++;
    const s = (x - xs[i]) / h[i], s2 = s * s, s3 = s2 * s;
    return (2 * s3 - 3 * s2 + 1) * ys[i] + (s3 - 2 * s2 + s) * h[i] * m[i]
      + (-2 * s3 + 3 * s2) * ys[i + 1] + (s3 - s2) * h[i] * m[i + 1];
  };
};

/** Smooth keyed scalar: kf(t, [t0,v0, t1,v1, ...]) eases between every pair. */
export const kf = (t: number, k: number[]) => {
  const n = k.length;
  if (t <= k[0]) return k[1];
  for (let i = 0; i < n - 2; i += 2) {
    if (t < k[i + 2]) return lerp(k[i + 1], k[i + 3], smooth((t - k[i]) / (k[i + 2] - k[i])));
  }
  return k[n - 1];
};

export const noise1 = (x: number, seed: number) => {
  const f = (i: number) => {
    const s = Math.sin(i * 127.1 + seed * 311.7) * 43758.5453;
    return (s - Math.floor(s)) * 2 - 1;
  };
  const i = Math.floor(x);
  return lerp(f(i), f(i + 1), smooth(x - i));
};

export const V = (x: number, y: number, z: number) => new THREE.Vector3(x, y, z);
