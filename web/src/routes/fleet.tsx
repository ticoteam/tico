import { createFileRoute } from '@tanstack/react-router';
import { FleetPage } from '@/features/fleet/exports';

export const Route = createFileRoute('/fleet')({ component: FleetPage });
