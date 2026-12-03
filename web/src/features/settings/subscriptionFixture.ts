import type { ModelSubscriptionList } from '@/api/schema';
import type { Subscription } from './queries';

/** A plan as the list answers it, for tests: what only the list says (its place in the rotation, the agents on it) at
    its empty values, removable but not assignable by this person, under the fields a test gives. */
export const listedPlan = (p: Partial<Subscription> & Pick<Subscription, 'id' | 'kind' | 'name'>): Subscription => ({
  label: '',
  in_use_on: [],
  computers: [],
  owner_id: '',
  owner_name: '',
  added_by: '',
  added_by_name: '',
  status: 'working',
  status_at: null,
  status_detail: '',
  expired: false,
  available: true,
  runtime: 'claude',
  preview: '',
  usage: null,
  usage_refresh: null,
  order: null,
  place: null,
  next_in_rotation: false,
  can_assign: false,
  can_remove: true,
  agents: [],
  revision: 1,
  created_at: '',
  updated_at: '',
  ...p,
});

/** The plans list for tests: nothing to connect and no plan exits unless given. */
export const plansList = (p: Partial<ModelSubscriptionList>): ModelSubscriptionList => ({
  kinds: [],
  connect: [],
  subscriptions: [],
  plan_exits: [],
  ...p,
});
