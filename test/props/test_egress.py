"""The egress filter (lib/egress.py): request lines, host rules, `*`'s
addresses."""

from hypothesis import given, settings
from hypothesis import strategies as st

from common import LIB, script

egress = script(LIB / "egress.py")

labels = st.from_regex(r"[a-z0-9]([a-z0-9-]{0,6}[a-z0-9])?", fullmatch=True)
hostnames = st.lists(labels, min_size=1, max_size=4).map(".".join)
# a port, as a request line may spell it: digits, other numerals, junk
port_texts = st.integers(0, 1 << 20).map(str) \
    | st.text(st.sampled_from("0123456789\xb2\xb3\xb9٣:"), max_size=7)


@settings(max_examples=500)
@given(st.text(max_size=40)
       | st.tuples(st.sampled_from(["CONNECT", "GET"]),
                   hostnames | st.text(max_size=8), port_texts)
       .map(lambda t: f"{t[0]} {t[1]}:{t[2]} HTTP/1.1"))
def test_egress_request_line(line: str):
    """Any request line parses — the filter logs it — never raising; a port,
    if found, is a TCP port."""
    req = egress.target(line)
    assert req.port is None or 0 < req.port < 1 << 16, req


@settings(max_examples=300)
@given(hostnames | st.ip_addresses(v=6).map(str), st.integers(1, 65535))
def test_egress_connect(host: str, port: int):
    """A CONNECT line's host — an IPv6 address bracketed — and port, read
    back as sent."""
    shown = f"[{host}]" if ":" in host else host
    assert egress.target(f"CONNECT {shown}:{port} HTTP/1.1") \
        == egress.Request("CONNECT", host, port)


@settings(max_examples=300)
@given(hostnames, hostnames, labels, st.integers(1, 65535))
def test_egress_rules(host: str, domain: str, label: str, port: int):
    """`*`: any host; a name: that host alone, whatever its case or root
    dot; `.domain`: the domain and its subdomains — not a name that merely
    ends in it; each on 443, or the port it names alone."""
    def allowed(host, *rules, port=443):
        return egress.allowed(host, port, map(egress.rule, rules))

    sub = f"{label}.{domain}"
    assert allowed(host, "*")
    assert allowed(host.upper() + ".", host)
    assert allowed(host, host.upper() + ".")
    assert allowed(sub, "." + domain)
    assert allowed(domain, "." + domain.upper())
    assert not allowed(sub, domain)
    assert not allowed(label + domain, "." + domain)
    other = port % 65535 + 1
    for r in ("*", host, "." + host):
        assert allowed(host, f"{r}:{port}", port=port)
        assert not allowed(host, f"{r}:{port}", port=other)
        assert allowed(host, r, port=port) == (port == 443)


@settings(max_examples=300)
@given(st.ip_addresses(), st.none() | st.integers(1, 65535))
def test_egress_rule_addresses(address, port: int | None):
    """An IP address rule — IPv6 bracketed — admits the address in any
    spelling, on its port."""
    shown = f"[{address}]" if address.version == 6 else str(address)
    r = egress.rule(shown + (f":{port}" if port else ""))
    assert r == egress.Rule(str(address), port or 443)
    assert egress.allowed(address.exploded, port or 443, [r])


@settings(max_examples=300)
@given(st.text(max_size=12))
def test_egress_rule_syntax(text: str):
    """Any text parses as a rule, or is refused with ValueError."""
    try:
        r = egress.rule(text)
    except ValueError:
        return
    assert 0 < r.port < 1 << 16 and r.pattern


LOCAL = ["127.0.0.1", "10.1.2.3", "172.17.0.2", "192.168.1.1",
         "169.254.169.254", "100.64.0.1", "0.0.0.0", "::1", "::", "fd00::1",
         "fe80::1%eth0", "::ffff:10.0.0.1", "::ffff:127.0.0.1"]


@settings(max_examples=300)
@given(hostnames, st.lists(st.sampled_from(LOCAL), max_size=3),
       st.ip_addresses().filter(lambda a: a.is_global),
       st.integers(1, 65535))
def test_egress_star(host: str, local: list[str], address, port: int):
    """A host only `*` admits: dialled at its first public address, as
    resolved — none: refused; a host a rule names: as named, whatever its
    addresses."""
    star = [egress.rule(f"*:{port}")]
    req = egress.Request("CONNECT", host, port)

    def via(*found):
        return lambda h, p: [*found] if (h, p) == (host, port) else []

    assert egress.destination(req, star, via(*local)) is None
    assert egress.destination(req, star, via(*local, str(address))) \
        == (str(address), port)
    named = [egress.rule(f"{host}:{port}"), *star]
    assert egress.destination(req, named, via(*local)) == (host, port)


def test_egress_star_literals():
    """Under `*`, an IP address is checked as a name's: a local one
    refused, by any spelling."""
    star = [egress.rule("*")]
    for host in ["127.0.0.1", "::ffff:127.0.0.1", "0:0:0:0:0:0:0:1",
                 "169.254.169.254", "10.0.0.1"]:
        req = egress.Request("CONNECT", host, 443)
        assert egress.destination(req, star) is None, host
    req = egress.Request("CONNECT", "1.1.1.1", 443)
    assert egress.destination(req, star) == ("1.1.1.1", 443)


def test_egress_rule_refusals():
    """Malformed rules: refused."""
    for text in ("", ".", "a:", "a:0", "a:65536", "a:x", "a:b:c", "::1",
                 "[1.2.3.4]", "[::1]x", "[::1]:", "a b", "a/b", "u@a",
                 "*.a"):
        try:
            egress.rule(text)
        except ValueError:
            continue
        raise AssertionError(f"accepted: {text!r}")
