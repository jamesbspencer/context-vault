"""Tests for memd_fetch.policy SSRF and container-network controls."""

import ipaddress
from pathlib import Path
import pytest

from memd_fetch import policy


def test_check_url_blocks_bad_schemes_ports_and_internal_hosts():
    pol = policy.Policy()
    assert policy.check_url(pol, "https://example.com/docs") == ("https", "example.com", 443)

    for bad_url, code in [
        ("file:///etc/passwd", "bad_scheme"),
        ("https://user:pass@example.com/", "bad_url"),
        ("https://example.com:8443/", "blocked_port"),
        ("http://localhost/healthz", "blocked_host"),
        ("http://service.internal/", "blocked_host"),
        ("http://memd-db/", "blocked_host"),
    ]:
        with pytest.raises(policy.PolicyError) as exc:
            policy.check_url(pol, bad_url)
        assert exc.value.code == code


def test_check_ip_always_blocks_loopback_metadata_and_local_nets():
    pol = policy.Policy(
        allow_hosts={"internal.example.com": set()},
        allow_cidrs=[ipaddress.ip_network("10.0.0.0/8")],
        local_networks=[
            ipaddress.ip_network("172.20.0.0/16"),
            ipaddress.ip_network("fd12:3456::/64"),
        ],
    )
    # Allowlisted private IP outside local_networks is permitted
    policy.check_ip(pol, "internal.example.com", "10.1.2.3")

    for ip_str in ("127.0.0.1", "169.254.169.254", "::1", "fe80::1", "fd00:ec2::254", "172.20.0.5", "fd12:3456::2"):
        with pytest.raises(policy.PolicyError) as exc:
            policy.check_ip(pol, "internal.example.com", ip_str)
        assert exc.value.code == "blocked_address"


def test_container_networks_parses_ipv4_and_ipv6_routes(tmp_path: Path):
    v4 = tmp_path / "route"
    v4.write_text(
        "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n"
        "eth0\t00000000\t010012AC\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"
        "eth0\t000012AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n"
    )
    v6 = tmp_path / "ipv6_route"
    v6.write_text(
        # default route via fd12:3456::1 (RTF_UP | RTF_GATEWAY = 0x3)
        "00000000000000000000000000000000 00 00000000000000000000000000000000 00 fd123456000000000000000000000001 00000064 00000001 00000000 00000003 eth0\n"
        # non-default gateway route 2000::/3 via fd12:3456::2 (must block gw only, NOT 2000::/3)
        "20000000000000000000000000000000 03 00000000000000000000000000000000 00 fd123456000000000000000000000002 00000064 00000001 00000000 00000003 eth0\n"
        # local subnet fd12:3456::/64 on eth0 (RTF_UP = 0x1)
        "fd123456000000000000000000000000 40 00000000000000000000000000000000 00 00000000000000000000000000000000 00000100 00000001 00000000 00000001 eth0\n"
        # reject route (RTF_UP | RTF_REJECT = 0x201) and invalid prefix (0xff) must be ignored safely
        "fd990000000000000000000000000000 40 00000000000000000000000000000000 00 00000000000000000000000000000000 00000100 00000001 00000000 00000201 eth0\n"
        "fd880000000000000000000000000000 ff 00000000000000000000000000000000 00 00000000000000000000000000000000 00000100 00000001 00000000 00000001 eth0\n"
        # loopback should be ignored here (covered by _ALWAYS_BLOCKED)
        "00000000000000000000000000000001 80 00000000000000000000000000000000 00 00000000000000000000000000000000 00000000 00000001 00000000 00000001 lo\n"
    )
    nets = policy.container_networks(str(v4), str(v6))
    assert ipaddress.ip_network("172.18.0.1/32") in nets
    assert ipaddress.ip_network("172.18.0.0/16") in nets
    assert ipaddress.ip_network("fd12:3456::1/128") in nets
    assert ipaddress.ip_network("fd12:3456::2/128") in nets
    assert ipaddress.ip_network("fd12:3456::/64") in nets
    assert ipaddress.ip_network("2000::/3") not in nets
    assert ipaddress.ip_network("fd99::/64") not in nets


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("max_bytes", 0),
        ("max_bytes", -1),
        ("max_text_bytes", 0),
        ("connect_timeout", 0),
        ("total_timeout", -5),
        ("total_timeout", ".nan"),
        ("connect_timeout", ".inf"),
        ("max_bytes", "true"),
        ("max_redirects", "false"),
        ("max_bytes", "abc"),
        ("max_redirects", -1),
    ],
)
def test_load_rejects_invalid_limits(tmp_path: Path, key: str, value):
    cfg = tmp_path / "fetch.yaml"
    cfg.write_text(f"limits:\n  {key}: {value}\n")
    with pytest.raises(policy.PolicyError) as exc:
        policy.load(cfg)
    assert exc.value.code == "bad_policy"


def test_load_normalizes_allow_hosts_trailing_dot_and_ipv6(tmp_path: Path):
    cfg = tmp_path / "fetch.yaml"
    cfg.write_text(
        "allow_hosts:\n"
        '  - "Wiki.Example.COM."\n'
        '  - "docs.example.com.:8443"\n'
        '  - "[2001:0db8:0000:0000:0000:0000:0000:0001]:9443"\n'
        '  - "fd00:0000:0000:0000::0002"\n'
    )
    pol = policy.load(cfg)
    assert pol.allow_hosts == {
        "wiki.example.com": set(),
        "docs.example.com": {8443},
        "2001:db8::1": {9443},
        "fd00::2": set(),
    }
    assert policy.check_url(pol, "https://wiki.example.com/page") == ("https", "wiki.example.com", 443)
    assert policy.check_url(pol, "https://docs.example.com:8443/page") == ("https", "docs.example.com", 8443)
    assert policy.check_url(pol, "https://[2001:0db8::0001]:9443/page") == ("https", "2001:db8::1", 9443)


@pytest.mark.parametrize(
    "bad_entry",
    [
        "",
        "   ",
        "host:abc",
        "host:0",
        "host:65536",
        "host:-1",
        "host:",
        "[::1]:0",
        "[::1]:abc",
        "[::1]:70000",
        "[::1]:",
        "[::1]junk",
        "[::1",
        "[2001:db8::1.]",
        "[ 2001:db8::1 ]",
        "[not-an-ipv6]:443",
        "[]",
        "[]:443",
        "2001:db8:::1",
        ":443",
    ],
)
def test_load_rejects_invalid_allow_hosts(tmp_path: Path, bad_entry: str):
    cfg = tmp_path / "fetch.yaml"
    cfg.write_text(f'allow_hosts:\n  - "{bad_entry}"\n')
    with pytest.raises(policy.PolicyError) as exc:
        policy.load(cfg)
    assert exc.value.code == "bad_policy"


def test_check_url_rejects_empty_userinfo_and_check_ip_rejects_malformed():
    pol = policy.Policy()
    for bad_url in ("https://@example.com/", "https://:@example.com/"):
        with pytest.raises(policy.PolicyError) as exc:
            policy.check_url(pol, bad_url)
        assert exc.value.code == "bad_url"
    with pytest.raises(policy.PolicyError) as exc:
        policy.check_ip(pol, "example.com", "not-an-ip")
    assert exc.value.code == "dns_error"


def test_resolve_checked_all_validates_every_ip():
    pol = policy.Policy()
    v6 = "2606:2800:220:1:248:1893:25c8:1946"
    with pytest.raises(policy.PolicyError) as exc:
        policy.resolve_checked_all(pol, "example.com", 443, resolver=lambda _h, _p: [])
    assert exc.value.code == "dns_error"
    ips = policy.resolve_checked_all(
        pol,
        "example.com",
        443,
        resolver=lambda _h, _p: [v6, "93.184.216.34"],
    )
    assert ips == [v6, "93.184.216.34"]
    assert policy.resolve_checked(
        pol,
        "example.com",
        443,
        resolver=lambda _h, _p: [v6, "93.184.216.34"],
    ) == v6

    # Even if the first IP is public, a blocked second IP must fail the whole resolution.
    with pytest.raises(policy.PolicyError) as exc:
        policy.resolve_checked_all(
            pol,
            "example.com",
            443,
            resolver=lambda _h, _p: ["93.184.216.34", "127.0.0.1"],
        )
    assert exc.value.code == "blocked_address"
