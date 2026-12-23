import { fireEvent, render, screen } from '@testing-library/react';
import { useState } from 'react';
import { expect, it } from 'vitest';
import { Segmented } from './Segmented';

const OPTIONS = [
  { value: '', label: 'Default' },
  { value: 'high', label: 'High' },
];

it('shows an option with an empty value as on, and hands back that empty value when it is pressed', () => {
  const picked: string[] = [];
  function Held() {
    const [value, setValue] = useState('');
    return <Segmented label="Effort" options={OPTIONS} value={value} onValueChange={(v) => (picked.push(v), setValue(v))} />;
  }
  render(<Held />);
  const on = () => screen.getAllByRole('button').filter((b) => b.getAttribute('aria-pressed') === 'true').map((b) => b.textContent);
  expect(on()).toEqual(['Default']);
  fireEvent.click(screen.getByRole('button', { name: 'High' }));
  expect(on()).toEqual(['High']);
  fireEvent.click(screen.getByRole('button', { name: 'Default' }));
  expect(on()).toEqual(['Default']);
  // pressing the one that is on keeps it on
  fireEvent.click(screen.getByRole('button', { name: 'Default' }));
  expect(picked).toEqual(['high', '']);
});
