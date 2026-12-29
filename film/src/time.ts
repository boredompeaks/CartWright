import E from './events.json';
import {smoother, prog} from './util';

/**
 * The beats in events.json are scene time. "holds" are [from, to, extra seconds]: the scene slows down (or, when
 * negative, speeds up) between two beats so a line can be read, without a cut and without moving any other beat.
 */
export const toFilm = (t: number) => t + E.holds.reduce((a, [p, q, x]) => a + x * smoother(prog(t, p, q)), 0);

export const toScene = (film: number) => {
  let a = 0, b = E.duration + 1;
  for (let i = 0; i < 40; i++) { const m = (a + b) / 2; if (toFilm(m) < film) a = m; else b = m; }
  return (a + b) / 2;
};

export const FILM_SECONDS = Math.round(toFilm(E.duration) * 30) / 30;
