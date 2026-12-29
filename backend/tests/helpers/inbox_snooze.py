"""A person's snooze of a Needs-you row, as the Inbox makes it: `PUT /api/v2/inbox/marks` on the version they saw."""

from backend import inbox_marks
from backend.tests.helpers.api import get, put


def version_of(api, ref, token):
    """The item's version as the person's Inbox shows it, in any section; "" when it is not theirs."""
    for section in ("main", "hidden", "snoozed"):
        for item in get(api, f"inbox?lane=tasks&section={section}", token=token)["items"]:
            if item["item_ref"] == ref:
                return item["item_version"]
    return ""


def snooze(api, item, until, token, expected=200):
    """Snooze the Needs-you row `item` (its id) until `until`."""
    ref = inbox_marks.ref_of(item)
    body = {"item_ref": ref, "state": "snoozed", "until": until, "expected_version": version_of(api, ref, token)}
    return put(api, "inbox/marks", body, token=token, expected=expected)


def unsnooze(api, item, token, expected=200):
    body = {"item_ref": inbox_marks.ref_of(item), "clear_state": True}
    return put(api, "inbox/marks", body, token=token, expected=expected)


def snoozed(api, token):
    """The Needs-you ids in the person's snoozed section."""
    return {inbox_marks.ask_id_of(i["item_ref"]) for i in get(api, "inbox?section=snoozed", token=token)["items"]}
