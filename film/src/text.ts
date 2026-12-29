import * as opentype from 'opentype.js';
import {staticFile} from 'remotion';
import * as THREE from 'three';
import {mergeGeometries} from 'three/examples/jsm/utils/BufferGeometryUtils.js';

export type Fonts = {black: opentype.Font; bold: opentype.Font; mono: opentype.Font};

const load = async (f: string) =>
  opentype.parse(await (await fetch(staticFile(`fonts/${f}`))).arrayBuffer());

export const loadFonts = async (): Promise<Fonts> => {
  const [black, bold, mono] = await Promise.all([load('inter-900.woff'), load('inter-700.woff'), load('mono-500.woff')]);
  return {black, bold, mono};
};

type Glyph = {ch: string; shapes: THREE.Shape[]; x: number; w: number};

/** Lay a string out at a cap height, in metres. */
export const layout = (font: opentype.Font, str: string, cap: number, track = 0) => {
  const capUnits = (font.tables.os2 as {sCapHeight?: number}).sCapHeight || font.unitsPerEm * 0.72;
  const k = cap / capUnits;
  const out: Glyph[] = [];
  let x = 0;
  const gs = font.stringToGlyphs(str);
  gs.forEach((g, i) => {
    const sp = new THREE.ShapePath();
    for (const c of g.path.commands) {
      if (c.type === 'M') sp.moveTo(c.x * k, c.y * k);
      else if (c.type === 'L') sp.lineTo(c.x * k, c.y * k);
      else if (c.type === 'Q') sp.quadraticCurveTo(c.x1 * k, c.y1 * k, c.x * k, c.y * k);
      else if (c.type === 'C') sp.bezierCurveTo(c.x1 * k, c.y1 * k, c.x2 * k, c.y2 * k, c.x * k, c.y * k);
    }
    const w = (g.advanceWidth ?? 0) * k;
    out.push({ch: str[i], shapes: sp.subPaths.length ? sp.toShapes(false) : [], x, w});
    x += w + track * cap + (i < gs.length - 1 ? font.getKerningValue(g, gs[i + 1]) * k : 0);
  });
  return {glyphs: out, width: x - track * cap};
};

export type TextOpts = {cap: number; depth?: number; track?: number; align?: 'l' | 'c' | 'r'; bevel?: number; curve?: number};

export const letterGeos = (font: opentype.Font, str: string, o: TextOpts) => {
  const {glyphs, width} = layout(font, str, o.cap, o.track ?? 0);
  const ox = o.align === 'l' ? 0 : o.align === 'r' ? -width : -width / 2;
  const depth = o.depth ?? o.cap * 0.25;
  const b = o.bevel ?? Math.min(o.cap * 0.02, depth * 0.3);
  const letters = glyphs.filter((g) => g.shapes.length).map((g) => {
    const geo: THREE.BufferGeometry = depth > 0
      ? new THREE.ExtrudeGeometry(g.shapes, {depth: depth - 2 * b, curveSegments: o.curve ?? 6, bevelEnabled: b > 0, bevelSize: b, bevelOffset: -b, bevelThickness: b, bevelSegments: 2})
      : new THREE.ShapeGeometry(g.shapes, o.curve ?? 5);
    if (depth > 0) geo.translate(0, 0, -depth / 2);
    return {ch: g.ch, geo, x: g.x + ox, w: g.w};
  });
  return {letters, width};
};

/** One merged mesh for a whole string; baseline at y=0. */
export const textGeo = (font: opentype.Font, str: string, o: TextOpts) => {
  const {letters} = letterGeos(font, str, o);
  return mergeGeometries(letters.map((l) => l.geo.translate(l.x, 0, 0)))!;
};

export const textMesh = (font: opentype.Font, str: string, mat: THREE.Material, o: TextOpts) => {
  const m = new THREE.Mesh(textGeo(font, str, o), mat);
  m.castShadow = (o.depth ?? 1) > 0;
  return m;
};

/** A group with one mesh per letter, each centred on its own pivot. */
export const letterGroup = (font: opentype.Font, str: string, mat: THREE.Material, o: TextOpts) => {
  const g = new THREE.Group();
  for (const l of letterGeos(font, str, o).letters) {
    const m = new THREE.Mesh(l.geo.translate(-l.w / 2, -o.cap / 2, 0), mat);
    m.position.set(l.x + l.w / 2, o.cap / 2, 0);
    m.userData.home = m.position.clone();
    m.castShadow = true;
    g.add(m);
  }
  return g;
};
