// The app menu and the Dock menu. Cmd 1 to 9 switch companies here, in the main process, so they work wherever focus
// is (platforms.md 4.4). The page's own shortcuts live in web/; nothing here takes a key the page uses.
import { app, BrowserWindow, Menu, shell as electronShell, type MenuItemConstructorOptions } from 'electron';
import { hostOf } from './address';
import { log, logPath } from './log';
import type { Shell } from './shell';
import type { Updater } from './updater';

export function buildMenus(shell: Shell, updater: Updater): void {
  const mac = process.platform === 'darwin';
  const focusedContents = () => {
    const win = BrowserWindow.getFocusedWindow();
    if (win && !win.isDestroyed()) {
      const wc = win.webContents;
      if (wc.isDestroyed()) return null;
      if (!shell.find?.isFindBarContents(wc)) return wc;
    }
    return shell.visibleContents();
  };
  const findInMainWindow = (fn: () => void) => {
    if (!BrowserWindow.getFocusedWindow()) fn();
  };
  const zoom = (by: number | null) => {
    const wc = focusedContents();
    if (wc) wc.setZoomLevel(by === null ? 0 : wc.getZoomLevel() + by);
  };

  const companyItems: MenuItemConstructorOptions[] = shell.companies.map((c, i) => ({
    label: c.name || hostOf(c.url),
    type: 'radio',
    checked: c.id === shell.activeId,
    accelerator: i < 9 ? `CmdOrCtrl+${i + 1}` : undefined,
    click: () => shell.switchTo(c.id),
  }));
  const active = shell.companies.find((c) => c.id === shell.activeId);
  // Only a build with an update feed offers update actions (updater.ts).
  const updates: MenuItemConstructorOptions[] = updater.enabled
    ? [
        ...(updater.state?.state === 'ready'
          ? [
              {
                label: updater.state.version ? `Restart to update to v${updater.state.version}…` : 'Restart to update…',
                click: () => {
                  try {
                    updater.restart();
                  } catch (error) {
                    log('warn', `restart to update skipped: ${(error as Error).message}`);
                  }
                },
              },
            ]
          : []),
        { label: 'Check for updates…', click: () => void updater.check() },
      ]
    : [];

  const template: MenuItemConstructorOptions[] = [
    ...(mac
      ? [
          {
            label: app.getName(),
            submenu: [
              { role: 'about' },
              ...updates,
              { type: 'separator' },
              { role: 'services' },
              { type: 'separator' },
              { role: 'hide' },
              { role: 'hideOthers' },
              { role: 'unhide' },
              { type: 'separator' },
              { role: 'quit' },
            ],
          } satisfies MenuItemConstructorOptions,
        ]
      : [{ label: 'File', submenu: [...updates, { role: 'quit' }] } satisfies MenuItemConstructorOptions]),
    {
      label: 'Edit',
      submenu: [
        { role: 'undo' },
        { role: 'redo' },
        { type: 'separator' },
        { role: 'cut' },
        { role: 'copy' },
        { role: 'paste' },
        { role: 'pasteAndMatchStyle' },
        { role: 'delete' },
        { role: 'selectAll' },
        ...(mac
          ? [
              { type: 'separator' as const },
              {
                label: 'Speech',
                submenu: [{ role: 'startSpeaking' as const }, { role: 'stopSpeaking' as const }],
              },
            ]
          : []),
        { type: 'separator' },
        { label: 'Find…', accelerator: 'CmdOrCtrl+F', click: () => findInMainWindow(() => shell.find.open()) },
        { label: 'Find Next', accelerator: 'CmdOrCtrl+G', click: () => findInMainWindow(() => shell.find.step(true)) },
        { label: 'Find Previous', accelerator: 'Shift+CmdOrCtrl+G', click: () => findInMainWindow(() => shell.find.step(false)) },
      ],
    },
    {
      label: 'View',
      submenu: [
        { label: 'Reload', accelerator: 'CmdOrCtrl+R', click: () => focusedContents()?.reload() },
        { type: 'separator' },
        { label: 'Actual size', accelerator: 'CmdOrCtrl+0', click: () => zoom(null) },
        { label: 'Zoom in', accelerator: 'CmdOrCtrl+Plus', click: () => zoom(0.5) },
        { label: 'Zoom out', accelerator: 'CmdOrCtrl+-', click: () => zoom(-0.5) },
        { type: 'separator' },
        {
          label: 'Full screen',
          accelerator: mac ? 'Ctrl+Cmd+F' : 'F11',
          click: (_i, w) => {
            const win = BrowserWindow.getFocusedWindow() ?? w ?? shell.win;
            if (!win.isDestroyed()) win.setFullScreen(!win.isFullScreen());
          },
        },
        ...(app.isPackaged
          ? []
          : [{ label: 'Developer tools', accelerator: 'Alt+CmdOrCtrl+I', click: () => focusedContents()?.toggleDevTools() }]),
      ],
    },
    {
      label: 'Company',
      submenu: [
        ...companyItems,
        ...(companyItems.length ? [{ type: 'separator' as const }] : []),
        { label: 'Add company…', click: () => shell.showLocal({ page: 'add' }) },
        ...(active
          ? [{ label: `Remove ${active.name || hostOf(active.url)}…`, click: () => void shell.remove(active.id) }]
          : []),
      ],
    },
    {
      label: 'Window',
      submenu: [
        // Each acts on the window in front: the main window or the small call window.
        { label: 'Minimize', accelerator: 'CmdOrCtrl+M', click: (_i, w) => (w ?? shell.win).minimize() },
        {
          label: 'Zoom',
          click: (_i, w) => {
            const win = w ?? shell.win;
            if (win.isMaximized()) win.unmaximize();
            else win.maximize();
          },
        },
        { label: 'Close', accelerator: 'CmdOrCtrl+W', click: (_i, w) => (w ?? shell.win).close() },
        ...(mac ? [{ type: 'separator' as const }, { role: 'front' as const }] : []),
      ],
    },
    {
      role: 'help',
      submenu: [
        {
          label: 'Show the app’s log',
          click: () => {
            const file = logPath();
            if (file) electronShell.showItemInFolder(file);
          },
        },
      ],
    },
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));

  if (mac) {
    app.dock?.setMenu(
      Menu.buildFromTemplate([
        ...shell.companies.map((c) => ({ label: c.name || hostOf(c.url), click: () => shell.switchTo(c.id) })),
        { type: 'separator' },
        { label: 'Add company…', click: () => shell.showLocal({ page: 'add' }) },
      ]),
    );
  }
}
