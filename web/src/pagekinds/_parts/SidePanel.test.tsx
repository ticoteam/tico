import { render, screen } from '@testing-library/react';
import { useEffect } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { PanelHost, PanelSlot, usePagePanelOpen } from './SidePanel';

const mounted = vi.fn();
function Child() {
  useEffect(() => mounted(), []);
  return <p>Webhook</p>;
}

function Shell({ open, hosts = true }: { open: boolean; hosts?: boolean }) {
  const panel = usePagePanelOpen();
  return (
    <>
      <main>{open && <PanelSlot><Child /></PanelSlot>}</main>
      {hosts && panel && <PanelHost />}
    </>
  );
}

beforeEach(() => mounted.mockClear());

describe('PanelSlot', () => {
  it('mounts a panel once, in the place the shell gives it', () => {
    const { rerender } = render(<Shell open={false} />);
    rerender(<Shell open />);
    expect(screen.getByText('Webhook').closest('.pk-panel-host')).toBeTruthy();
    expect(mounted).toHaveBeenCalledTimes(1);
    rerender(<Shell open={false} />);
    expect(document.querySelector('.pk-panel-host')).toBeNull();
  });

  it('draws the panel inside the page when the shell gives no place', () => {
    render(<Shell open hosts={false} />);
    expect(screen.getByText('Webhook').closest('main')).toBeTruthy();
    expect(mounted).toHaveBeenCalledTimes(1);
  });
});
