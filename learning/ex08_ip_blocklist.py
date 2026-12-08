"""Exercise 8: SSRF IP blocklist after DNS resolution.

Return True if ANY resolved address is private, loopback, link-local (169.254/16, fe80::/10),
CGNAT (100.64/10), unique-local (fc00::/7) or unspecified, including IPv4-mapped IPv6 (::ffff:10.0.0.1).
A host that resolves to one public and one private address must be blocked (DNS rebinding shape).
"""


def any_blocked(resolved_ips: list[str]) -> bool:
    """any_blocked(["93.184.216.34", "10.0.0.5"]) -> True; any_blocked(["93.184.216.34"]) -> False."""
    raise NotImplementedError
