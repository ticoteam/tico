import { createFileRoute, redirect } from '@tanstack/react-router';

/** Legacy `/company/rules/links` redirect → top-level `/rules/links`. */
export const Route = createFileRoute('/company/rules_/links')({
  beforeLoad: () => {
    throw redirect({ to: '/rules/links', replace: true });
  },
});
