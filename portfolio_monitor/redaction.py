"""Secret scrubbing, shared by every client that carries a credential.

Two of the three external services take their credential in the URL — Flex in
the query string, Telegram in the path — because neither supports a header.
That makes the credential liable to appear in exception text, connection-pool
error messages and anything that stringifies a request. Nothing in this
package logs a URL, but text that came from a failed request goes through
`redact` before it reaches a log line or an exception message.
"""

from __future__ import annotations


def redact(text: str, *secrets: str) -> str:
    """Scrub credentials from text before it is logged or re-raised."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text
