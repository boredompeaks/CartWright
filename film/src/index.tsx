import {Composition, registerRoot} from 'remotion';
import {Film} from './Film';
import {FILM_SECONDS} from './time';

registerRoot(() => (
  <>
    <Composition id="CartwrightFilm" component={Film} width={1920} height={1080} fps={30} durationInFrames={Math.round(FILM_SECONDS * 30)} defaultProps={{sound: true}} />
    <Composition id="Draft" component={Film} width={960} height={540} fps={15} durationInFrames={Math.floor(FILM_SECONDS * 15)} defaultProps={{sound: false}} />
  </>
));
