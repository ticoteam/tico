# pyright: strict
"""`python -m backend.slack_gateway`: the Slack gateway's command, kept at this name for what runs it from outside
this commit. The `tico-slack-gateway.service` unit on gateway hosts, the Docker `slack` service
(docker/entrypoint.sh) and docs/slack-gateway.md run this command. The gateway itself is
backend/modules/channels/slack/slack_gateway.py."""

import sys
from typing import Any

from backend.modules.channels.slack import slack_gateway as _gateway

gateway: Any = _gateway  # a legacy module with untyped parameters (scripts/pyright-legacy-modules.txt)
sys.exit(gateway.main())
