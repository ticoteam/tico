// The thread icons: placeholders from the chat-first mock (tico-chat-first-t1.html, its `G` set), on the kit's 24 grid
// and in its shape format (kit/Icon/icons.ts). The hand-drawn set replaces these drawings here, name for name; words.json
// names the first group, and the six plain shapes are what a thread no word matches gets (rules.ts).
import type { Shape } from '@/kit/Icon/icons';

export const GLYPHS = {
  bug: [['rect', { x: '7', y: '7', width: '10', height: '13', rx: '5' }], ['path', { d: 'M12 7V4M4 13h3M17 13h3M5 8l2.5 2M19 8l-2.5 2' }]],
  rocket: [['path', { d: 'M12 3c4 2 6 6 5 11l-3 3h-4l-3-3c-1-5 1-9 5-11z' }], ['circle', { cx: '12', cy: '10', r: '2' }], ['path', { d: 'M9 19l-2 2M15 19l2 2' }]],
  plane: [['path', { d: 'M10.5 13.5 3 11l1.5-1.5 7.5.5 5-5c1-1 2.5-1 3 0s0 2-1 3l-5 5 .5 7.5L13 22l-2.5-7.5z' }]],
  pin: [['path', { d: 'M12 21s-6-6-6-11a6 6 0 0 1 12 0c0 5-6 11-6 11z' }], ['circle', { cx: '12', cy: '10', r: '2' }]],
  people: [['circle', { cx: '9', cy: '8', r: '3.5' }], ['path', { d: 'M2.5 20c.8-3.5 3.4-5.5 6.5-5.5s5.7 2 6.5 5.5' }], ['path', { d: 'M16 4.5a3.5 3.5 0 0 1 0 7M18 14.8c2 .7 3.2 2.5 3.6 5.2' }]],
  money: [['rect', { x: '2.5', y: '6', width: '19', height: '12', rx: '2' }], ['circle', { cx: '12', cy: '12', r: '2.5' }]],
  chart: [['path', { d: 'M4 20V10M10 20V4M16 20v-7M22 20H2' }]],
  server: [['rect', { x: '3', y: '4', width: '18', height: '7', rx: '2' }], ['rect', { x: '3', y: '13', width: '18', height: '7', rx: '2' }], ['path', { d: 'M7 7.5h.01M7 16.5h.01' }]],
  gauge: [['path', { d: 'M4 18a8 8 0 1 1 16 0' }], ['path', { d: 'm12 18 4-6' }]],
  phone: [['rect', { x: '7', y: '2', width: '10', height: '20', rx: '2.5' }], ['path', { d: 'M11 18h2' }]],
  mail: [['rect', { x: '3', y: '5', width: '18', height: '14', rx: '2' }], ['path', { d: 'm3 7 9 6 9-6' }]],
  cal: [['rect', { x: '3', y: '5', width: '18', height: '16', rx: '2' }], ['path', { d: 'M3 10h18M8 3v4M16 3v4' }]],
  scale: [['path', { d: 'M12 3v18M7 21h10M5 7h14M5 7l-3 7a3 3 0 0 0 6 0zM19 7l-3 7a3 3 0 0 0 6 0z' }]],
  home: [['path', { d: 'M3 11 12 3l9 8v10H3z' }], ['path', { d: 'M9 21v-6h6v6' }]],
  code: [['path', { d: 'm8 8-5 4 5 4M16 8l5 4-5 4M14 4l-4 16' }]],
  flask: [['path', { d: 'M9 3h6M10 3v6l-5 9a2 2 0 0 0 2 3h10a2 2 0 0 0 2-3l-5-9V3' }]],
  doc: [['path', { d: 'M6 3h9l4 4v14H6z' }], ['path', { d: 'M14 3v5h5' }]],
  circle: [['circle', { cx: '12', cy: '12', r: '6.5' }]],
  tri: [['path', { d: 'M12 5 19.5 18h-15z' }]],
  square: [['rect', { x: '6', y: '6', width: '12', height: '12', rx: '2' }]],
  hex: [['path', { d: 'M12 4l7 4v8l-7 4-7-4V8z' }]],
  diamond: [['path', { d: 'M12 4l8 8-8 8-8-8z' }]],
  star: [['path', { d: 'm12 4 2.4 5 5.6.7-4.1 3.8 1 5.5L12 16.4 7.1 19l1-5.5L4 9.7 9.6 9z' }]],
} satisfies Record<string, readonly Shape[]>;

export type Glyph = keyof typeof GLYPHS;

/** The shapes a thread no word matches draws, picked by its id. */
export const SHAPES = ['circle', 'tri', 'square', 'hex', 'diamond', 'star'] as const satisfies readonly Glyph[];
/** Their hues, picked by its id too. */
export const HUES = [0, 30, 45, 100, 140, 180, 210, 260, 300, 340] as const;
