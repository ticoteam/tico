import { render } from '@testing-library/react';
import { useImperativeHandle, type Ref } from 'react';
import { describe, expect, it, vi } from 'vitest';
import { Rows } from './parts';

/* Rows past 100: the virtual list draws only what is in view, so an opened row is scrolled to. Sample rows only. */

const asked = vi.hoisted(() => [] as string[]);
vi.mock('@/kit/VirtualList', () => ({
  VirtualList: ({ ref, items, getKey }: { ref?: Ref<unknown>; items: unknown[]; getKey: (x: unknown) => string }) => {
    useImperativeHandle(ref, () => ({ scrollToKey: (key: string) => (asked.push(key), items.some((x) => getKey(x) === key)) }));
    return null;
  },
}));

const rows = (n: number) => Array.from({ length: n }, (_, i) => `r${i}`);
const draw = (x: string) => <p key={x}>{x}</p>;

describe('Rows', () => {
  it('scrolls a long group to the opened row once, and not again when more rows arrive', () => {
    asked.length = 0;
    const view = render(<Rows label="Today" items={rows(150)} getKey={(x) => x} draw={draw} open="r120" />);
    view.rerender(<Rows label="Today" items={rows(200)} getKey={(x) => x} draw={draw} open="r120" />);
    expect(asked).toEqual(['r120']);
    view.rerender(<Rows label="Today" items={rows(200)} getKey={(x) => x} draw={draw} open="r180" />);
    expect(asked).toEqual(['r120', 'r180']);
  });
});
