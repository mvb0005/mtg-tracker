// Telling the person holding the cards, who isn't looking at the screen: a short buzz for a card that counted, a long
// broken one for a card that can't be named. An iPhone has no navigator.vibrate, so there it is a high blip or two low
// ones. The page shows a flash of colour either way. Tested by tests/js/scan-session.test.mjs.

const BUZZ = { add: 60, fail: [220, 90, 220] };
const TONES = { add: [[1050, 0, 0.09]], fail: [[230, 0, 0.16], [230, 0.24, 0.16]] }; // Hz, start and length in seconds

export function signals({ navigator, AudioContext }) {
  const buzzes = typeof navigator.vibrate === 'function';
  let sound = null;
  return {
    // Call it from a tap: a browser won't make a sound before one.
    ready() {
      if (buzzes || !AudioContext) return;
      sound ??= new AudioContext();
      sound.resume();
    },
    give(kind) {
      if (buzzes) {
        navigator.vibrate(BUZZ[kind]);
        return 'buzz';
      }
      if (!sound) return 'none';
      for (const [hertz, start, seconds] of TONES[kind]) {
        const tone = sound.createOscillator();
        const volume = sound.createGain();
        tone.frequency.value = hertz;
        volume.gain.value = 0.2;
        tone.connect(volume).connect(sound.destination);
        tone.start(sound.currentTime + start);
        tone.stop(sound.currentTime + start + seconds);
      }
      return 'sound';
    },
  };
}
