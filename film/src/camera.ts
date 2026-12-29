import * as THREE from 'three';
import E from './events.json';
import {ANVIL, FLOOR, GX, HX, LEDGE, OUT, PIT, W, winnerX, workerX, XS} from './setB';
import {DEV, LOGO_Z} from './setA';
import {clamp, noise1, pchip, prog, smooth, V} from './util';

type K = {t: number; f?: 'A' | 'D' | 'B'; p: number[]; l: number[]; fov?: number; roll?: number; foc?: number; ap?: number};

export const makeCamera = (roast: {cx: number; cy: number}, portal: THREE.Vector3) => {
  /** Set B is the same world turned a quarter-turn: its -Z is world +X, starting at the URL's "o". */
  const toW = (f: string | undefined, a: number[]) => f === 'B' ? V(portal.x - a[2], portal.y + a[1], portal.z + a[0]) : f === 'D' ? V(a[0], a[1], a[2]).add(DEV) : V(a[0], a[1], a[2]);
  const B = 'B' as const, D = 'D' as const, {cx, cy} = roast, dir = V(-1, 0.02, 0.03).normalize();
  const zs = E.urlPass, d0 = 2.55;
  const keys: K[] = [
    {t: 0, p: [cx, cy, 14.6], l: [cx, cy, 0], fov: 36, foc: 14.6, ap: 6},
    {t: 3.0, p: [cx, cy, 13.7], l: [cx, cy, 0], fov: 36, foc: 13.7, ap: 5},
    {t: 4.2, p: [cx, cy, 13.0], l: [cx, cy, 0], fov: 36, foc: 13, ap: 5},
    {t: 4.75, p: [cx * 0.55, cy * 0.55, 10.4], l: [cx * 0.3, cy * 0.3, 0], fov: 38, roll: 0.02, foc: 10, ap: 8},
    {t: 5.3, p: [0.02, 0.02, 3.2], l: [0, 0, -4], fov: 46, roll: 0.05, foc: 3, ap: 8},
    {t: E.dotPass, p: [0, 0, 0.3], l: [0, 0, -10], fov: 58, roll: 0.1, foc: 6, ap: 3},
    {t: 6.1, p: [0, 0, -11], l: [0, 0, -26], fov: 50, foc: 14, ap: 4},
    {t: 6.6, p: [0.3, 0.2, -15.6], l: [-0.9, 0.6, -27], fov: 42, roll: -0.03, foc: 10.6, ap: 7},
    {t: 7.05, p: [0.7, 0.3, -18.8], l: [0.2, 0.6, -34], fov: 42, roll: -0.02, foc: 12, ap: 7},
    {t: 7.65, p: [0.0, 0.3, -25.4], l: [0.0, 0.7, -37], fov: 42, roll: 0.03, foc: 10.4, ap: 7},
    {t: 8.05, p: [-0.5, 0.3, -29.2], l: [0.2, 0.7, -46], fov: 42, roll: 0.02, foc: 12, ap: 7},
    {t: 8.75, p: [-0.2, 0.2, -36.6], l: [-0.2, 0.6, -48], fov: 42, foc: 11, ap: 6},
    {t: 9.5, p: [0.1, 0.1, -38.2], l: [0, 0.3, -48], fov: 42, foc: 12, ap: 6},
    {t: 10.5, p: [1.7, -0.3, -37.4], l: [0.1, -0.9, LOGO_Z], fov: 38, foc: 16.6, ap: 6},
    {t: 11.8, p: [1.0, -0.8, -36.4], l: [0, -1.55, LOGO_Z], fov: 38, foc: 17, ap: 6},
    {t: 12.35, p: [0.6, -0.3, -38.4], l: [0, -0.35, LOGO_Z], fov: 39, foc: 15.6, ap: 6},
    {t: 13.0, p: [0.03, 0, -48.5], l: [0, 0, LOGO_Z - 4], fov: 48, roll: 0.08, foc: 5.5, ap: 9},
    {t: E.hubPass, p: [0, 0, LOGO_Z + 0.2], l: [0, 0, LOGO_Z - 14], fov: 60, roll: 0.16, foc: 8, ap: 2},
    {t: 14.15, p: [0, 0.03, -74.5], l: [0, 0, -90], fov: 48, foc: 11.6, ap: 5},
    {t: 14.75, f: D, p: [0.5, 1.4, 5.5], l: [0.32, 1.16, 0], fov: 38, foc: 5.4, ap: 3.5},
    {t: 15.7, f: D, p: [0.52, 1.36, 4.35], l: [0.34, 1.16, 0], fov: 36, foc: 4.2, ap: 3.5},
    {t: 16.65, f: D, p: [0.5, 1.33, 3.85], l: [0.36, 1.14, 0], fov: 35, foc: 3.8, ap: 3.5},
    {t: 17.2, f: D, p: [-0.75, 1.5, 3.1], l: [0.45, 1.24, 0], fov: 36, roll: -0.03, foc: 3.3, ap: 8},
    {t: 17.85, f: D, p: [-1.6, 2.05, 1.65], l: [0.9, 1.4, 0.0], fov: 37, foc: 3.0, ap: 9},
    {t: 18.5, f: D, p: [-1.5, 2.3, 1.0], l: [1.1, 1.46, -0.08], fov: 37, foc: 2.95, ap: 9},
    {t: 20.05, f: D, p: [-0.95, 2.2, 1.12], l: [1.15, 1.4, -0.12], fov: 36, foc: 2.5, ap: 9},
  ];
  const zoom0 = V(-0.62, 2.06, 1.32).add(DEV);
  const push = (...k: K[]) => keys.push(...k);
  keys.push({t: 20.45, p: zoom0.toArray(), l: portal.toArray(), fov: 36, foc: 2.5, ap: 8});
  const keysB: K[] = [
    {t: zs, f: B, p: [0, 0, -0.004], l: [0, 0.3, -30], fov: 40, foc: 40, ap: 0},
    {t: 22.15, f: B, p: [0, 0.2, -1.2], l: [0, 1.0, W], fov: 44, foc: 22, ap: 9},
    {t: 22.8, f: B, p: [0.8, 1.6, -7.5], l: [-1, 3.4, W], fov: 44, foc: 30, ap: 9},
    {t: 23.6, f: B, p: [0.2, 3.6, -12], l: [-5, 6.0, W], fov: 42, roll: 0.02, foc: 38, ap: 8},
    {t: 24.1, f: B, p: [-16, 14, -34], l: [-27, 19, W], fov: 44, roll: -0.09, foc: 28, ap: 6},
    {t: 24.6, f: B, p: [-33.4, 23.8, W + 8.2], l: [-34.2, 23.7, W], fov: 38, foc: 7.9, ap: 12},
    {t: 25.25, f: B, p: [-33.2, 23.7, W + 7.6], l: [-34.0, 23.6, W], fov: 38, foc: 7.3, ap: 12},
    {t: 25.9, f: B, p: [-28.2, 21.2, W + 9.4], l: [-28.4, 21.0, W], fov: 38, roll: 0.02, foc: 9.1, ap: 9},
    {t: 26.45, f: B, p: [-23.9, 20.2, W + 8.6], l: [-23.8, 19.7, W], fov: 38, foc: 8.3, ap: 9},
    {t: 27.25, f: B, p: [XS, 10.7, W + 6.6], l: [XS, 10.0, W], fov: 36, foc: 6.2, ap: 13},
    {t: 27.75, f: B, p: [XS, 10.1, W + 6.3], l: [XS, 10.0, W], fov: 36, foc: 5.9, ap: 14},
    {t: 28.6, f: B, p: [XS + 0.2, 9.5, W + 15.4], l: [XS, 10.6, W], fov: 40, foc: 14, ap: 7},
    {t: 29.6, f: B, p: [XS + 0.1, 9.4, W + 14.2], l: [XS, 10.7, W], fov: 39, foc: 12.6, ap: 7},
    {t: E.grab, f: B, p: [XS - 0.3, 9.6, W + 10.4], l: [XS, 10.45, W], fov: 39, foc: 9.2, ap: 9},
    {t: 31.4, f: B, p: [XS - 0.1, 9.7, W + 10.3], l: [XS + 0.1, 10.2, W], fov: 38, foc: 9.2, ap: 9},
    {t: 32.3, f: B, p: [XS + 0.8, 9.9, W + 10.2], l: [XS + 0.75, 10.1, W + 1], fov: 38, foc: 8.8, ap: 9},
    {t: 33.1, f: B, p: [XS - 0.5, 10.1, W + 9.0], l: [XS - 1.3, 10.25, W + 1.5], fov: 38, foc: 7, ap: 10},
    {t: 34.1, f: B, p: [winnerX(34.1) + 0.6, 10.1, W + 8.9], l: [winnerX(34.1) - 0.6, 10.25, W + 1.6], fov: 38, foc: 6.4, ap: 10},
    {t: 34.85, f: B, p: [winnerX(34.85) + 1.0, 10.1, W + 9.1], l: [winnerX(34.85) + 0.0, 10.1, W + 1.6], fov: 39, foc: 7, ap: 10},
    {t: 35.45, f: B, p: [-4, 2.0, W + 27], l: [6, -4.5, W], fov: 48, roll: 0.1, foc: 22, ap: 6},
    {t: 36.1, f: B, p: [26.4, -10.3, W + 9.0], l: [26.9, -10.3, W], fov: 38, foc: 8.8, ap: 12},
    {t: 36.8, f: B, p: [26.9, -10.7, W + 8.6], l: [26.9, -10.9, W], fov: 38, foc: 8.4, ap: 12},
    {t: 37.7, f: B, p: [26.0, -13.3, W + 9.8], l: [25.0, -13.5, W], fov: 38, foc: 8.6, ap: 9},
  ];
  // the worker leads, the camera only keeps them centred
  const fol = (t: number, dz: number, y: number, ly: number, lead: number): K => { const x = workerX(t - 0.12), st = smooth(prog(t, 38.9, 39.4)) * (1 - smooth(prog(t, 40.2, 40.8))) + smooth(prog(t, 46.8, 47.3)); return {t, f: B, p: [26.5 + (x - 28) * 0.62 + 0.4 + st * 2.6, y, W + dz], l: [x + lead, ly, W + 0.8], fov: 38, foc: dz - 1.2, ap: 9}; };
  for (let t = 38.5; t <= 47.3; t += 0.4) { const gt = smooth(prog(t, 41.2, 42.2)) * (1 - smooth(prog(t, 45.6, 46.6))); keysB.push(fol(t, 8.8 + gt * 1.3, -13.7 + gt * 0.5, -14.2 + gt * 1.35, 0.55 + gt * 1.5)); }
  keysB.push(
    {t: 47.95, f: B, p: [HX + 2.0, -13.8, W + 5.4], l: [HX + 0.05, -14.4, W], fov: 38, foc: 5.4, ap: 11},
    {t: 48.4, f: B, p: [HX + 0.45, -13.9, W + 4.9], l: [HX, -15.0, W + 0.4], fov: 40, foc: 4.8, ap: 9},
    {t: 48.8, f: B, p: [HX + 0.1, -13.6, W + 2.4], l: [HX, -20, W + 1.2], fov: 46, foc: 9, ap: 5},
    {t: 49.25, f: B, p: [HX, -16.4, W + 1.55], l: [HX, -29, W + 1.0], fov: 50, foc: 12, ap: 4},
    {t: 49.75, f: B, p: [HX, -21.5, W + 2.1], l: [HX, -30, W + 0.9], fov: 48, foc: 7.6, ap: 6},
    {t: 50.25, f: B, p: [HX, -25.3, W + 4.2], l: [HX, -29.6, W - 1.2], fov: 44, foc: 5.8, ap: 8},
    {t: 50.95, f: B, p: [HX + 0.2, -27.6, W + 3.4], l: [HX, -26.6, ANVIL.z], fov: 42, foc: 14, ap: 7},
    {t: 52.0, f: B, p: [HX + 0.2, -27.9, W + 1.9], l: [HX, -26.4, ANVIL.z], fov: 41, foc: 12.4, ap: 7},
    {t: 54.7, f: B, p: [HX - 0.3, -27.9, W + 0.7], l: [HX, -26.6, ANVIL.z], fov: 40, foc: 11.2, ap: 7},
    {t: E.hit4, f: B, p: [HX, -27.6, W + 0.1], l: [HX, -26.4, ANVIL.z], fov: 40, foc: 10.6, ap: 7},
    {t: 57.0, f: B, p: [HX, -26.6, W - 2.2], l: [HX, -25.4, ANVIL.z - 4], fov: 46, foc: 12, ap: 5},
    {t: 57.45, f: B, p: [HX, -24.6, ANVIL.z - 1], l: [HX, -24.4, OUT.z], fov: 54, roll: 0.05, foc: 20, ap: 4},
    {t: 58.1, f: B, p: [HX + 0.8, OUT.y - 0.4, OUT.z + 18.5], l: [HX, OUT.y - 0.2, OUT.z], fov: 44, foc: 18, ap: 5},
    {t: 59.4, f: B, p: [HX + 0.5, OUT.y - 0.5, OUT.z + 14.6], l: [HX, OUT.y - 0.35, OUT.z], fov: 39, foc: 14.2, ap: 6},
    {t: 61.2, f: B, p: [HX + 0.1, OUT.y - 0.6, OUT.z + 14.9], l: [HX, OUT.y - 0.66, OUT.z], fov: 38, foc: 13.4, ap: 5},
    {t: 63.5, f: B, p: [HX, OUT.y - 0.62, OUT.z + 14.5], l: [HX, OUT.y - 0.68, OUT.z], fov: 38, foc: 13.4, ap: 5},
    {t: 64.3, f: B, p: [HX, OUT.y - 0.8, OUT.z + 15.2], l: [HX, OUT.y - 0.72, OUT.z], fov: 38, foc: 14.9, ap: 5},
    {t: 67.9, f: B, p: [HX, OUT.y - 0.82, OUT.z + 14.7], l: [HX, OUT.y - 0.74, OUT.z], fov: 38, foc: 14.4, ap: 5},
  );
  void push; void GX; void FLOOR; void LEDGE; void PIT;
  const curve = (ks: K[]) => {
    const ts = ks.map((k) => k.t), P = ks.map((k) => toW(k.f, k.p)), L = ks.map((k) => toW(k.f, k.l));
    const c = (v: number[]) => pchip(ts, v);
    const s = [c(P.map((v) => v.x)), c(P.map((v) => v.y)), c(P.map((v) => v.z)), c(L.map((v) => v.x)), c(L.map((v) => v.y)), c(L.map((v) => v.z)), c(ks.map((k) => k.fov ?? 38)), c(ks.map((k) => k.roll ?? 0)), c(ks.map((k) => k.foc ?? 10)), c(ks.map((k) => k.ap ?? 6))];
    return (t: number) => { const v = s.map((q) => q(t)); return {p: V(v[0], v[1], v[2]), l: V(v[3], v[4], v[5]), fov: v[6], roll: v[7], foc: v[8], ap: v[9]}; };
  };
  const cA = curve(keys), cB = curve(keysB);
  // [time, strength, decay]; every shake has a contact that causes it
  const hits: [number, number, number][] = [[E.own, 0.25, 9], [E.store, 0.35, 9], [E.rent, 1.1, 6], [E.logoSmash, 0.6, 6], [E.logoLock, 0.5, 8], [E.enter, 0.12, 12], [24.62, 0.55, 7], [E.raceWord + 0.2, 0.4, 8], [E.burst, 1.3, 5], [E.lockShut, 1.9, 4.5], [E.bonk, 0.7, 7], [36.12, 0.45, 8], [E.tap1 + 0.04, 0.9, 6], [E.tap2 + 0.04, 1.4, 5], [E.snap, 0.55, 8], [E.trap, 0.7, 6], [E.land, 0.9, 6], [E.hit1, 1.3, 4.5], [E.hit2, 1.8, 4.2], [E.hit3, 2.3, 3.8], [E.hit4, 4.2, 2.8], [E.outroLock, 0.25, 8], [E.card + 0.45, 0.3, 8]];

  return (t: number, cam: THREE.PerspectiveCamera) => {
    let s = t < zs ? cA(t) : cB(t);
    if (t > 20.45 && t < zs) { // distance shrinks geometrically: constant perceived speed into the letter
      const x = prog(t, 20.45, zs), e = x * x * (1.55 - 0.55 * x), d = d0 * Math.pow(0.004 / d0, e), k = smooth(clamp((x - 0.36) / 0.5));
      const a = s.p.clone().sub(portal).normalize().lerp(dir, k).normalize(); if (x > 0.8) a.lerp(V(-1, 0, 0), smooth((x - 0.8) / 0.2)).normalize();
      s = {...s, p: portal.clone().addScaledVector(a, lerpLog(zoom0.distanceTo(portal), d, clamp(x * 5))), l: portal.clone().add(V(0.4 * x * x, 0, 0)), fov: 36 + 4 * x, foc: d, ap: 8 * (1 - smooth(clamp((x - 0.5) * 2))), roll: Math.sin(x * Math.PI) * 0.04};
    }
    cam.position.copy(s.p); cam.up.set(0, 1, 0); cam.lookAt(s.l); cam.fov = s.fov;
    // unscaled handheld breath, faded out for the pass through the letter
    const calm = 1 - smooth(prog(t, 20.4, 20.9)) * (1 - smooth(prog(t, 22.0, 22.6))); let hx = noise1(t * 0.7, 1) * 0.0022 * calm, hy = noise1(t * 0.6, 2) * 0.002 * calm, hz = noise1(t * 0.5, 3) * 0.0018 * calm, dy = 0;
    for (const [h, a, d] of hits) { const u = t - h; if (u < 0 || u > 1.8) continue; const e = a * Math.exp(-u * d) * Math.min(1, u * 40); hx += noise1(u * 21, h) * e * 0.0105; hy += (noise1(u * 24, h + 5) * 0.011 - 0.006 * Math.cos(u * 34)) * e; hz += noise1(u * 17, h + 9) * e * 0.013; dy += Math.cos(u * 38) * e * 0.018; }
    cam.rotateY(hx); cam.rotateX(hy); cam.rotateZ(s.roll + hz); cam.position.y += t > 20.4 && t < 22 ? 0 : dy;
    const close = t > 20.45 && t < 22.2; cam.near = close ? 0.0012 : t > 14.2 && t < 20.46 ? 0.04 : 0.08; cam.far = close ? 170 : 170;
    cam.updateProjectionMatrix(); cam.updateMatrixWorld(true);
    return s;
  };
};
const lerpLog = (a: number, b: number, k: number) => Math.exp(Math.log(a) + (Math.log(b) - Math.log(a)) * k);
