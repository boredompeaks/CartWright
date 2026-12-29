import * as THREE from 'three';
import {rng, V} from './util';

export const HUB = 0.235, HOLE = 0.172;

const satin = () => new THREE.MeshPhysicalMaterial({color: '#303133', roughness: 0.4, metalness: 0.45, clearcoat: 0.25, clearcoatRoughness: 0.5});
const rust = () => new THREE.MeshPhysicalMaterial({color: '#b55524', roughness: 0.4, metalness: 0.05, clearcoat: 0.35, clearcoatRoughness: 0.4, emissive: '#ff5a1c', emissiveIntensity: 0.05});

/** The mark, rebuilt as nine machined parts: six ring blocks, two W halves, one hub. Outer radius 1. */
export const makeLogo = (scale: number) => {
  const g = new THREE.Group(); g.scale.setScalar(scale);
  const steel = satin(), orange = rust(), D = 0.24;
  const ex = (s: THREE.Shape, depth: number) => {
    const geo = new THREE.ExtrudeGeometry(s, {depth: depth - 0.03, bevelEnabled: true, bevelSize: 0.014, bevelOffset: -0.014, bevelThickness: 0.015, bevelSegments: 3, curveSegments: 48});
    return geo.translate(0, 0, -depth / 2 + 0.015);
  };
  const parts: THREE.Object3D[] = [];
  const add = (geo: THREE.BufferGeometry, m: THREE.Material, z = 0) => {
    geo.computeBoundingBox(); const c = geo.boundingBox!.getCenter(V(0, 0, 0)); geo.translate(-c.x, -c.y, -c.z);
    const o = new THREE.Mesh(geo, m); o.castShadow = o.receiveShadow = true; o.position.copy(c).setZ(c.z + z); g.add(o); parts.push(o); return o;
  };
  for (const [a, b] of [[17, 45], [45, 135], [135, 180], [180, 225], [225, 315], [315, 343]]) {
    const A = ((a + 0.35) * Math.PI) / 180, B = ((b - 0.35) * Math.PI) / 180, s = new THREE.Shape();
    s.absarc(0, 0, 1, A, B, false); s.absarc(0, 0, 0.7, B, A, true); s.closePath(); add(ex(s, D), steel);
  }
  for (const m of [1, -1]) {
    const pts = [[-0.7, 0.4], [-0.53, 0.56], [-0.285, -0.3], [-0.17, -0.09], [-0.03, -0.17], [-0.235, -0.74], [-0.4, -0.68]].map(([x, y]) => new THREE.Vector2(x * m, y));
    if (m < 0) pts.reverse();
    add(ex(new THREE.Shape(pts), D * 0.82), steel);
  }
  const ring = new THREE.Shape(); ring.absarc(0, 0, HUB, 0, Math.PI * 2, false);
  const hole = new THREE.Path(); hole.absarc(0, 0, HOLE, 0, Math.PI * 2, true); ring.holes.push(hole);
  const hub = add(ex(ring, D * 1.25), orange, 0.04);
  const R = HOLE + 0.004;
  const plugGeo = new THREE.LatheGeometry([[0, 0.105], [0.03, 0.108], [0.055, 0.125], [0.068, 0.142], [0.078, 0.149], [R, 0.149], [R, -0.15], [0, -0.15]].map(([x, y]) => new THREE.Vector2(x, y)), 64).rotateX(Math.PI / 2);
  const plug = new THREE.Mesh(plugGeo, orange); plug.position.z = 0.04; g.add(plug);
  parts.forEach((p) => { p.userData.home = p.position.clone(); });

  /** k(i) 0..1 per part: 1 = locked home. Parts travel from `from` metres in front (behind the camera). */
  const assemble = (k: (i: number) => number, from: number) => {
    const r = rng(9);
    parts.forEach((p, i) => {
      const e = k(i), u = 1 - e, a = r() * 6.28, w = r(), h = p.userData.home as THREE.Vector3;
      p.position.set(h.x + Math.cos(a) * u * 2.4, h.y + Math.sin(a) * u * 1.6, h.z + (u * from) / scale);
      p.rotation.set(u * (2 + w * 4), u * (3 - w * 6), u * (w * 5 - 2.5)); p.visible = e > 0.002;
    });
    plug.position.copy(hub.position).setZ(hub.position.z); plug.rotation.copy(hub.rotation); plug.visible = hub.visible;
  };
  return {group: g, parts, hub, plug, steel, orange, assemble};
};
