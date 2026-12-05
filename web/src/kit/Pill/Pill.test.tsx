import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { Pill } from './Pill';

describe('Pill', () => {
  it('is a grey outline, or a flag one step up', () => {
    render(
      <>
        <Pill>Blocks Launch</Pill>
        <Pill flag>Offline</Pill>
      </>,
    );
    expect(screen.getByText('Blocks Launch').className).toBe('pill');
    expect(screen.getByText('Offline').className).toBe('pill pill-flag');
  });
});
