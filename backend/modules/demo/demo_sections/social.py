"""An example Social profile and recent activity that stay on the demo install."""

import json
from datetime import timedelta


def seed(builder):
    profile = "demo-social"
    account = "demo-social-linkedin"
    post = "demo-social-post"
    recent = (builder.now - timedelta(days=1)).isoformat()
    later = (builder.now + timedelta(days=3)).isoformat()
    content = "Our new reading lamps are here. Which finish would you choose?"
    body = {
        "status": {
            "configured": True,
            "profile": {"profile_id": profile, "name": "Acme Lights"},
            "accounts_count": 1,
        },
        "accounts": {
            "profile_id": profile,
            "accounts": [
                {
                    "account_id": account,
                    "platform": "linkedin",
                    "username": "acme-lights",
                    "display_name": "Acme Lights",
                    "profile_url": None,
                    "profile_picture": None,
                    "is_active": True,
                    "platform_status": "connected",
                    "needs_reconnection": False,
                }
            ],
        },
        "posts": {
            "profile_id": profile,
            "posts": [
                {
                    "post_id": post,
                    "content": content,
                    "status": "published",
                    "platforms": [{"platform": "linkedin", "account_id": account, "published_at": recent}],
                },
                {
                    "post_id": "demo-social-scheduled",
                    "content": "A closer look at the brushed brass reading lamp.",
                    "status": "scheduled",
                    "scheduled_for": later,
                    "platforms": [{"platform": "linkedin", "account_id": account}],
                },
            ],
        },
        "comments": {
            "profile_id": profile,
            "items": [{"id": post, "accountId": account, "platform": "linkedin", "content": content}],
            "pagination": None,
        },
        f"comments/{post}": {
            "profile_id": profile,
            "items": [{"id": "demo-social-comment", "author": {"name": "Avery R."}, "text": "Brushed brass, please!"}],
            "pagination": None,
        },
        "analytics": {
            "profile_id": profile,
            "posts": [
                {
                    "postId": post,
                    "content": content,
                    "platform": "linkedin",
                    "metrics": {"impressions": 2540, "likes": 94, "comments": 11, "shares": 8},
                }
            ],
        },
        "queue/slots": {
            "profile_id": profile,
            "schedule": {
                "name": "Acme Lights",
                "timezone": "America/Los_Angeles",
                "slots": [{"dayOfWeek": day, "time": "09:00"} for day in (1, 3, 5)],
            },
            "next_slots": [later],
        },
    }
    builder.write(
        lambda c: c.execute("INSERT INTO registry_metadata(key,value) VALUES('demo_social',?)", (json.dumps(body),))
    )
