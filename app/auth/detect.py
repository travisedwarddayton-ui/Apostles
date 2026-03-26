"""Detect email provider for a university domain via MX record lookup."""

import dns.resolver


MICROSOFT_MX_PATTERNS = [
    "outlook.com",
    "microsoft.com",
    "office365.us",
    "protection.outlook.com",
]

GOOGLE_MX_PATTERNS = [
    "google.com",
    "googlemail.com",
    "aspmx.l.google.com",
]


def detect_provider(domain: str) -> str | None:
    """Look up MX records for a domain and return 'microsoft', 'google', or None."""
    try:
        answers = dns.resolver.resolve(domain, "MX")
        for rdata in answers:
            exchange = str(rdata.exchange).lower()
            if any(pattern in exchange for pattern in MICROSOFT_MX_PATTERNS):
                return "microsoft"
            if any(pattern in exchange for pattern in GOOGLE_MX_PATTERNS):
                return "google"
    except (dns.resolver.NoAnswer, dns.resolver.NXDOMAIN, dns.resolver.NoNameservers):
        pass
    return None
