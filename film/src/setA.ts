import * as THREE from 'three';
import {RoundedBoxGeometry} from 'three/examples/jsm/geometries/RoundedBoxGeometry.js';
import E from './events.json';
import {Humanoid} from './humanoid';
import {HOLE, makeLogo} from './logo';
import {makeParticles, P} from './particles';
import {Fonts, layout, letterGroup, textGeo, textMesh} from './text';
import {inCubic, kf, lerp, outBack, outCubic, outExpo, prog, rng, S, smooth, V} from './util';

export const LOGO_Z = -54, LOGO_S = 3, HOLE_R = HOLE * LOGO_S;
export const DEV = V(0, -1.25, -86);
const T2 = {z0: LOGO_Z - 0.4, z1: -75};

const std = (color: string, roughness = 0.5, metalness = 0.1, more = {}) => new THREE.MeshStandardMaterial({color, roughness, metalness, ...more});

const tunnel = (r0: number, r1: number, z0: number, z1: number) => {
  const len = z0 - z1, geo = new THREE.CylinderGeometry(r0, r1, len, 72, 40, true).rotateX(Math.PI / 2);
  const mat = new THREE.ShaderMaterial({
    side: THREE.BackSide, transparent: true, uniforms: {t: {value: 0}, k: {value: 1}, L: {value: len}},
    vertexShader: `varying vec2 vUv; void main(){ vUv=uv; gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.); }`,
    fragmentShader: `varying vec2 vUv; uniform float t,k,L;
      float h(vec2 p){return fract(sin(dot(p,vec2(127.1,311.7)))*43758.5453);}
      void main(){ float d=(1.-vUv.y)*L; float tw=vUv.x+d*.012; float id=floor(tw*64.);
        float s=h(vec2(id,3.)); float x=fract(d*.09*(.6+s)+t*(1.5+s*2.)+s*9.); float line=smoothstep(.0,.03,x)*pow(1.-x,5.)*step(.45,s)*smoothstep(.5,.1,abs(fract(tw*64.)-.5));
        float ring=pow(.5+.5*cos(d*3.1416),40.); float rib=.5+.5*cos(vUv.x*6.2832*24.);
        vec3 c=vec3(.012,.011,.012)+vec3(1.,.33,.09)*(line*2.6+ring*.55*(.4+.6*rib)); c+=vec3(1.,.36,.1)*.35*exp(-d*.9);
        float a=smoothstep(0.,.18,vUv.y); gl_FragColor=vec4(c*k,a); }`,
  });
  const m = new THREE.Mesh(geo, mat); m.position.z = (z0 + z1) / 2; m.renderOrder = 5; return {m, mat};
};

const holed = (w: number, h: number, r: number) => { const s = new THREE.Shape([[-w / 2, -h / 2], [w / 2, -h / 2], [w / 2, h / 2], [-w / 2, h / 2]].map(([x, y]) => new THREE.Vector2(x, y))), p = new THREE.Path(); p.absarc(0, 0, r, 0, Math.PI * 2, true); s.holes.push(p); return new THREE.ShapeGeometry(s, 48); };

export const buildA = (f: Fonts) => {
  const g = new THREE.Group();
  // ---- 1. roast. The whole block is laid out once, final position, with the "?" dot on the world axis.
  const white = std('#cbc5b8', 0.42, 0.05), grey = std('#8f9196', 0.42, 0.35), orange = std('#b55524', 0.42, 0.05, {emissive: '#ff5a1c', emissiveIntensity: 0.05});
  const roast = new THREE.Group(); g.add(roast);
  const capR = 2.35, l1 = 1.02;
  const q = layout(f.black, '?', capR).glyphs[0];
  const box = (s: THREE.Shape) => new THREE.Box2().setFromPoints(s.getPoints(8));
  const sorted = [...q.shapes].sort((a, b) => box(a).min.y - box(b).min.y);
  const dotC = box(sorted[0]).getCenter(new THREE.Vector2()), dotR = (box(sorted[0]).getSize(new THREE.Vector2()).x / 2) * 1.08;
  const rentW = layout(f.black, 'RENT', capR, -0.02).width, total = rentW + q.w + 0.05;
  const line1 = [layout(f.black, 'OWN', l1).width, layout(f.black, 'YOUR', l1 * 0.72).width, layout(f.black, 'STORE.', l1).width], gap = 0.42;
  const W1 = line1[0] + line1[1] + line1[2] + gap * 2;
  const cx = -(-total / 2 + rentW + 0.05 + dotC.x), baseR = -dotC.y; // block centre x, RENT? baseline
  const yStill = baseR + capR + 0.42, y1 = yStill + 0.62 + 0.45;
  const words: {o: THREE.Object3D; home: THREE.Vector3}[] = [];
  const put = (o: THREE.Object3D, x: number, y: number) => { const h = V(x, y, 0); o.position.copy(h); roast.add(o); words.push({o, home: h}); return o; };
  let x = cx - W1 / 2;
  put(textMesh(f.black, 'OWN', white, {cap: l1, depth: 0.4, align: 'l'}), x, y1); x += line1[0] + gap;
  put(textMesh(f.black, 'YOUR', grey, {cap: l1 * 0.72, depth: 0.3, align: 'l'}), x, y1); x += line1[1] + gap;
  put(textMesh(f.black, 'STORE.', white, {cap: l1, depth: 0.4, align: 'l'}), x, y1);
  put(textMesh(f.black, 'STILL PAYING', grey, {cap: 0.58, depth: 0.22, track: 0.2}), cx, yStill);
  const rent = new THREE.Group();
  const rm = textMesh(f.black, 'RENT', orange, {cap: capR, depth: 0.8, track: -0.02, align: 'l'}); rm.position.x = -total / 2; rent.add(rm);
  const hook = new THREE.Mesh(new THREE.ExtrudeGeometry(sorted.slice(1), {depth: 0.7, bevelSize: 0.04, bevelOffset: -0.04, bevelThickness: 0.05, curveSegments: 16}), orange);
  hook.position.set(-total / 2 + rentW + 0.05, 0, -0.35); hook.castShadow = true; rent.add(hook);
  const dotRing = new THREE.Mesh(new THREE.TorusGeometry(dotR * 0.93, dotR * 0.1, 20, 64), orange), dotX = -total / 2 + rentW + 0.05 + dotC.x;
  dotRing.position.set(dotX, dotC.y, 0.3); rent.add(dotRing);
  const dotMat = new THREE.ShaderMaterial({uniforms: {c: {value: new THREE.Color()}, o: {value: 0}}, vertexShader: 'varying vec2 v; void main(){ v=uv*2.-1.; gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.); }', fragmentShader: 'varying vec2 v; uniform vec3 c; uniform float o; void main(){ float r=length(v), e=o*1.05; if(r<e) discard; float h=o>0.?exp(-(r-e)*9.)*2.2:0.; gl_FragColor=vec4(c*(.75+.5*r*r+h),1.); }'}), iris = new THREE.Mesh(new THREE.CircleGeometry(dotR * 0.95, 64), dotMat); iris.position.copy(dotRing.position); rent.add(iris);
  put(rent, cx, baseR);
  const t1 = tunnel(dotR * 0.93, 1.6, 0.3, -11.5); g.add(t1.m);
  const roastDust: P[] = []; const r = rng(3);
  for (let i = 0; i < 46; i++) roastDust.push({p: [cx + (r() - 0.5) * 9.5, baseR - 0.05, 0.2 + r() * 0.5], v: [(r() - 0.5) * 3, r() * 0.8, 1 + r() * 2.5], t: E.rent, life: 1 + r() * 1.3, s0: 0.15, s1: 0.8 + r() * 0.8, c: [0.42, 0.2, 0.1], a: 0.22, drag: 2.4});
  const dustR = makeParticles(roastDust, false); g.add(dustR.mesh);

  // ---- 2. the stack you are renting
  const card = (n: string, w: string, px: number, py: number, z: number, al: 'l' | 'r', lc = 0.72) => {
    const o = new THREE.Group(); const num = letterGroup(f.black, n, orange, {cap: 2.7, depth: 0.7, align: al, track: -0.03}), lab = letterGroup(f.black, w, white, {cap: lc, depth: 0.26, align: al, track: 0.01});
    num.position.y = 0.55; lab.position.y = -0.75; o.add(num, lab); o.position.set(px, py, z); g.add(o); return {o, num, lab};
  };
  const c1 = card('14', 'PLUGINS.', -3.4, -0.6, -26, 'l'), c2 = card('3', 'WEBHOOK PRAYERS.', 4.1, -0.5, -36.5, 'r', 0.62), c3 = card('1', 'GOOGLE SHEET.', -3.6, -0.7, -47.5, 'l');

  // ---- 3. the mark
  const logo = makeLogo(LOGO_S); logo.group.position.set(0, 0, LOGO_Z); g.add(logo.group);
  const word = letterGroup(f.black, 'CARTWRIGHT', white, {cap: 0.72, depth: 0.26, track: 0.26}); word.position.set(0, -4.35, LOGO_Z + 0.3); g.add(word);
  const what = letterGroup(f.black, 'THE BACKEND FOR YOUR ONLINE STORE.', orange, {cap: 0.46, depth: 0.14, track: 0.03}), does = letterGroup(f.bold, 'STOCK.  ORDERS.  PAYMENTS.  REFUNDS.', white, {cap: 0.31, depth: 0.08, track: 0.1});
  what.position.set(0, -5.4, LOGO_Z + 0.35); does.position.set(0, -6.12, LOGO_Z + 0.35); g.add(what, does); for (const o of [word, what, does]) o.children.forEach((c) => { c.castShadow = false; });
  const t2 = tunnel(HOLE_R * 0.99, 1.9, T2.z0, T2.z1); g.add(t2.m);
  const wall = new THREE.Mesh(holed(60, 40, HOLE_R * 1.12), std('#141416', 0.85, 0.1)); wall.position.set(0, 0, LOGO_Z - 1.6); wall.receiveShadow = true; g.add(wall);
  const patch = new THREE.Mesh(new THREE.CircleGeometry(HOLE_R * 1.13, 48), wall.material); patch.receiveShadow = true; wall.add(patch);

  // ---- 4. the developer
  const dev = new THREE.Group(); dev.position.copy(DEV); g.add(dev);
  const man = new Humanoid({shirt: '#34363c', pants: '#1d1f25', skin: '#a87855', hood: true}); dev.add(man.root);
  const dark = std('#1c1c20', 0.6, 0.3), metal = std('#3b3c40', 0.35, 0.8), wood = std('#2a211b', 0.55, 0.05);
  const bx = (p: THREE.Object3D, w: number, h: number, d: number, m: THREE.Material, px: number, py: number, pz: number, rr = 0.012) => { const o = new THREE.Mesh(new RoundedBoxGeometry(w, h, d, 2, Math.min(rr, w / 2.1, h / 2.1, d / 2.1)), m); o.position.set(px, py, pz); o.castShadow = o.receiveShadow = true; p.add(o); return o; };
  bx(dev, 1.35, 0.06, 2.3, wood, 0.72, 0.78, 0); for (const dz of [-1.05, 1.05]) { bx(dev, 0.06, 0.76, 0.06, metal, 0.16, 0.38, dz); bx(dev, 0.06, 0.76, 0.06, metal, 1.3, 0.38, dz); bx(dev, 1.2, 0.05, 0.05, metal, 0.72, 0.1, dz); }
  bx(dev, 0.56, 0.1, 0.6, dark, -0.42, 0.47, 0, 0.04); bx(dev, 0.1, 0.86, 0.54, dark, -0.78, 0.98, 0, 0.04); bx(dev, 0.07, 0.36, 0.07, metal, -0.42, 0.26, 0); bx(dev, 0.62, 0.05, 0.07, metal, -0.42, 0.07, 0); bx(dev, 0.07, 0.05, 0.62, metal, -0.42, 0.07, 0);
  const kb = new THREE.Group(); kb.position.set(0.36, 0.825, -0.08); dev.add(kb); bx(kb, 0.2, 0.025, 0.56, dark, 0, 0, 0, 0.01);
  const keys: THREE.Mesh[] = []; for (let i = 0; i < 4; i++) for (let j = 0; j < 13; j++) keys.push(bx(kb, 0.036, 0.018, 0.034, i === 1 && j === 12 ? orange : metal, 0.068 - i * 0.045, 0.02, -0.25 + j * 0.0415, 0.005));
  const enterKey = keys[25];
  bx(dev, 0.07, 0.11, 0.07, std('#b9b1a2', 0.4), 0.55, 0.865, 0.66, 0.02); bx(dev, 0.07, 0.03, 0.12, dark, 0.45, 0.825, 0.52, 0.015);
  for (let i = 0; i < 5; i++) bx(dev, 0.24, 0.028, 0.33, std(['#5c4a3a', '#35383d', '#6d3a22', '#44423d', '#2c2f36'][i], 0.8), 0.75, 0.825 + i * 0.029, 0.9, 0.006).rotation.y = (i % 3) * 0.12;
  // monitor faces -X
  const MW = 1.86, MH = 1.05, mon = new THREE.Group(); mon.position.set(1.16, 1.5, 0); mon.rotation.y = -Math.PI / 2; dev.add(mon);
  bx(mon, MW + 0.05, MH + 0.05, 0.05, dark, 0, 0, -0.03, 0.02); bx(mon, 0.09, 0.4, 0.06, metal, 0, -0.55, -0.09); bx(mon, 0.42, 0.025, 0.28, metal, 0, -0.64, -0.03);
  const screen = new THREE.Mesh(new THREE.PlaneGeometry(MW, MH), new THREE.MeshBasicMaterial({color: '#0a0b0d'})); screen.position.z = 0.0005; mon.add(screen);
  const bar = new THREE.Mesh(new THREE.PlaneGeometry(MW, 0.05), new THREE.MeshBasicMaterial({color: '#1b1c20'})); bar.position.set(0, MH / 2 - 0.025, 0.001); mon.add(bar);
  const col = (c: string, k = 1) => new THREE.MeshBasicMaterial({color: new THREE.Color(c).multiplyScalar(k)});
  const tc = {w: col('#d8d4c8'), d: col('#77756e'), o: col('#ff7a3c', 1.25), g: col('#7fc29b')};
  const barT = textMesh(f.mono, 'cartwright  bash', tc.d, {cap: 0.014, depth: 0, align: 'l'}); barT.position.set(-MW / 2 + 0.03, MH / 2 - 0.032, 0.002); mon.add(barT);
  const CAP = 0.0185, LH = 0.0445, x0 = -MW / 2 + 0.04, y0 = MH / 2 - 0.1;
  const cmd = 'git clone https://github.com/boredompeaks/CartWright.git && cd CartWright', cmd2 = './scripts/init.sh';
  const mkT = (s: string, m: THREE.Material, row: number, cap = CAP) => { const o = textMesh(f.mono, s, m, {cap, depth: 0, align: 'l'}); o.position.set(x0, y0 - row * LH, 0.002); o.castShadow = false; mon.add(o); return o; };
  mkT('$', tc.o, 0); mkT('$', tc.o, 1);
  const adv = layout(f.mono, 'aa', CAP).width / 2;
  const chars: THREE.Mesh[] = []; [cmd, cmd2].forEach((s, row) => [...s].forEach((c, i) => { if (c === ' ') return; const m = mkT(c, tc.w, row); m.position.x = x0 + (i + 2) * adv; m.userData.i = i + (row ? cmd.length : 0); chars.push(m); }));
  const nChars = cmd.length + cmd2.length;
  // what init.sh and release.sh really print, in order
  const log: [string, THREE.Material][] = [
    ['=== init: build, migrate and start the stack', tc.w],
    ['=== release: pull: build the released image and refresh the database', tc.d],
    ['=== release: database and broker: start and wait until both accept', tc.d],
    ['=== release: review: Django settings and system checks', tc.d],
    ['=== release: review: refuse when model changes are missing a migration', tc.d],
    ['=== release: migrate: apply migrations', tc.w],
    ['=== release: totp-backfill: encrypt legacy plaintext TOTP secrets', tc.d],
    ['=== release: assets: collectstatic', tc.d],
    ['=== release: restart: recreate worker and beat on the released image', tc.d],
    ['=== release: restart: run the app and wait for /health/', tc.d],
    ['=== init: wait for http://localhost:8000/health/ (up to 120s)', tc.w],
    ['The store is running.', tc.g],
  ];
  const lines = log.map(([s, m], i) => { const o = mkT(s, m, 2.4 + i); o.userData.t = lerp(E.termStart, E.url - 0.35, Math.pow(i / (log.length - 1), 0.85)); return o; });
  const URL_CAP = 0.036, urlRow = 2.4 + log.length + 1.2, pre = 'Admin: ', url = 'http://localhost:8000/admin/';
  const urlA = mkT(pre, tc.w, urlRow, URL_CAP), urlB = mkT(url, tc.o, urlRow, URL_CAP); const adv2 = layout(f.mono, 'aa', URL_CAP).width / 2; urlB.position.x = x0 + pre.length * adv2;
  const oi = url.indexOf('localhost') + 1, og = layout(f.mono, 'o', URL_CAP).glyphs[0], oh = new THREE.Box2().setFromPoints(og.shapes[0].holes[0].getPoints(12));
  const oc = oh.getCenter(new THREE.Vector2()), os = oh.getSize(new THREE.Vector2());
  const oLocal = V(urlB.position.x + oi * adv2 + oc.x, urlB.position.y + oc.y, 0.002);
  const portalMat = new THREE.MeshBasicMaterial({color: 0x000000, fog: false, transparent: true}); const portal = new THREE.Mesh(new THREE.CircleGeometry(1, 40), portalMat);
  portal.scale.set(os.x * 0.54, os.y * 0.54, 1); portal.position.copy(oLocal).setZ(0.0015); mon.add(portal);
  const under = new THREE.Mesh(new THREE.PlaneGeometry(url.length * adv2, 0.004), tc.o); under.position.set(urlB.position.x + (url.length * adv2) / 2, urlB.position.y - 0.014, 0.002); mon.add(under);
  const glow = new THREE.PointLight('#ffd9b8', 1.6, 6, 1.8); glow.position.set(0, 0, 0.35); mon.add(glow);
  const caret = new THREE.Mesh(new THREE.PlaneGeometry(adv * 0.9, CAP * 1.35), tc.o); mon.add(caret);
  const floor = new THREE.Mesh(new THREE.PlaneGeometry(60, 60), std('#17171a', 0.62, 0.3)); floor.rotation.x = -Math.PI / 2; floor.receiveShadow = true; dev.add(floor);
  const signO = std('#d2622a', 0.5, 0.05, {emissive: '#ff5a1c', emissiveIntensity: 0}), signW = std('#d8d2c4', 0.5, 0.05, {emissive: '#ffe9cf', emissiveIntensity: 0});
  const sign = new THREE.Group(); sign.position.set(-3.05, 2.36, -3.1); dev.add(sign); sign.add(textMesh(f.black, 'ONE COMMAND.', signO, {cap: 0.385, depth: 0.18, track: -0.01, align: 'l'})); const signB = textMesh(f.bold, 'RUNS ON YOUR SERVER.', signW, {cap: 0.205, depth: 0.08, track: 0.06, align: 'l'}); signB.position.set(0.02, -0.36, 0); sign.add(signB);
  g.updateMatrixWorld(true);
  const portalWorld = mon.localToWorld(oLocal.clone());

  const update = (t: number) => {
    roast.visible = t < E.dotPass + 0.3;
    const land = (i: number, at: number, from: THREE.Vector3, dur: number, rot = V(0, 0, 0)) => {
      const w = words[i], k = prog(t, at - dur, at), e = inCubic(k) * 0.35 + outExpo(k) * 0.65, u = 1 - e; w.o.visible = k > 0;
      w.o.position.copy(w.home).addScaledVector(from, u); w.o.rotation.set(rot.x * u, rot.y * u, rot.z * u);
      const s = t - at; if (s > 0 && s < 0.6) w.o.position.y += Math.sin(s * 26) * Math.exp(-s * 9) * 0.05;
    };
    land(0, E.own, V(0, 9, 0), 0.5, V(-0.7, 0, 0.12)); land(1, E.your, V(16, 0, 1), 0.6, V(0, -0.9, 0)); land(2, E.store, V(0.4, -1.2, 17), 0.7, V(0.1, 0.25, 0));
    land(3, E.still, V(-9, 3.5, -24), 0.75, V(0.4, 0.9, -0.2)); land(4, E.rent, V(0.8, 3, 18), 0.55, V(-0.35, 0, 0.05));
    const op = S(t, E.dotPass - 0.75, E.dotPass - 0.12); dotMat.uniforms.o.value = op;
    (dotMat.uniforms.c.value as THREE.Color).setRGB(1.5, 0.36, 0.08).multiplyScalar(0.55 + 0.65 * S(t, 3.7, 4.6) + 0.12 * Math.sin(t * 9));
    t1.m.visible = t > E.dotPass - 0.8 && t < 6.9; t1.mat.uniforms.t.value = t;
    dustR.update(t);

    const cv = t > E.dotPass - 0.1 && t < 11.2; for (const [c, at, dx, sp] of [[c1, E.plugins, -9, 1], [c2, E.prayers, 9, -1], [c3, E.sheet, -8, 1]] as const) {
      c.o.visible = cv && t > at - 0.75; const k = prog(t, at - 0.6, at + 0.15);
      c.num.position.x = (1 - outBack(k, 0.9)) * dx; c.num.rotation.y = (1 - outCubic(k)) * 1.6 * sp;
      c.lab.children.forEach((m, i) => { const h = m.userData.home as THREE.Vector3, e = outExpo(prog(t, at - 0.4 + i * 0.022, at + 0.25 + i * 0.022)); m.position.set(h.x, h.y - (1 - e) * 3.5, (1 - e) * 5); m.rotation.set((1 - e) * 1.8, 0, 0); m.visible = e > 0; });
    }
    // the machined parts plough straight through the spreadsheet
    const hit = t - E.logoSmash; const rr = rng(21);
    [...c3.num.children, ...c3.lab.children].forEach((m, i) => { const a = rr() - 0.5, b = rr() - 0.35, c = rr(), h = m.userData.home as THREE.Vector3; if (hit > 0) { const s = Math.max(0, hit - c * 0.12); m.position.set(h.x + (h.x * 0.6 + a * 7) * s * 1.6, h.y + b * 8 * s - 5.5 * s * s, h.z - (3 + c * 5) * s); m.rotation.set(a * 9 * s, b * 8 * s, c * 7 * s); } else if (i < c3.num.children.length) { m.position.copy(h); m.rotation.set(0, 0, 0); } });

    const lv = t > 9.2 && t < E.hubPass + 0.5; logo.group.visible = wall.visible = lv; word.visible = lv && t > 10.5;
    logo.assemble((i) => { const k = prog(t, 9.3 + i * 0.13, 10.15 + i * 0.145); return inCubic(k) * 0.3 + outCubic(k) * 0.7; }, 30);
    logo.group.rotation.set(0.0, kf(t, [9.4, -0.75, 11.5, -0.3, 12.5, 0]), 0);
    word.children.forEach((m, i) => { const h = m.userData.home as THREE.Vector3, e = outExpo(prog(t, 10.7 + i * 0.035, 11.4 + i * 0.035)); m.position.set(h.x, h.y, (1 - e) * 16); m.visible = e > 0; });
    for (const [o, at] of [[what, 10.95], [does, 11.15]] as const) { o.visible = lv && t > at; o.children.forEach((m, i) => { const h = m.userData.home as THREE.Vector3, e = outExpo(prog(t, at + i * 0.008, at + 0.4 + i * 0.008)); m.position.set(h.x, h.y - (1 - e) * 1.6, (1 - e) * 5); m.rotation.x = (1 - e) * 1.5; m.visible = e > 0; }); }
    const pl = S(t, 12.25, 13.6); logo.plug.position.z = logo.hub.position.z - 0.03 * S(t, 12.1, 12.3) - pl * pl * 9; logo.plug.rotation.z = pl * 9;
    if (t > 12.1) logo.plug.scale.setScalar(1 - 0.05 * S(t, 12.1, 12.3)); else logo.plug.scale.setScalar(1);
    patch.visible = t < 12.1; t2.m.visible = t > 12.1 && t < 14.75; t2.mat.uniforms.t.value = t;
    logo.orange.emissiveIntensity = 0.05 + 0.3 * S(t, 12, 13.2);

    dev.visible = t > E.hubPass - 0.05 && t < E.urlPass; if (!dev.visible) return;
    signO.emissiveIntensity = 0.62 * S(t, 14.2, 14.9) * (Math.floor(t * 24) % 5 === 0 && t < 14.7 ? 0.4 : 1); signW.emissiveIntensity = 0.5 * S(t, 14.9, 15.4);
    man.rest(); man.root.position.set(-0.42, -0.36, 0); man.root.rotation.y = Math.PI / 2;
    const breath = Math.sin(t * 1.9) * 0.012, up = S(t, E.enter - 0.45, E.enter - 0.1) * (1 - S(t, E.enter + 0.15, E.enter + 0.7)), look = S(t, E.enter + 0.2, E.enter + 1.4);
    man.torso.rotation.x = 0.4 + breath - look * 0.1; man.head.rotation.x = 0.28 + Math.sin(t * 0.8) * 0.03 - look * 0.38; man.head.rotation.z = -0.16 * (1 - look * 0.6);
    for (const s of ['L', 'R'] as const) { man.leg[s].hip.rotation.set(-1.52, s === 'L' ? 0.1 : -0.12, 0); man.leg[s].kn.rotation.x = 1.5; }
    man.root.updateMatrixWorld(true);
    man.reach('R', man.head.localToWorld(V(-0.27, 0.16, 0.12)), 1, V(-0.25, -1, 0.5));
    const typing = t > E.typeStart && t < E.enter - 0.45, tap = typing ? Math.abs(Math.sin(t * 23)) * 0.035 : 0, ek = enterKey.getWorldPosition(V(0, 0, 0));
    const home = kb.localToWorld(V(-0.02, 0.07 + tap, -0.02 + (typing ? Math.sin(t * 7.3) * 0.13 : 0)));
    const press = t > E.enter - 0.06 && t < E.enter + 0.12; const ent = ek.clone().add(V(-0.02, 0.055 + up * 0.13 * (press ? 0 : 1), 0));
    man.reach('L', home.lerp(ent, S(t, E.enter - 0.5, E.enter - 0.2) * (1 - S(t, E.enter + 0.3, E.enter + 0.9))), 1, V(0.5, -0.8, -0.3));
    enterKey.position.y = press ? 0.012 : 0.02; keys.forEach((k, i) => { if (k !== enterKey) k.position.y = typing && (Math.floor(t * 11) * 7) % 52 === i ? 0.013 : 0.02; });
    const n = Math.floor(prog(t, E.typeStart, E.enter - 0.3) * nChars); chars.forEach((c) => { c.visible = c.userData.i < n; });
    const row = n >= cmd.length ? 1 : 0; caret.visible = t < E.enter ? Math.floor(t * 3) % 2 === 0 || typing : false; caret.position.set(x0 + ((row ? n - cmd.length : n) + 2.5) * adv, y0 - row * LH + CAP * 0.45, 0.002);
    lines.forEach((l) => { l.visible = t >= l.userData.t; }); urlA.visible = urlB.visible = portal.visible = t >= E.url; under.visible = t >= E.url + 0.1; under.scale.x = Math.max(0.001, outCubic(prog(t, E.url + 0.1, E.url + 0.45)));
    glow.intensity = 1.1 + 0.5 * smooth(prog(t, E.enter, E.enter + 0.4)) + (t > E.url ? 0.7 : 0);
  };
  return {group: g, update, cx, cy: baseR + (y1 + l1 - baseR) / 2, portalWorld, portalMat, holeH: os.y, textGeo};
};
