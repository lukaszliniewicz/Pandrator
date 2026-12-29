/*
 * The recordings that Pandrator takes, as pandrator/logic/source_media.py
 * has them; tests/test_source_media_page_types.py compares the two.
 */
const VIDEO = '3gp avi flv m2ts m4v mkv mov mp4 mpeg mpg ogv ts webm wmv'.split(
  ' '
);
const AUDIO = 'aac aif aiff amr flac m4a mka mp3 oga ogg opus wav wma'.split(
  ' '
);

const extension = (name: string) =>
  name.trim().toLowerCase().split('.').at(-1) ?? '';

/** Takes a file name, or only its type, with or without the point. */
export const isVideoName = (name: string) => VIDEO.includes(extension(name));
export const isAudioName = (name: string) => AUDIO.includes(extension(name));

const chooser = (kind: string, types: string[]) =>
  [`${kind}/*`, ...types.map((type) => `.${type}`)].join(',');

/** For the file dialog, which does not know every one of them by itself. */
export const ACCEPT_VIDEO = chooser('video', VIDEO);
export const ACCEPT_RECORDINGS = `${chooser('audio', AUDIO)},${ACCEPT_VIDEO}`;
