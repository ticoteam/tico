import { render } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { BarChart } from './Chart';

describe('BarChart', () => {
  const lastLabel = (points: number[]) => {
    const { container } = render(<BarChart points={points} width={640} max={4000} ticks={[]} fmt={(v) => `$${v}`} xLabels={[]} label="Spend by day" />);
    const bars = [...container.querySelectorAll('rect.cbar')];
    const top = (i: number) => Number(bars.at(i)!.getAttribute('y'));
    return { y: Number(container.querySelector('text.lbl')!.getAttribute('y')), own: top(-1), before: top(-2) };
  };

  it('sets the last bar’s figure right above it, though the bar before is taller', () => {
    const { y, own } = lastLabel([1900, 3900, 2800, 1500, 1700, 2800, 683]);
    expect(y).toBeCloseTo(own - 6, 1);
  });

  it('lifts the figure clear of taller bars it reaches back over', () => {
    const { y, before } = lastLabel([...Array.from({ length: 29 }, () => 2800), 683]);
    expect(y).toBeCloseTo(before - 6, 1);
  });

  const lastDate = (days: number) => {
    const xLabels = [[0, 'Dec 1'] as const, [days - 1, 'Dec 22'] as const];
    const { container } = render(<BarChart points={Array<number>(days).fill(100)} width={350} max={200} ticks={[]} fmt={(v) => `$${v}`} xLabels={xLabels} label="Spend by day" />);
    return [...container.querySelectorAll('text')].at(-1)!;
  };

  it('keeps a week’s last date under its own bar, clear of the date before', () => {
    expect(lastDate(7).getAttribute('text-anchor')).toBe('middle');
  });

  it('ends a month’s last date with its bar, inside the chart', () => {
    expect(lastDate(30).getAttribute('text-anchor')).toBe('end');
  });
});
