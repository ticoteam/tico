import { describe, expect, it } from 'vitest';
import { amount, usd, usdShort } from './parts';

describe('company parts currency and number formatting', () => {
  it('formats negative currency with minus before the symbol and avoids -0', () => {
    expect(amount(-500, '$')).toBe('−$500');
    expect(amount(-500, '€')).toBe('−€500');
    expect(amount(-500, '£')).toBe('−£500');
    expect(amount(-0, '$')).toBe('$0');
    expect(amount(-0.04, '%')).toBe('0%');
    expect(amount(-0.04, '$')).toBe('$0');
    expect(amount(-12.5, '%')).toBe('−12.5%');
    expect(amount(1200, '$')).toBe('$1,200');
  });

  it('formats negative and -0 values in usd and usdShort', () => {
    expect(usd(-500)).toBe('−$500');
    expect(usd(-0)).toBe('$0');
    expect(usd(-0.4)).toBe('$0');
    expect(usdShort(-500)).toBe('−$500');
    expect(usdShort(-0.4)).toBe('$0');
    expect(usdShort(-48_000)).toBe('−$48k');
    expect(usdShort(-310_000_000)).toBe('−$310M');
    expect(usdShort(-2_400_000_000)).toBe('−$2.4B');
  });
});
