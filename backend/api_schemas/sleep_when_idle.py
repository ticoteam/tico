# pyright: strict
"""The answers of the Sleep when idle routes (backend/openapi_v2.py gathers them)."""

from ._base import SCHEMAS, obj

SCHEMAS.update(
    {
        'SleepWhenIdle': obj(
            {
                'sleep': obj(
                    {
                        'hosted': 'b',
                        'layout': {'type': ['string', 'null']},
                        'hours': 'i',
                        'minutes': 'i',
                        'source': {'enum': ['cell', 'owner', 'default']},
                        'managed': 'b',
                        'runners': 'b',
                        'active': 'b',
                        'idle_since': {'type': ['string', 'null']},
                        'blocker': {
                            'type': 'string',
                            'enum': [
                                '',
                                'run_queued',
                                'run_in_progress',
                                'task_session',
                                'runner_job',
                                'compute_job',
                                'computer_online',
                                'send_pending',
                                'routine_due',
                            ],
                            'description': 'What keeps the server awake now; empty when nothing does or it is off',
                        },
                        'wake_at': {'type': ['string', 'null']},
                        'last_request': {
                            'oneOf': [
                                obj({'at': 's', 'result': 's', 'wake_at': {'type': ['string', 'null']}}),
                                {'type': 'null'},
                            ],
                            'description': 'The last stop Tico was asked for, and its answer; null before one',
                        },
                        'last_error': 's',
                    }
                )
            }
        ),
    }
)
