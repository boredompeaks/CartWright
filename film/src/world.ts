import * as THREE from 'three';
import {makeCamera} from './camera';
import E from './events.json';
import {Post} from './post';
import {buildA, DEV, LOGO_Z} from './setA';
import {ANVIL, buildB, HX, LEDGE, OUT, PIT, W, winnerX, workerX, XS} from './setB';
import {Fonts, loadFonts} from './text';
import {toScene} from './time';
import {kf, S, V} from './util';

const studio = (r: THREE.WebGLRenderer) => {
  const s = new THREE.Scene(); s.background = new THREE.Color('#050506'); const p = (c: string, k: number, w: number, h: number, x: number, y: number, z: number) => { const m = new THREE.Mesh(new THREE.PlaneGeometry(w, h), new THREE.MeshBasicMaterial({color: new THREE.Color(c).multiplyScalar(k), side: THREE.DoubleSide})); m.position.set(x, y, z); m.lookAt(0, 0, 0); s.add(m); };
  p('#fff1df', 9, 9, 1.6, 0, 9, 3); p('#cfd8e6', 5, 1.4, 9, -9, 2, 4); p('#ff7a3a', 4, 1.2, 7, 9, 1, -2); p('#ffffff', 3, 6, 0.5, 2, 2, 10); p('#e8ecf4', 4, 1.2, 8, 4, 3, -9); p('#ff8a50', 2.5, 8, 1, 0, -8, 2);
  const g = new THREE.PMREMGenerator(r); return g.fromScene(s, 0.035).texture;
};

export class World {
  r: THREE.WebGLRenderer; scene = new THREE.Scene(); cam: THREE.PerspectiveCamera; prev: THREE.PerspectiveCamera; post: Post; a!: ReturnType<typeof buildA>; b!: ReturnType<typeof buildB>; rig!: ReturnType<typeof makeCamera>;
  key = new THREE.SpotLight('#fff0dc', 0, 0, 0.5, 0.7, 1); rim = new THREE.PointLight('#ff6a2a', 0, 60, 1.5); fill = new THREE.DirectionalLight('#b9c6dc', 0.3); amb = new THREE.HemisphereLight('#8f98a8', '#2a1a12', 0.25); fog = new THREE.FogExp2('#08080a', 0.02);

  constructor(canvas: HTMLCanvasElement, w: number, h: number) {
    this.r = new THREE.WebGLRenderer({canvas, antialias: false, preserveDrawingBuffer: true, powerPreference: 'high-performance'}); this.r.setPixelRatio(1); this.r.setSize(w, h, false); this.r.shadowMap.enabled = true; this.r.shadowMap.type = THREE.PCFSoftShadowMap; this.r.toneMapping = THREE.NoToneMapping; this.r.outputColorSpace = THREE.LinearSRGBColorSpace;
    this.cam = new THREE.PerspectiveCamera(38, w / h, 0.1, 170); this.prev = this.cam.clone(); this.post = new Post(this.r, w, h);
  }

  async init() {
    const f: Fonts = await loadFonts(); this.scene.environment = studio(this.r); this.scene.fog = this.fog; this.scene.background = new THREE.Color();
    this.a = buildA(f); this.b = buildB(f); this.b.group.position.copy(this.a.portalWorld); this.b.group.rotation.y = -Math.PI / 2; this.scene.add(this.a.group, this.b.group); this.scene.updateMatrixWorld(true);
    this.rig = makeCamera({cx: this.a.cx, cy: this.a.cy}, this.a.portalWorld);
    this.key.castShadow = true; this.key.shadow.mapSize.set(2048, 2048); this.key.shadow.bias = -0.0006; this.key.shadow.normalBias = 0.03; this.key.shadow.radius = 5; this.key.shadow.camera.near = 0.5; this.scene.add(this.key, this.key.target, this.rim, this.fill, this.fill.target, this.amb);
  }

  lights(t: number) {
    const o = this.a.portalWorld, B = (x: number, y: number, z: number) => V(o.x - z, o.y + y, o.z + x), D = (x: number, y: number, z: number) => V(x, y, z).add(DEV), cx = this.a.cx, cy = this.a.cy;
    const set = (kp: THREE.Vector3, kt: THREE.Vector3, ki: number, ang: number, rp: THREE.Vector3, ri: number, fp: THREE.Vector3, fi: number, am: number, env: number, fog: number, fc = '#08080a') => { this.key.position.copy(kp); this.key.target.position.copy(kt); this.key.intensity = ki; this.key.angle = ang; this.key.distance = 0; this.key.shadow.camera.far = kp.distanceTo(kt) * 2 + 6; this.rim.position.copy(rp); this.rim.intensity = ri; this.fill.position.copy(kt).add(fp); this.fill.target.position.copy(kt); this.fill.intensity = fi; this.amb.intensity = am; this.scene.environmentIntensity = env; this.fog.density = fog; this.fog.color.set(fc); (this.scene.background as THREE.Color).set(fc); };
    if (t < E.dotPass) set(V(cx - 6, cy + 9, 13), V(cx, cy, 0), 60 * S(t, 0.2, 1), 0.6, V(cx + 6, cy - 3, 3), 26 * S(t, 2.6, 3.2), V(4, 5, 8), 0.5 * S(t, 0.2, 1), 0.2, 0.6 * S(t, 0.15, 0.9), 0.012, '#060607');
    else if (t < 9.4) { const z = kf(t, [5.6, -24, 7, -26, 7.9, -37, 9.4, -47]); set(V(-6, 9, z + 12), V(0, 0, z), 62, 0.75, V(5, -2, z + 3), 30, V(3, 5, 8), 0.4, 0.2, 0.55, 0.03, '#060607'); }
    else if (t < E.hubPass) { const k = S(t, 9.4, 9.9); set(V(-6.5, 8.5, LOGO_Z + 13 + 6 * (1 - k)), V(0, -0.6, LOGO_Z), 95, 0.62, V(6, -3, LOGO_Z + 3.4), 34, V(5, 3, 7), 0.55, 0.22, 0.75, 0.014, '#0a0a0b'); }
    else if (t < E.urlPass) { const z = S(t, 20.5, 21.4); set(D(-0.6, 4.6, 2.2), D(0.3, 0.8, 0), 15 * (1 - 0.6 * z), 0.62, D(-1.9, 2.5, -1.7), 6, V(-3, 4, 5), 0.16, 0.12, 0.28, 0.035, '#0b0a0a'); }
    else if (t < 49.35) {
      const m = 0.35 + 0.65 * S(t, E.urlPass, 22.8), mist = kf(t, [E.urlPass, 0.13, 21.93, 0.04, 22.2, 0.021, 22.9, 0.0145, 24.4, 0.013, 26, 0.02, 34.9, 0.018, 35.6, 0.012, 36.4, 0.022]);
      const x = kf(t, [23.6, 0, 24.5, -33, 25.3, -33, 26.4, -25, 27.2, XS, 33.4, XS, 34.85, XS - 4.5, 35.9, 26, 38.4, 26, 40.4, 28, 42.2, 33, 45.7, 33, 47.2, 28]), y = kf(t, [23.6, 8, 24.5, 23, 26.4, 20, 27.2, LEDGE + 1.6, 34.85, LEDGE + 1.6, 35.9, -13]);
      const tight = S(t, 23.7, 24.5), dim = 1 - 0.35 * S(t, 27, 27.6) * (1 - S(t, 28.2, 28.8));
      set(B(x - 4 - 16 * (1 - tight), y + 8.5 + 18 * (1 - tight), W + 11 + 16 * (1 - tight)), B(x, y, W + 0.3), (105 + 700 * (1 - tight)) * dim * m, 0.55 + 0.25 * (1 - tight), B(x + 5, y + 4, W + 5), 6 * tight * (1 - 0.85 * S(t, 35, 36)), V(-6, 13, 4).applyAxisAngle(V(0, 1, 0), 0), 0, (0.2 + 0.35 * (1 - tight)) * m, 0.42 + 0.25 * (1 - tight), mist, '#' + new THREE.Color('#2a1c14').lerp(new THREE.Color('#0d0c0c'), S(t, E.urlPass, 23)).getHexString());
      this.fill.position.copy(B(-20, 40, W + 9)); this.fill.target.position.copy(B(0, 0, W)); this.fill.intensity = (0.5 + 3.1 * (1 - tight)) * m;
      if (t > 48.3) this.fog.density = 0.02;
    } else if (t < 57.25) { const h = [E.hit1, E.hit2, E.hit3, E.hit4].reduce((a, q) => a + (t > q ? Math.exp(-(t - q) * 4.5) : 0), 0), dn = S(t, 49.35, 50.6); set(B(HX - 5 * dn, PIT + 13, W + 2.6 - 7 * dn), B(HX, PIT + 1.5, W + 1.2 + (ANVIL.z - W) * dn), 6 + 34 * S(t, 49.35, 49.8) + 110 * dn, 0.62, B(HX + 0.4, PIT + 3.9, ANVIL.z + 2.6), 14 + 170 * h, V(0, 0, 0), 0, 0.22, 0.6, 0.019 + 0.006 * S(t, E.hit1, E.hit3), '#0c0a0a'); this.fill.position.copy(B(HX - 8, PIT + 14, ANVIL.z - 12)); this.fill.target.position.copy(B(HX, PIT, ANVIL.z)); this.fill.intensity = 0.9; }
    else { const k = S(t, 57.25, 58.8); set(B(HX - 6, OUT.y + 8.5, OUT.z + 11.5), B(HX, OUT.y - 0.2, OUT.z), 30 + 62 * k, 0.66, B(HX + 5.5, OUT.y + 2.6, OUT.z + 4), 30 - 2 * k, V(0, 0, 0), 0, 0.2, 0.75, 0.02 - 0.006 * k, '#0b0a0a'); this.fill.position.copy(B(HX + 5, OUT.y + 3, OUT.z + 8)); this.fill.target.position.copy(B(HX, OUT.y, OUT.z)); this.fill.intensity = 0.5; }
    this.a.portalMat.color.set('#2a1c14');
  }

  render(film: number) {
    const t = toScene(film);
    this.scene.updateMatrixWorld(true); this.a.group.visible = t < E.urlPass; if (t < E.urlPass) this.a.update(t); this.b.update(t); this.lights(t);
    const vis = this.rig(toScene(Math.max(0, film - 0.55 / 30)), this.prev); void vis; const vp = new THREE.Matrix4().multiplyMatrices(this.prev.projectionMatrix, this.prev.matrixWorldInverse); const s = this.rig(t, this.cam);
    const inZoom = t > 20.45 && t < 22.2; void inZoom;
    const crossing = Math.abs(t - E.urlPass) < 0.05; if (crossing) vp.multiplyMatrices(this.cam.projectionMatrix, this.cam.matrixWorldInverse);
    const flash = [E.lockShut, E.hit1, E.hit2, E.hit3, E.hit4].reduce((a, q, i) => a + (t >= q ? Math.exp(-(t - q) * 9) * (i === 4 ? 1.3 : 0.25) : 0), 0);
    this.post.render(this.scene, this.cam, vp, {focus: s.foc, ap: s.ap, t, bloom: 0.34 + 0.3 * flash, exposure: 0.92 + flash * 0.5, ca: 1 + 2 * flash, fade: S(t, 0, 0.35) * (1 - S(t, E.duration - 0.5, E.duration - 0.05))});
    void winnerX; void workerX; void LEDGE;
  }
}
