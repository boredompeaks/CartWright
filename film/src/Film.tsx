import {useEffect, useLayoutEffect, useRef, useState} from 'react';
import {AbsoluteFill, Audio, cancelRender, continueRender, delayRender, staticFile, useCurrentFrame, useVideoConfig} from 'remotion';
import {World} from './world';

export const Film: React.FC<{sound?: boolean}> = ({sound = true}) => {
  const frame = useCurrentFrame(), {fps, width, height} = useVideoConfig();
  const ref = useRef<HTMLCanvasElement>(null), world = useRef<World | null>(null), [ready, setReady] = useState(false);
  const [handle] = useState(() => delayRender('building the world', {timeoutInMilliseconds: 240000}));

  useEffect(() => {
    (async () => {
      const mono = new FontFace('FilmMono', `url(${staticFile('fonts/mono-500.woff')})`);
      (document.fonts as unknown as Set<FontFace>).add(await mono.load());
      const w = new World(ref.current!, width, height);
      await w.init();
      world.current = w;
      setReady(true);
    })().catch(cancelRender);
  }, [width, height]);

  // The world is a pure function of time, so any frame can be drawn on its own.
  useLayoutEffect(() => {
    if (!ready) return;
    world.current!.render(frame / fps);
    continueRender(handle);
  }, [frame, fps, ready, handle]);

  return (
    <AbsoluteFill style={{backgroundColor: '#000'}}>
      <canvas ref={ref} width={width} height={height} style={{width: '100%', height: '100%'}} />
      {sound ? <Audio src={staticFile('soundtrack.wav')} /> : null}
    </AbsoluteFill>
  );
};
