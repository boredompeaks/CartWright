import {Composition, registerRoot} from 'remotion';
import E from './events.json';
import {Film} from './Film';

registerRoot(() => (
  <>
    <Composition id="CartwrightFilm" component={Film} width={1920} height={1080} fps={30} durationInFrames={E.duration * 30} defaultProps={{sound: true}} />
    <Composition id="Draft" component={Film} width={960} height={540} fps={15} durationInFrames={E.duration * 15} defaultProps={{sound: false}} />
  </>
));
