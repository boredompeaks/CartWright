import * as THREE from 'three';

const vs = `varying vec2 vUv; void main(){ vUv = uv; gl_Position = vec4(position.xy,0.,1.); }`;

/** Lens: camera motion blur from reprojected depth, depth of field, bloom, grade. */
export class Post {
  scene: THREE.WebGLRenderTarget; a: THREE.WebGLRenderTarget; b: THREE.WebGLRenderTarget; mips: THREE.WebGLRenderTarget[] = []; /** blur radii are authored at 540p */ K: number;
  tri = new THREE.Mesh(new THREE.PlaneGeometry(2, 2)); cam = new THREE.OrthographicCamera(-1, 1, 1, -1, 0, 1); sc = new THREE.Scene();
  blur: THREE.ShaderMaterial; dof: THREE.ShaderMaterial; down: THREE.ShaderMaterial; up: THREE.ShaderMaterial; comp: THREE.ShaderMaterial;

  constructor(public r: THREE.WebGLRenderer, w: number, h: number) {
    this.K = h / 540; const LV = h > 800 ? 7 : 6, K = this.K.toFixed(2);
    const o = {type: THREE.HalfFloatType, minFilter: THREE.LinearFilter, magFilter: THREE.LinearFilter};
    this.scene = new THREE.WebGLRenderTarget(w, h, {...o, samples: 4});
    this.scene.depthTexture = new THREE.DepthTexture(w, h, THREE.FloatType);
    this.a = new THREE.WebGLRenderTarget(w, h, {...o, depthBuffer: false});
    this.b = new THREE.WebGLRenderTarget(w, h, {...o, depthBuffer: false});
    for (let i = 1; i <= LV; i++) this.mips.push(new THREE.WebGLRenderTarget(w >> i, h >> i, {...o, depthBuffer: false}));
    const px = new THREE.Vector2(1 / w, 1 / h);
    const mk = (u: Record<string, unknown>, fs: string) => new THREE.ShaderMaterial({
      uniforms: Object.fromEntries(Object.entries(u).map(([k, v]) => [k, {value: v}])), vertexShader: vs, fragmentShader: fs, depthTest: false, depthWrite: false,
    });
    this.blur = mk({tC: null, tD: null, inv: new THREE.Matrix4(), prev: new THREE.Matrix4(), px}, `
      varying vec2 vUv; uniform sampler2D tC,tD; uniform mat4 inv,prev; uniform vec2 px;
      float ign(vec2 p){return fract(52.9829189*fract(dot(p,vec2(.06711056,.00583715))));}
      void main(){
        float d = texture2D(tD,vUv).x; vec4 w = inv*vec4(vec3(vUv,d)*2.-1.,1.); w/=w.w;
        vec4 q = prev*w; vec2 v = q.w > 0. ? (vUv - (q.xy/q.w*.5+.5)) : vec2(0.);
        float l = length(v/px); if (l < 1.) { gl_FragColor = texture2D(tC,vUv); return; }
        v *= min(1., 150.*${K}/l); float j = ign(gl_FragCoord.xy); vec3 c = vec3(0.);
        for (int i=0;i<22;i++){ float k=(float(i)+j)/22.-.5; c += min(texture2D(tC, clamp(vUv+v*k,0.001,.999)).rgb, vec3(12.)); }
        gl_FragColor = vec4(c/22.,1.);
      }`);
    this.dof = mk({tC: null, tD: null, near: .1, far: 100, focus: 5, ap: 0, px}, `
      varying vec2 vUv; uniform sampler2D tC,tD; uniform float near,far,focus,ap; uniform vec2 px;
      float lin(float d){ float z=d*2.-1.; return 2.*near*far/(far+near-z*(far-near)); }
      float coc(vec2 u){ float z=lin(texture2D(tD,u).x); return clamp(ap*(1.-focus/z),-22.,22.)*${K}; }
      float ign(vec2 p){return fract(52.9829189*fract(dot(p,vec2(.06711056,.00583715))));}
      void main(){
        vec3 c0 = texture2D(tC,vUv).rgb; if (ap < .5) { gl_FragColor=vec4(c0,1.); return; }
        float c = coc(vUv); float m = max(abs(c), 0.);
        for (int i=0;i<6;i++){ float a=float(i)*1.0472; float s=coc(clamp(vUv+vec2(cos(a),sin(a))*px*14.*${K},0.,1.)); if (s<0.) m=max(m,min(-s,22.*${K})*.85); }
        if (m < 1.) { gl_FragColor=vec4(c0,1.); return; }
        float rot = ign(gl_FragCoord.xy)*6.2832; vec3 acc=c0; float w=1.;
        for (int i=0;i<52;i++){
          float r=sqrt((float(i)+.5)/52.)*m; float a=float(i)*2.39996+rot;
          vec2 u=clamp(vUv+vec2(cos(a)*.86,sin(a))*r*px,0.001,.999); float s=coc(u);
          float k = smoothstep(r-2.,r+1., s<0. ? -s : min(s, max(c,0.)+ (c>0.?2.:0.)));
          acc += min(texture2D(tC,u).rgb,vec3(10.))*k; w+=k;
        }
        gl_FragColor=vec4(acc/w,1.);
      }`);
    this.down = mk({tC: null, px: new THREE.Vector2(), th: 0}, `
      varying vec2 vUv; uniform sampler2D tC; uniform vec2 px; uniform float th;
      void main(){ vec3 c=vec3(0.); for(int x=-1;x<=1;x++)for(int y=-1;y<=1;y++){ float w=(x==0?2.:1.)*(y==0?2.:1.)/16.; c+=w*min(texture2D(tC,vUv+vec2(x,y)*px).rgb,vec3(20.)); }
        float l=max(c.r,max(c.g,c.b)); gl_FragColor=vec4(c*(th>0.? smoothstep(th*.6,th*2.2,l):1.),1.); }`);
    this.up = mk({tC: null, px: new THREE.Vector2()}, `
      varying vec2 vUv; uniform sampler2D tC; uniform vec2 px;
      void main(){ vec3 c=vec3(0.); for(int x=-1;x<=1;x++)for(int y=-1;y<=1;y++){ float w=(x==0?2.:1.)*(y==0?2.:1.)/16.; c+=w*texture2D(tC,vUv+vec2(x,y)*px*1.3).rgb; } gl_FragColor=vec4(c,1.); }`);
    this.up.blending = THREE.AdditiveBlending; this.up.transparent = true;
    this.comp = mk({tC: null, tB: null, tB2: null, t: 0, bloom: .5, exposure: 1, ca: 1, fade: 1, asp: w / h}, `
      varying vec2 vUv; uniform sampler2D tC,tB,tB2; uniform float t,bloom,exposure,ca,fade,asp;
      float h(vec2 p){ vec3 q=fract(vec3(p.xyx)*.1031); q+=dot(q,q.yzx+33.33); return fract((q.x+q.y)*q.z); }
      vec3 aces(vec3 x){ return clamp((x*(2.51*x+.03))/(x*(2.43*x+.59)+.14),0.,1.); }
      void main(){
        vec2 c=vUv-.5; float r2=dot(c*vec2(1.,1./asp*1.2),c); vec2 u=.5+c*(1.-.018+.075*r2);
        vec2 d=c*r2*.012*ca;
        vec3 col=vec3(texture2D(tC,u+d).r,texture2D(tC,u).g,texture2D(tC,u-d).b);
        col += texture2D(tB,u).rgb*bloom*.16;
        vec3 an=vec3(0.); for(int i=-4;i<=4;i++) an+=texture2D(tB2,u+vec2(float(i)*.035,0.)).rgb*(1.-abs(float(i))/5.); col+=an*vec3(1.,.55,.3)*bloom*.006;
        col*=exposure*(1.-smoothstep(.12,.62,dot(c*vec2(.95,1.),c)*1.5)*.75);
        { float l=max(dot(col,vec3(.25,.6,.15)),1e-4); vec3 a=aces(col); float al=aces(vec3(l)).g; col=mix(a,min(col*al/l,vec3(1.)),.3); } col=pow(col,vec3(1./2.2));
        col=mix(vec3(dot(col,vec3(.3,.59,.11))),col,1.06);
        float g=h(gl_FragCoord.xy+fract(t*7.31)*917.)-.5; col+=g*.032*(1.-.5*col.g);
        gl_FragColor=vec4(col*fade,1.);
      }`);
    this.sc.add(this.tri); this.tri.frustumCulled = false;
  }

  pass(m: THREE.ShaderMaterial, to: THREE.WebGLRenderTarget | null, clear = true) {
    this.tri.material = m; this.r.setRenderTarget(to); this.r.autoClear = clear; this.r.render(this.sc, this.cam); this.r.autoClear = true;
  }

  render(sc: THREE.Scene, cam: THREE.PerspectiveCamera, prevVP: THREE.Matrix4, o: {focus: number; ap: number; t: number; bloom: number; exposure: number; ca: number; fade: number}) {
    this.r.setRenderTarget(this.scene); this.r.render(sc, cam);
    const D = this.scene.depthTexture, vp = new THREE.Matrix4().multiplyMatrices(cam.projectionMatrix, cam.matrixWorldInverse);
    const u = this.dof.uniforms; u.tC.value = this.scene.texture; u.tD.value = D; u.near.value = cam.near; u.far.value = cam.far; u.focus.value = o.focus; u.ap.value = o.ap;
    this.pass(this.dof, this.a);
    const v = this.blur.uniforms; v.tC.value = this.a.texture; v.tD.value = D; v.inv.value.copy(vp).invert(); v.prev.value.copy(prevVP);
    this.pass(this.blur, this.b);
    let src = this.b; const dn = this.down.uniforms, up = this.up.uniforms;
    this.mips.forEach((m, i) => { dn.tC.value = src.texture; dn.px.value.set(1 / src.width, 1 / src.height); dn.th.value = i === 0 ? .8 : 0; this.pass(this.down, m); src = m; });
    for (let i = this.mips.length - 1; i > 0; i--) { const m = this.mips[i]; up.tC.value = m.texture; up.px.value.set(1 / m.width, 1 / m.height); this.pass(this.up, this.mips[i - 1], false); }
    const c = this.comp.uniforms; c.tC.value = this.b.texture; c.tB.value = this.mips[0].texture; c.tB2.value = this.mips[this.mips.length - 3].texture;
    c.t.value = o.t; c.bloom.value = o.bloom; c.exposure.value = o.exposure; c.ca.value = o.ca; c.fade.value = o.fade;
    this.pass(this.comp, null);
  }
}
