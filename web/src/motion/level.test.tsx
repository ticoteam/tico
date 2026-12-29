import { afterEach, describe, expect, it } from 'vitest';
import './level';

describe('window focus motion pause', () => {
  afterEach(() => {
    window.dispatchEvent(new Event('focus'));
  });

  it('toggles data-unfocused on window blur and focus', () => {
    window.dispatchEvent(new Event('blur'));
    expect(document.documentElement.hasAttribute('data-unfocused')).toBe(true);

    window.dispatchEvent(new Event('focus'));
    expect(document.documentElement.hasAttribute('data-unfocused')).toBe(false);
  });
});
