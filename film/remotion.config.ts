import {Config} from '@remotion/cli/config';

Config.setChromiumOpenGlRenderer('swangle');
Config.setVideoImageFormat('jpeg');
Config.setJpegQuality(95);
Config.setCrf(17);
Config.setDelayRenderTimeoutInMilliseconds(240000);
