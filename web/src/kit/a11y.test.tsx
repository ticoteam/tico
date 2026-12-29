// Accessibility invariants for core kit primitives using axe-core directly (single devDep across Vitest and Playwright).
import { cleanup, render } from '@testing-library/react';
import axe from 'axe-core';
import { afterEach, expect, it } from 'vitest';
import { Button } from './Button';
import { Combobox } from './Combobox';
import { Dialog } from './Dialog';
import { Menu, MenuItem } from './Menu';
import { Popover } from './Popover';
import { Select } from './Select';
import { Tabs } from './Tabs';
import { Tooltip } from './Tooltip';

async function expectAccessible(root: HTMLElement) {
  const result = await axe.run(root, {
    rules: {
      // jsdom has no computed layout/color painting; contrast is checked in real Chromium via web/e2e/ui-health.ts.
      'color-contrast': { enabled: false },
      region: { enabled: false },
    },
  });
  expect(result.violations.map((v) => `${v.id}: ${v.help}`)).toEqual([]);
}

afterEach(cleanup);

// One page holding the primitives, checked in one axe run: each run walks the whole tree it is given.
it('kit primitives have no axe violations', async () => {
  const { baseElement } = render(
    <>
      <Button variant="primary">Save changes</Button>
      <Popover className="pop-test" open onOpenChange={() => undefined} label="Details" trigger={<Button>Details</Button>}>
        <p>Status information</p>
      </Popover>
      <Menu trigger={<Button>Actions</Button>}>
        <MenuItem label="Rename" onSelect={() => undefined} />
        <MenuItem label="Archive" onSelect={() => undefined} />
      </Menu>
      <Tabs
        label="Views"
        value="all"
        onValueChange={() => undefined}
        tabs={[
          { value: 'all', label: 'All' },
          { value: 'open', label: 'Open' },
        ]}
      />
      <Select
        label="Team"
        value="eng"
        onValueChange={() => undefined}
        options={[
          { value: 'eng', label: 'Engineering' },
          { value: 'ops', label: 'Operations' },
        ]}
      />
      <Tooltip label="Keyboard shortcut">
        <Button>Help</Button>
      </Tooltip>
      <Combobox
        label="Owner"
        value="dana"
        onValueChange={() => undefined}
        items={[
          { value: 'dana', label: 'Dana' },
          { value: 'alex', label: 'Alex' },
        ]}
      />
    </>,
  );
  await expectAccessible(baseElement);
});

// On its own: an open modal dialog hides the rest of the page from assistive tech, and so from axe.
it('Dialog has no axe violations', async () => {
  const { baseElement } = render(
    <Dialog open onOpenChange={() => undefined} title="Archive project" description="You can restore it later." actions={<Button>Done</Button>}>
      <p>Archived projects leave the active list.</p>
    </Dialog>,
  );
  await expectAccessible(baseElement);
});
