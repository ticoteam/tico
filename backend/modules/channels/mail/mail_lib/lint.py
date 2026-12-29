# pyright: strict
"""Detect presigned S3 links (L011) and credential shapes (L030) in email.

Finding IDs are stable. Retired IDs are never reused.
"""

import re
from typing import Any

from backend.plain_time import counted

Finding = dict[str, str]

PRESIGNED = re.compile(r"(?:^|&)x-amz-(?:signature|credential)=", re.I)
SECRET_SHAPE = re.compile(
    r"(?<![\w-])(?:xoxb-[A-Za-z0-9-]{10,}|(?:AKIA|ASIA)[A-Z0-9]{16}|"
    r"sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{36})(?![\w-])"
    r"|-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"
)
URL_RE = re.compile(r"https?://[^\s<>()\[\]\"'`]+", re.I)


def finding(rid: str, severity: str, message: str, fix: str) -> Finding:
    return {"id": rid, "severity": severity, "message": message, "fix": fix}


class Result(dict[str, Any]):
    @property
    def ok(self) -> bool:
        return not self["errors"]


def result(findings: list[Finding]) -> Result:
    errors = [f for f in findings if f["severity"] == "error"]
    warnings = [f for f in findings if f["severity"] == "warn"]
    return Result(
        {
            "ok": not errors,
            "findings": findings,
            "errors": errors,
            "warnings": warnings,
            "summary": (
                f"{counted(len(errors), 'error')}, {counted(len(warnings), 'warning')}" if findings else "clean"
            ),
        }
    )


def run(body: object, subject: str | None = "") -> Result:
    body = body if isinstance(body, str) else ""
    subject = subject or ""
    f: list[Finding] = []
    if any(PRESIGNED.search(url.split("#", 1)[0].partition("?")[2]) for url in URL_RE.findall(body)):
        f.append(finding("L011", "error", "presigned S3 URL in the text", "Remove presigned links."))
    text = body + "\n" + subject
    if SECRET_SHAPE.search(text):
        f.append(
            finding(
                "L030",
                "error",
                "something shaped like a secret is in the text",
                "Remove the credential. Rotate it if it was real.",
            )
        )
    return result(f)
