/* The call voice draws the same soft corners as the resting Dot. */
import { clamp, f } from '@/motion';

/** --r-blob, --r-blob-2, --r-blob-3 as eight numbers each (percent). */
export const BLOB = [
  [43, 57, 55, 45, 38, 44, 56, 62],
  [56, 44, 42, 58, 52, 58, 42, 48],
  [47, 53, 60, 40, 44, 40, 60, 56],
] as const;

/** The eight radius parts while a voice has the floor (DS.js L141-142): mostly the size, a little the shape. */
export function voiceRadius(s: number, m: number): string {
  const p = 0.5 + 0.5 * Math.sin(s * 1.9);
  const br = BLOB[0].map((b, i) => `${f(b + m * ((BLOB[1][i]! - b) * p + (BLOB[2][i]! - b) * (1 - p)))}%`);
  return `${br.slice(0, 4).join(' ')}/${br.slice(4).join(' ')}`;
}

/** The mock's voice with no sound: syllables inside phrases, with gaps (DS.js L34). For the gallery and tests. */
export const voice = (t: number): number => {
  const s = t / 1000;
  const syl = 0.5 + 0.5 * Math.sin(s * 13.1 + Math.sin(s * 3.3) * 1.7);
  const phr = clamp(0.62 + 0.5 * Math.sin(s * 2.1 + 1.2) + 0.25 * Math.sin(s * 0.83));
  const gate = clamp((Math.sin(s * 1.37 - 0.4) + 0.82) * 3);
  return clamp(syl * 0.75 * phr + phr * 0.25) * gate;
};

/** What the Dot follows: the same level, averaged over the last 180ms, so it never jitters (DS.js L35). */
export const smooth =
  (sig: (t: number) => number) =>
  (t: number): number =>
    (sig(t) + sig(t - 45) + sig(t - 90) + sig(t - 135) + sig(t - 180)) / 5;
