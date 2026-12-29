import * as THREE from 'three';

export type P = {
  p: [number, number, number]; v: [number, number, number];
  t: number; life: number; s0: number; s1: number;
  c: [number, number, number]; a: number; drag?: number; g?: number; floor?: number;
};

const vert = /* glsl */ `
  attribute vec3 aP; attribute vec3 aV; attribute vec4 aL; attribute vec4 aC; attribute vec4 aM;
  uniform float uT; uniform float uStreak; varying vec2 vUv; varying vec4 vC; varying float vK; varying float vSeed; varying float vDist;
  void main(){
    float age = uT - aL.x; float k = age / aL.y; vK = k; vUv = uv*2.-1.; vC = aC; vSeed = aM.w;
    if (age < 0. || k > 1.) { gl_Position = vec4(2.,2.,2.,1.); return; }
    float dr = max(aM.x, .001);
    vec3 disp = aV * (1. - exp(-dr*age)) / dr; disp.y -= .5*aM.y*age*age;
    vec3 p = aP + disp; p.y = max(p.y, aM.z);
    float size = mix(aL.z, aL.w, 1. - pow(1.-k, 2.));
    vec4 mv = modelViewMatrix * vec4(p,1.);
    vec3 vel = aV*exp(-dr*age); vel.y -= aM.y*age;
    if (uStreak > .5) {
      vec3 vv = (modelViewMatrix * vec4(vel,0.)).xyz; vec2 d = normalize(vv.xy + vec2(1e-4));
      vec2 n = vec2(-d.y,d.x); float len = size*(1. + length(vv.xy)*.55);
      mv.xy += d*position.y*len + n*position.x*size;
    } else {
      float r = aM.w*6.283 + age*(aM.w-.5)*.5; float c=cos(r), s=sin(r);
      mv.xy += mat2(c,s,-s,c) * position.xy * size;
    }
    vDist = -mv.z; gl_Position = projectionMatrix * mv;
  }`;

const smokeFrag = /* glsl */ `
  varying vec2 vUv; varying vec4 vC; varying float vK; varying float vSeed; varying float vDist; uniform float uDim;
  float h(vec2 p){return fract(sin(dot(p,vec2(127.1,311.7)))*43758.5453);}
  float n(vec2 p){vec2 i=floor(p),f=fract(p);f=f*f*(3.-2.*f);return mix(mix(h(i),h(i+vec2(1,0)),f.x),mix(h(i+vec2(0,1)),h(i+vec2(1,1)),f.x),f.y);}
  void main(){
    float r = dot(vUv,vUv); if (r > 1.) discard;
    vec2 q = vUv*1.7 + vSeed*40.; float f = n(q)*.55 + n(q*2.3+vK)*.3 + n(q*4.9)*.15;
    float a = smoothstep(1.,.1,r) * smoothstep(.22,.72,f + (1.-r)*.25);
    a *= smoothstep(0.,.08,vK) * pow(1.-vK,1.3) * vC.a * smoothstep(.15,1.6,vDist);
    gl_FragColor = vec4(vC.rgb*(.65+.7*f)*uDim, a);
  }`;

const sparkFrag = /* glsl */ `
  varying vec2 vUv; varying vec4 vC; varying float vK; uniform float uDim;
  void main(){ float a = pow(max(0.,1.-abs(vUv.x)),1.5)*pow(max(0.,1.-abs(vUv.y)),.6)*(1.-vK*vK);
    gl_FragColor = vec4(vC.rgb*uDim*mix(vec3(1.),vec3(1.,.45,.2),vK), a*vC.a); }`;

export const makeParticles = (ps: P[], streak: boolean, seed = 1) => {
  const g = new THREE.InstancedBufferGeometry();
  const q = new THREE.PlaneGeometry(2, 2);
  g.index = q.index;
  g.setAttribute('position', q.getAttribute('position'));
  g.setAttribute('uv', q.getAttribute('uv'));
  const n = ps.length;
  const mk = (sz: number, f: (p: P, i: number) => number[]) => {
    const a = new Float32Array(n * sz);
    ps.forEach((p, i) => a.set(f(p, i), i * sz));
    return new THREE.InstancedBufferAttribute(a, sz);
  };
  g.setAttribute('aP', mk(3, (p) => p.p));
  g.setAttribute('aV', mk(3, (p) => p.v));
  g.setAttribute('aL', mk(4, (p) => [p.t, p.life, p.s0, p.s1]));
  g.setAttribute('aC', mk(4, (p) => [...p.c, p.a]));
  g.setAttribute('aM', mk(4, (p, i) => [p.drag ?? 0, p.g ?? 0, p.floor ?? -9999, Math.abs(Math.sin((i + seed) * 91.7) * 437.5) % 1]));
  g.instanceCount = n;
  const mat = new THREE.ShaderMaterial({
    vertexShader: vert, fragmentShader: streak ? sparkFrag : smokeFrag,
    uniforms: {uT: {value: 0}, uStreak: {value: streak ? 1 : 0}, uDim: {value: 1}},
    transparent: true, depthWrite: false, blending: streak ? THREE.AdditiveBlending : THREE.NormalBlending, side: THREE.DoubleSide,
  });
  const m = new THREE.Mesh(g, mat);
  m.frustumCulled = false;
  m.renderOrder = streak ? 11 : 10;
  const t0 = Math.min(...ps.map((p) => p.t)), t1 = Math.max(...ps.map((p) => p.t + p.life));
  return {mesh: m, update: (t: number) => { mat.uniforms.uT.value = t; m.visible = t >= t0 && t <= t1; }};
};
