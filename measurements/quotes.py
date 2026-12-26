"""Checks that every quoted sentence is in the official documentation of both versions."""

import html
import re
import sys
import urllib.request

from statements import CLAIMS, VERSIONS


def main() -> int:
    pages = {
        (claim.page, version) for claim in CLAIMS for version in VERSIONS if version >= claim.since
    }
    texts = {page: _read(*page) for page in sorted(pages)}
    missing = [
        (version, claim)
        for claim in CLAIMS
        for version in VERSIONS
        if version >= claim.since and _plain(claim.quote) not in texts[claim.page, version]
    ]
    for version, claim in missing:
        print(f"Not on {_address(claim.page, version)}: {claim.quote}")
    quotes = {(claim.page, claim.quote) for claim in CLAIMS}
    print(f"{len(quotes)} sentences for {len(CLAIMS)} claims checked on {len(pages)} pages.")
    print(f"{len(missing)} are missing.")
    return 1 if missing else 0


def _address(page: str, version: int) -> str:
    return f"https://www.postgresql.org/docs/{version}/{page}.html"


def _read(page: str, version: int) -> str:
    request = urllib.request.Request(
        _address(page, version), headers={"User-Agent": "migration-locks quote check"}
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        source = response.read().decode("utf-8")
    return _plain(html.unescape(re.sub(r"<[^>]+>", "", source)))


def _plain(text: str) -> str:
    """Leave only the words. Version 15 has "toast" where version 19 has "TOAST"."""
    return " ".join(text.split()).lower()


if __name__ == "__main__":
    sys.exit(main())
