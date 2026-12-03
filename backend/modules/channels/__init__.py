# pyright: strict
"""External channels: how Tico reaches people and systems outside it and takes in what they send. Mail and postal
mail (mail), calls and meetings (calls), Slack (slack), and the calendar with its Google sync (calendar). Like every
package under backend/modules/, Core imports none of them (scripts/landmines.py `core-imports-module`): Core names what
it needs in backend/channel_hooks.py and registration.py fills it (Slack and Calendar so far)."""
