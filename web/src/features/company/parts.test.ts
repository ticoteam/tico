import { describe, expect, it } from 'vitest';
import { usd, usdShort } from './parts';

describe('company parts currency and number formatting', () => {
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
