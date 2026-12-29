// node tools/stills.mjs <scale> <outDir> t1 t2 ...   quick look at moments of the film
import {bundle} from '@remotion/bundler';
import {openBrowser, renderStill, selectComposition} from '@remotion/renderer';
import {mkdirSync} from 'node:fs';
const [scale, out, ...ts] = process.argv.slice(2);
mkdirSync(out, {recursive: true});
const serveUrl = await bundle({entryPoint: 'src/index.tsx'});
const chromiumOptions = {gl: 'swangle'}, browserExecutable = process.env.FILM_BROWSER ?? null;
const inputProps = {sound: false};
const puppeteerInstance = await openBrowser('chrome', {chromiumOptions, browserExecutable});
const composition = await selectComposition({serveUrl, id: 'CartwrightFilm', inputProps, puppeteerInstance});
Object.assign(composition, {width: Math.round(1920 * scale), height: Math.round(1080 * scale)});
const q = [...ts];
await Promise.all([0, 1, 2].map(async () => {
  while (q.length) {
    const t = q.shift(), a = Date.now();
    await renderStill({composition, serveUrl, inputProps, puppeteerInstance, frame: Math.round(t * 30), output: `${out}/${Number(t).toFixed(2).padStart(5, '0')}.jpg`, imageFormat: 'jpeg', timeoutInMilliseconds: 240000, onBrowserLog: (l) => l.type === 'error' && console.log(l.text)});
    console.log(t, Date.now() - a);
  }
}));
await puppeteerInstance.close({silent: true});
