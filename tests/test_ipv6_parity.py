"""IPv6 parity tests for issue #699."""
import pytest
from backend.services.access_control_service import detect_lan_subnet_v6, _detect_lan_subnet_v6
from backend.services.ddns_service import fetch_public_ipv6, IPV6_ECHO_URLS

def test_ipv6_lan_detection_returns_string():
    subnet = detect_lan_subnet_v6()
    assert isinstance(subnet, str)
    assert subnet.endswith("/64") or ":" in subnet

def test_ipv6_echo_urls_defined():
    assert len(IPV6_ECHO_URLS) > 0
    for url in IPV6_ECHO_URLS:
        assert url.startswith("http")

# Mock fetch to avoid network
def test_fetch_public_ipv6_stub(monkeypatch):
    def fake_open(req, timeout):
        class R:
            def read(self, n):
                return b"2001:db8::1\n"
            def __enter__(self): return self
            def __exit__(self, *a): pass
        return R()
    import urllib.request as ur
    monkeypatch.setattr(ur, "urlopen", fake_open)
    ip = fetch_public_ipv6()
    assert ip == "2001:db8::1"