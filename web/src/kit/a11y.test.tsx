// Accessibility invariants for core kit primitives using axe-core directly (single devDep across Vitest and Playwright).
import { cleanup, render } from '@testing-library/react';
import axe from 'axe-core';
import { afterEach, describe, expect, it } from 'vitest';
import { Button } from './Button';
import { Combobox } from './Combobox';
import { Dialog } from './Dialog';
import { Menu, MenuItem } from './Menu';
import { Popover } from './Popover';
import { Select } from './Select';
import { Tabs } from './Tabs';
import { Tooltip } from './Tooltip';

afterEach(cleanup);

async function expectAccessible(container: HTMLElement) {
  const result = await axe.run(container, {
    rules: {
      // jsdom has no computed layout/color painting; contrast is checked in real Chromium via web/e2e/ui-health.ts.
      'color-contrast': { enabled: false },
      region: { enabled: false },
    },
  });
  const violations = result.violations.map((v) => `${v.id}: ${v.help}`);
  expect(violations).toEqual([]);
}

describe('kit primitives a11y (axe-core)', () => {
  it('Button has no axe violations', async () => {
    const { container } = render(<Button variant="primary">Save changes</Button>);
    await expectAccessible(container);
  });

  it('Dialog has no axe violations', async () => {
    const { baseElement } = render(
      <Dialog open onOpenChange={() => undefined} title="Archive project" description="You can restore it later." actions={<Button>Done</Button>}>
        <p>Archived projects leave the active list.</p>
      </Dialog>,
    );
    await expectAccessible(baseElement);
  });

  it('Popover has no axe violations', async () => {
    const { baseElement } = render(
      <Popover className="pop-test" open onOpenChange={() => undefined} label="Details" trigger={<Button>Details</Button>}>
        <p>Status information</p>
      </Popover>,
    );
    await expectAccessible(baseElement);
  });

  it('Menu has no axe violations', async () => {
    const { container } = render(
      <Menu trigger={<Button>Actions</Button>}>
        <MenuItem label="Rename" onSelect={() => undefined} />
        <MenuItem label="Archive" onSelect={() => undefined} />
      </Menu>,
    );
    await expectAccessible(container);
  });

  it('Tabs has no axe violations', async () => {
    const { container } = render(
      <Tabs
        label="Views"
        value="all"
        onValueChange={() => undefined}
        tabs={[
          { value: 'all', label: 'All' },
          { value: 'open', label: 'Open' },
        ]}
      />,
    );
    await expectAccessible(container);
  });

  it('Select has no axe violations', async () => {
    const { container } = render(
      <Select
        label="Team"
        value="eng"
        onValueChange={() => undefined}
        options={[
          { value: 'eng', label: 'Engineering' },
          { value: 'ops', label: 'Operations' },
        ]}
      />,
    );
    await expectAccessible(container);
  });

  it('Tooltip has no axe violations', async () => {
    const { container } = render(
      <Tooltip label="Keyboard shortcut">
        <Button>Help</Button>
      </Tooltip>,
    );
    await expectAccessible(container);
  });

  it('Combobox has no axe violations', async () => {
    const { container } = render(
      <Combobox
        label="Owner"
        value="dana"
        onValueChange={() => undefined}
        items={[
          { value: 'dana', label: 'Dana' },
          { value: 'alex', label: 'Alex' },
        ]}
      />,
    );
    await expectAccessible(container);
  });
});
