import { QueryClientProvider, QueryErrorResetBoundary } from '@tanstack/react-query';
import { Link as RouterLink, RouterProvider } from '@tanstack/react-router';
import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { queryClient } from '@/data/query-client';
import { startVitals } from '@/data/vitals';
import { setLinkComponent, type LinkProps } from '@/kit/Link';
import { showCutText } from '@/lib/cutText';
import { closeKeyboard, ringOnceUsed } from '@/lib/keyboard';
import { openFileLink } from '@/conversation/fileLinkClick';
import { appHref, router } from '@/router';
// after the router, so the modules load in the order the router's own imports give them
import { AssetRecovery, startRecovery } from '@/features/notices/exports';
import { startErrorReports } from '@/features/support/routing';
import { markDesktop } from '@/shell';
import '@/styles/index.css';

// the text face, asked for before the first line of text needs it: drawn in another face first, every line shifts
void document.fonts.load('1em "Atkinson Hyperlegible Next"').catch(() => undefined);

/* The kit's links move through the router (no page load). An address is app-relative ("/tasks/engineering?view=list"),
   or an old app address (`/#/task/12`) that opens its new page; the router reads the search the way its routes do. */
function AppLink({ href, onClick, ...rest }: LinkProps) {
  const u = new URL(appHref(href), location.origin);
  return (
    <RouterLink
      {...rest}
      onClick={(e) => {
        onClick?.(e);
        openFileLink(e, href);
      }}
      to={u.pathname as never}
      search={router.options.parseSearch(u.search) as never}
      hash={u.hash.slice(1) || undefined}
    />
  );
}
setLinkComponent(AppLink);
// the desktop preload marks the page before the first paint; a page it marked late is marked here
markDesktop();
ringOnceUsed();
showCutText();

// before anything draws: the app's own files failing (a release) are recovered here, whatever part fails
startRecovery(router);
// errors to the install's Sentry project, when its server names one; nothing loads when it names none
void startErrorReports();
// each screen's first paint and slowest interaction, by its template alone, for the Health page
startVitals(router);

// the iPhone app closes the keyboard through this on a drag down the page: it has no Done bar (ios/TicoCore KeyboardBar)
(window as Window & { __ticoCloseKeyboard?: () => void }).__ticoCloseKeyboard = closeKeyboard;

const root = document.getElementById('root');
if (!root) throw new Error('index.html has no #root');

createRoot(root).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <QueryErrorResetBoundary>
        <RouterProvider router={router} />
      </QueryErrorResetBoundary>
      <AssetRecovery />
    </QueryClientProvider>
  </StrictMode>,
);

// after the first paint, which needs neither: what paper and Windows' high contrast change, last so they win
void import('@/styles/print.css').catch(() => undefined);
void import('@/styles/contrast.css').catch(() => undefined);
