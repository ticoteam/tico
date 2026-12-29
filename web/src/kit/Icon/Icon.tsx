import { ICONS as base, type Shape } from './icons';

const ICONS = {
  ...base,
  graph: [['path',{d:'M10 3h4v4h-4zM3 17h5v4H3zM16 17h5v4h-5zM12 7v5M5.5 17v-5h13v5'}]],
  fleet: [['path', { d: 'M3 10 12 3l9 7v10a1 1 0 0 1-1 1h-5v-7H9v7H4a1 1 0 0 1-1-1Z' }]],
  orbit: [['circle', { cx: '12', cy: '12', r: '3' }], ['path', { d: 'M3 11a9 9 0 0 1 15-5l2 2m0-5v5h-5m6 5a9 9 0 0 1-15 5l-2-2m0 5v-5h5' }]],
  target: [['circle', { cx: '12', cy: '12', r: '9' }], ['circle', { cx: '12', cy: '12', r: '5' }], ['circle', { cx: '12', cy: '12', r: '1' }]],
} as const satisfies Record<string, readonly Shape[]>;

export type IconName = keyof typeof ICONS;

export type IconProps = {
  name: IconName;
  /** Only when the icon stands alone and means something; otherwise it is hidden from screen readers. */
  label?: string;
  className?: string;
};

/** The mock's stroke icon on its 24 grid. Size and stroke come from `.ico` and the part it sits in (parts.css). */
export function Icon({ name, label, className }: IconProps) {
  const a11y = label ? { role: 'img', 'aria-label': label } : { 'aria-hidden': true as const };
  return (
    <svg
      className={className ? `ico ${className}` : 'ico'}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeLinecap="round"
      strokeLinejoin="round"
      {...a11y}
    >
      {ICONS[name].map(([Tag, attrs], i) => (
        <Tag key={i} {...attrs} />
      ))}
    </svg>
  );
}
