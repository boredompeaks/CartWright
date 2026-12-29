import * as THREE from 'three';
import {RoundedBoxGeometry} from 'three/examples/jsm/geometries/RoundedBoxGeometry.js';
import {V} from './util';

const box = (w: number, h: number, d: number, r = 0.04) => new RoundedBoxGeometry(w, h, d, 2, r);
const Y = V(0, -1, 0);
const U = 0.35, F = 0.36;

export type Look = {shirt: string; pants: string; skin: string; hat?: string; vest?: string; hood?: boolean};

/** Blocky game-style figure, 1.9 m tall, facing local +Z. No face. */
export class Humanoid {
  root = new THREE.Group(); hips = new THREE.Group(); torso = new THREE.Group(); head = new THREE.Group();
  arm: Record<'L' | 'R', {sh: THREE.Group; el: THREE.Group}>; leg: Record<'L' | 'R', {hip: THREE.Group; kn: THREE.Group}>;

  constructor(l: Look) {
    const mat = (c: string, r = 0.6) => new THREE.MeshStandardMaterial({color: c, roughness: r, metalness: 0.02});
    const shirt = mat(l.shirt), pants = mat(l.pants, 0.75), skin = mat(l.skin, 0.5), boot = mat('#17171a', 0.5);
    const add = (p: THREE.Object3D, g: THREE.BufferGeometry, m: THREE.Material, x = 0, y = 0, z = 0) => {
      const o = new THREE.Mesh(g, m); o.position.set(x, y, z); o.castShadow = o.receiveShadow = true; p.add(o); return o;
    };
    this.root.add(this.hips); this.hips.position.y = 0.9; this.hips.add(this.torso);
    add(this.torso, box(0.64, 0.64, 0.36, 0.05), shirt, 0, 0.32, 0);
    add(this.torso, box(0.66, 0.09, 0.38, 0.02), boot, 0, 0.03, 0);
    if (l.vest) {
      const ref = new THREE.MeshStandardMaterial({color: '#e9e4d6', roughness: 0.35, emissive: '#e9e4d6', emissiveIntensity: 0.12});
      add(this.torso, box(0.67, 0.5, 0.39, 0.05), mat(l.vest, 0.55), 0, 0.36, 0);
      add(this.torso, box(0.68, 0.06, 0.4, 0.01), ref, 0, 0.26, 0);
      for (const x of [-0.19, 0.19]) add(this.torso, box(0.07, 0.42, 0.4, 0.01), ref, x, 0.4, 0);
    }
    this.torso.add(this.head); this.head.position.y = 0.66;
    add(this.head, new THREE.CylinderGeometry(0.09, 0.09, 0.08, 16), skin, 0, 0.02, 0);
    add(this.head, box(0.42, 0.4, 0.4, 0.11), skin, 0, 0.25, 0);
    if (l.hat) {
      const h = mat(l.hat, 0.28);
      add(this.head, new THREE.SphereGeometry(0.27, 28, 14, 0, Math.PI * 2, 0, Math.PI / 2), h, 0, 0.36, 0).scale.set(1, 0.85, 1.06);
      add(this.head, new THREE.CylinderGeometry(0.31, 0.32, 0.035, 28), h, 0, 0.365, 0.04);
      add(this.head, box(0.07, 0.06, 0.5, 0.025), h, 0, 0.58, 0);
    }
    if (l.hood) {
      add(this.head, box(0.52, 0.5, 0.46, 0.16), shirt, 0, 0.27, -0.055);
      add(this.head, box(0.42, 0.2, 0.3, 0.09), shirt, 0, 0.02, -0.16);
    }
    const mkArm = (s: number) => {
      const sh = new THREE.Group(), el = new THREE.Group(); sh.position.set(s * 0.43, 0.56, 0); this.torso.add(sh);
      add(sh, box(0.21, U + 0.1, 0.23, 0.06), shirt, 0, -U / 2 + 0.02, 0); sh.add(el); el.position.y = -U;
      add(el, box(0.19, F - 0.03, 0.21, 0.05), l.hood ? shirt : skin, 0, -F / 2 + 0.05, 0); add(el, box(0.2, 0.15, 0.22, 0.06), l.hood ? skin : boot, 0, -F + 0.02, 0);
      return {sh, el};
    };
    const mkLeg = (s: number) => {
      const hip = new THREE.Group(), kn = new THREE.Group(); hip.position.set(s * 0.165, 0, 0); this.hips.add(hip);
      add(hip, box(0.29, 0.5, 0.31, 0.05), pants, 0, -0.21, 0); hip.add(kn); kn.position.y = -0.45;
      add(kn, box(0.27, 0.42, 0.29, 0.05), pants, 0, -0.18, 0); add(kn, box(0.3, 0.13, 0.42, 0.04), boot, 0, -0.385, 0.05);
      return {hip, kn};
    };
    this.arm = {L: mkArm(1), R: mkArm(-1)}; this.leg = {L: mkLeg(1), R: mkLeg(-1)};
  }

  rest() {
    this.hips.position.set(0, 0.9, 0); this.hips.rotation.set(0, 0, 0); this.torso.rotation.set(0, 0, 0); this.head.rotation.set(0, 0, 0); this.root.rotation.set(0, 0, 0);
    for (const s of ['L', 'R'] as const) {
      this.arm[s].sh.quaternion.identity(); this.arm[s].el.quaternion.identity(); this.leg[s].hip.rotation.set(0, 0, 0); this.leg[s].kn.rotation.set(0, 0, 0);
      this.arm[s].sh.rotation.z = s === 'L' ? 0.07 : -0.07;
    }
  }

  /** ph in cycles (2 steps each), k 0 = standing, 0.55 = walk, 1 = sprint */
  gait(ph: number, k: number) {
    const a = ph * Math.PI * 2, sw = Math.sin(a);
    for (const [s, sg] of [['L', 1], ['R', -1]] as const) {
      const x = sw * sg;
      this.leg[s].hip.rotation.x = -x * 0.95 * k - 0.12 * k;
      this.leg[s].kn.rotation.x = k * (0.18 + 1.35 * Math.max(0, Math.cos(a) * sg) ** 1.2);
      this.arm[s].sh.rotation.set(x * 1.05 * k, 0, sg * 0.09);
      this.arm[s].el.rotation.set(-0.25 * k - 1.2 * k * k, 0, 0);
    }
    this.hips.position.y = 0.9 - 0.07 * k + 0.075 * k * Math.abs(Math.cos(a)) ;
    this.torso.rotation.x = 0.05 + 0.3 * k * k; this.torso.rotation.y = sw * 0.16 * k; this.head.rotation.x = -0.2 * k * k; this.head.rotation.y = -sw * 0.14 * k;
  }

  /** Two-bone reach: put a hand on a world-space point. Blend k from current pose. */
  reach(s: 'L' | 'R', world: THREE.Vector3, k = 1, pole = V(0, -1, -0.4)) {
    if (k <= 0) return;
    this.root.updateWorldMatrix(true, true);
    const {sh, el} = this.arm[s], T = this.torso.worldToLocal(world.clone()).sub(sh.position);
    const L = Math.min(T.length(), U + F - 0.004), d = T.clone().normalize();
    const a = (U * U - F * F + L * L) / (2 * L), h = Math.sqrt(Math.max(0, U * U - a * a));
    const p = pole.clone().addScaledVector(d, -pole.dot(d)).normalize();
    const E = d.clone().multiplyScalar(a).addScaledVector(p, h);
    const q1 = new THREE.Quaternion().setFromUnitVectors(Y, E.clone().normalize());
    const q2 = new THREE.Quaternion().setFromUnitVectors(Y, d.multiplyScalar(L).sub(E).normalize());
    sh.quaternion.slerp(q1, k); el.quaternion.slerp(q1.invert().multiply(q2), k);
  }

  handWorld(s: 'L' | 'R') { this.root.updateWorldMatrix(true, true); return this.arm[s].el.localToWorld(V(0, -F, 0)); }
}
