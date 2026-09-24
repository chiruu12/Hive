"""Property-based tests: SSRF guard invariants (``hive.tools.url_safety``).

Proves every CGNAT/private/reserved IP literal is blocked, stdlib-public IPs
are not, non-http(s) schemes never pass in any casing, and redirect hops are
each re-validated independently. All tests run offline: numeric IP literals
short-circuit DNS in ``getaddrinfo``, and redirect hops use a stubbed client.
"""

from __future__ import annotations

import ipaddress
import string
from typing import Any
from unittest import mock

import httpx
from hypothesis import given, settings
from hypothesis import strategies as st

from hive.tools.url_safety import is_blocked_ip, request_url_safe_sync, validate_url

_CGNAT = ipaddress.ip_network("100.64.0.0/10")

# Every IPv4 range the guard must refuse: loopback, RFC1918, CGNAT (RFC 6598),
# link-local (incl. cloud metadata 169.254.169.254), this-host, multicast,
# reserved.
_BLOCKED_V4_NETWORKS = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "224.0.0.0/4",
    "240.0.0.0/4",
)


def _ips_in(network: str) -> st.SearchStrategy[ipaddress.IPv4Address]:
    net = ipaddress.ip_network(network)
    return st.integers(
        min_value=int(net.network_address), max_value=int(net.broadcast_address)
    ).map(ipaddress.IPv4Address)


_BLOCKED_V4 = st.one_of([_ips_in(n) for n in _BLOCKED_V4_NETWORKS])


def _expected_public(ip: ipaddress.IPv4Address) -> bool:
    """Public per the stdlib, minus the ranges the guard blocks anyway.

    Multicast is ``is_global`` per IANA yet blocked; CGNAT (100.64.0.0/10) is
    never ``is_private`` in the stdlib (``is_global`` varies by CPython
    version) yet blocked by Hive's explicit override -- that override is
    exactly what these tests pin down.
    """
    return ip.is_global and not ip.is_multicast and ip not in _CGNAT


_PUBLIC_V4: st.SearchStrategy[ipaddress.IPv4Address] = (
    st.tuples(st.integers(0, 255), st.integers(0, 255), st.integers(0, 255), st.integers(0, 255))
    .map(lambda octets: ipaddress.IPv4Address(".".join(map(str, octets))))
    .filter(_expected_public)
)

_BLOCKED_URL = _BLOCKED_V4.map(lambda ip: f"http://{ip}/")
_DANGEROUS_SCHEME_URL = st.sampled_from(
    ["file:///etc/passwd", "ftp://8.8.8.8/", "gopher://example.com/", "dict://example.com/"]
)


class _StreamContext:
    """Context manager stand-in for the object returned by ``client.stream``."""

    def __init__(self, response: httpx.Response) -> None:
        self._response = response

    def __enter__(self) -> httpx.Response:
        return self._response

    def __exit__(self, *args: Any) -> None:
        return None


class _RedirectClient:
    """Stand-in for ``httpx.Client`` whose every request 302s to one location."""

    def __init__(self, location: str) -> None:
        self._location = location

    def __enter__(self) -> _RedirectClient:
        return self

    def __exit__(self, *args: Any) -> None:
        return None

    def stream(self, *args: Any, **kwargs: Any) -> _StreamContext:
        return _StreamContext(httpx.Response(302, headers={"location": self._location}))


class TestBlockedIPs:
    @given(ip=_ips_in("100.64.0.0/10"))
    @settings(max_examples=100)
    def test_cgnat_always_blocked(self, ip: ipaddress.IPv4Address) -> None:
        """Every address in 100.64.0.0/10 is blocked despite ``not is_private``.

        The stdlib never marks CGNAT private, so Hive's explicit override is
        load-bearing -- this fails if it is removed.
        """
        assert not ip.is_private  # the stdlib gap the override closes
        assert is_blocked_ip(ip)

    @given(ip=_ips_in("100.64.0.0/10"))
    @settings(max_examples=100)
    def test_cgnat_blocked_via_ipv4_mapped_ipv6(self, ip: ipaddress.IPv4Address) -> None:
        """CGNAT cannot be smuggled through the ``::ffff:x.x.x.x`` mapped form."""
        assert is_blocked_ip(ipaddress.IPv6Address(f"::ffff:{ip}"))

    @given(ip=_BLOCKED_V4)
    @settings(max_examples=100)
    def test_non_public_v4_always_blocked(self, ip: ipaddress.IPv4Address) -> None:
        assert is_blocked_ip(ip)

    @given(ip=_BLOCKED_V4)
    @settings(max_examples=100, deadline=None)
    def test_validate_url_blocks_non_public_literals(self, ip: ipaddress.IPv4Address) -> None:
        error, validated_ip = validate_url(f"http://{ip}/")
        assert error is not None
        assert error.startswith("Blocked:")
        assert validated_ip is None


class TestPublicIPs:
    @given(ip=_PUBLIC_V4)
    @settings(max_examples=100, deadline=None)
    def test_public_ip_not_blocked(self, ip: ipaddress.IPv4Address) -> None:
        """Non-vacuous positive: globally routable IPs pass, end to end."""
        assert not is_blocked_ip(ip)
        error, validated_ip = validate_url(f"http://{ip}/")
        assert error is None
        assert validated_ip == str(ip)


class TestSchemes:
    @given(
        scheme=st.text(alphabet=string.ascii_lowercase, min_size=1, max_size=12).filter(
            lambda s: s not in ("http", "https")
        )
    )
    @settings(max_examples=100)
    def test_dangerous_scheme_blocked(self, scheme: str) -> None:
        error, validated_ip = validate_url(f"{scheme}://8.8.8.8/")
        assert error is not None
        assert "only http/https" in error
        assert validated_ip is None

    @given(scheme=st.from_regex(r"(?i)https?", fullmatch=True))
    @settings(max_examples=100, deadline=None)
    def test_scheme_check_is_case_insensitive(self, scheme: str) -> None:
        """``HtTp://`` cannot bypass the scheme allowlist on casing."""
        error, validated_ip = validate_url(f"{scheme}://8.8.8.8/")
        assert error is None
        assert validated_ip == "8.8.8.8"


class TestRedirectHops:
    @given(target=st.one_of(_BLOCKED_URL, _DANGEROUS_SCHEME_URL))
    @settings(max_examples=50, deadline=None)
    def test_each_redirect_hop_revalidated(self, target: str) -> None:
        """A redirect from a valid URL to a blocked one must be caught per-hop.

        The first hop (8.8.8.8) validates and "responds" 302; the second hop
        hits the SSRF guard again and the whole request fails closed.
        """
        # url_safety looks up httpx.Client at call time, so patching the module
        # attribute on httpx itself intercepts every hop's client construction.
        with mock.patch.object(httpx, "Client", lambda **kwargs: _RedirectClient(target)):
            result = request_url_safe_sync("http://8.8.8.8/", max_redirects=3)
        assert not result.ok
        assert result.blocked
        assert result.error is not None
        assert result.error.startswith("Blocked:")
