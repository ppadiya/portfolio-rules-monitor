"""Entity-expansion guard for the two places this package parses XML.

WHAT IS AND IS NOT A RISK HERE
------------------------------
`xml.etree.ElementTree` does not resolve external entities, so XXE, SSRF and
file disclosure are not in play. What it IS vulnerable to is entity-expansion
denial of service — the "billion laughs" family, where a kilobyte of input
expands into gigabytes of memory.

A size cap does not help. The payload is small; the expansion happens after it
has been read, so `MAX_RESPONSE_BYTES` in the Flex client bounds the download
and nothing else.

What does help: internal entities can only be declared inside a DTD, and a
Flex statement never carries one. Refusing any document with a DOCTYPE closes
the entire family, before a parser is handed the text.

WHY NOT defusedxml
------------------
It would work, and the brief's dependency allowance covers "an XML parser".
But for this input a DOCTYPE refusal is strictly tighter — defusedxml permits
DTDs by default (`forbid_dtd=False`) and only blocks the entity declarations
inside them — and it adds nothing to the supply chain.

The check is a substring scan of the whole document rather than of the prolog
alone. A DOCTYPE is only legal in the prolog, so the scan can in principle
false-positive on the literal text "<!DOCTYPE" inside an element or a CDATA
section. No Flex statement contains such a thing, and the failure direction is
right: a false positive refuses a statement loudly, where a false negative
would hand a bomb to expat.
"""

from __future__ import annotations

import re

DOCTYPE_PATTERN = re.compile(r"<!DOCTYPE", re.IGNORECASE)


class UnsafeXmlError(ValueError):
    """The document declares a DTD. Refused before it reaches a parser."""


def reject_doctype(xml_text: str) -> None:
    """Raise if the document declares a DTD.

    Called before every `ET.fromstring` in this package. Cheap: a scan, no
    copy of the text.
    """
    if DOCTYPE_PATTERN.search(xml_text):
        raise UnsafeXmlError(
            "document declares a DOCTYPE and was refused unparsed "
            "(entity-expansion guard). A Flex response never carries one."
        )
