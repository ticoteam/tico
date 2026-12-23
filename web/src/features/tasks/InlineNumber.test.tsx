import { fireEvent, render, screen } from '@testing-library/react';
import { useState } from 'react';
import { expect, test } from 'vitest';
import { InlineNumber } from './InlineNumber';

const seen: Array<number | undefined> = [];
function Held({ start, most }: { start: number; most?: boolean }) {
  const [n, setN] = useState<number | undefined>(start);
  return (
    <InlineNumber
      label="Hours"
      min={0.5}
      max={most ? 5 : undefined}
      step={most ? 1 : 'any'}
      value={n}
      onChange={(next) => {
        seen.push(next);
        if (next) setN(next);
      }}
    />
  );
}
const box = () => screen.getByRole<HTMLInputElement>('spinbutton', { name: 'Hours' });
const type = (...words: string[]) => words.forEach((value) => fireEvent.change(box(), { target: { value } }));

test('half an hour can be typed one key at a time, and an emptied field shows the kept number once left', () => {
  render(<Held start={4} />);
  seen.length = 0;
  type('', '0');
  expect(box().value).toBe('0');
  type('0.5');
  expect(box().value).toBe('0.5');
  expect(seen).toEqual([undefined, 0.5]);
  type('');
  expect(box().value).toBe('');
  fireEvent.blur(box());
  expect(box().value).toBe('0.5');
});

test('a number over the most is held to it, and a whole number stays whole', () => {
  render(<Held start={2} most />);
  seen.length = 0;
  type('9', '3.4');
  expect(seen).toEqual([5, 3]);
  fireEvent.blur(box());
  expect(box().value).toBe('3');
});
