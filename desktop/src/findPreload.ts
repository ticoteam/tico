// The preload for the floating Find-in-Page bar. Main checks that only dist/local/find.html calls these channels.
import { contextBridge, ipcRenderer } from 'electron';

type FindResult = { active: number; total: number; query: string };
type FindFocus = { query: string };

function listen<T>(channel: string) {
  return (cb: (value: T) => void): (() => void) => {
    const f = (_event: unknown, value: T) => cb(value);
    ipcRenderer.on(channel, f);
    return () => {
      ipcRenderer.off(channel, f);
    };
  };
}

contextBridge.exposeInMainWorld('ticoFind', {
  search: (query: string) => ipcRenderer.send('find:search', String(query)),
  next: () => ipcRenderer.send('find:step', true),
  prev: () => ipcRenderer.send('find:step', false),
  close: () => ipcRenderer.send('find:close'),
  onResult: listen<FindResult>('find:result'),
  onFocus: listen<FindFocus>('find:focus'),
});
