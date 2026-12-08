"""The web and certificate checks on the recordings: the VM's nginx answers (a 200 page and its
500 route), an ESPN body from Axiom's public cuts, and the two certificates Atlas's own reader
took. Failures are injected where noted (a status, an expected field, a reader that raises)."""

import asyncio
import hashlib
import json
import socket
import ssl
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import pytest
from aiohttp import web

from atlas.checks.web import (
    SHOWN,
    CertCheck,
    WatchedDomain,
    WatchedURL,
    WebCheck,
    default_cert_reader,
    default_fetch,
    redact_url,
)
from atlas.findings import Kind, Urgency
from atlas.runner import Runner

from .recorded import FIXTURES, RUNNER, pace, scoreboard, watch

PAGE = json.loads((FIXTURES / "web" / "page.json").read_text())
ERROR = json.loads((FIXTURES / "web" / "error.json").read_text())
CERTS = json.loads((FIXTURES / "certs.json").read_text())
SCOREBOARD = json.dumps(scoreboard())  # the recorded ESPN body, one line of JSON
LISTED = {entry["name"]: entry for entry in watch()["urls"]}
DOMAINS = watch()["certs"]["domains"]
DOMAIN, OTHER = DOMAINS[0]["domain"], DOMAINS[1]["domain"]
NOT_AFTER = CERTS[DOMAIN]["notAfter"]
EXPIRY = datetime.strptime(NOT_AFTER, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
WARN_DAYS, CRIT_DAYS = watch()["certs"]["warn_days"], watch()["certs"]["crit_days"]
NY = ZoneInfo("America/New_York")
CERT_TIMEOUT = watch()["certs"]["timeout_s"]


def fetcher(answer=PAGE, status=None, body=None, error=None):
    """A fetch that answers as `answer` (a recording) does, or with the status and body given."""
    calls = []

    async def fetch(url, timeout_s):
        calls.append((url, timeout_s))
        if error is not None:
            raise error
        return (
            answer["status"] if status is None else status,
            answer["body"] if body is None else body,
        )

    fetch.calls = calls
    return fetch


def watched(name="page", **kw) -> WatchedURL:
    """One URL of the test watch list, with any field changed."""
    return WatchedURL(**{**LISTED[name], **kw})


def run(check):
    return asyncio.run(check.run())


def web_check(urls, **kw) -> WebCheck:
    return WebCheck(urls, **{"fetch": fetcher(), **kw}, **pace("web"))


# ---- WebCheck ----


def test_the_recorded_page_with_the_expected_status_is_ok():
    fetch = fetcher()
    (obs,) = run(web_check([watched()], fetch=fetch))
    assert obs.ok and obs.key == "url:page" and obs.title == "page is fine"
    assert obs.evidence == f"status {PAGE['status']}"
    assert obs.owner == "app" and obs.urgency is Urgency.CRITICAL
    assert fetch.calls == [(PAGE["url"], LISTED["page"]["timeout_s"])]
    assert obs.first_check == f"curl -si {PAGE['url']}"


def test_a_non_production_url_is_a_warning():
    (obs,) = run(
        web_check([watched("broken", expect_status=ERROR["status"])], fetch=fetcher(ERROR))
    )
    assert obs.ok and obs.urgency is Urgency.WARNING
    assert obs.affects == "what broken serves"


def test_a_200_with_a_wrong_field_is_quietly_wrong():
    # The recorded ESPN body, with the field it must carry failure-injected to another value.
    expect = {"events": "none"}
    (obs,) = run(web_check([watched(expect_json=expect)], fetch=fetcher(PAGE, body=SCOREBOARD)))
    assert not obs.ok and obs.kind is Kind.QUIETLY_WRONG
    assert obs.urgency is Urgency.CRITICAL and obs.owner == "app"
    assert obs.evidence.startswith("events is ") and obs.evidence.endswith(", expected 'none'")
    assert obs.title == f"page answers {PAGE['status']} but its body says otherwise"


def test_a_field_the_body_matches_is_ok():
    leagues = json.loads(SCOREBOARD)["leagues"]
    (obs,) = run(
        web_check([watched(expect_json={"leagues": leagues})], fetch=fetcher(body=SCOREBOARD))
    )
    assert obs.ok


def test_a_long_value_in_the_evidence_is_cut():
    (obs,) = run(
        web_check([watched(expect_json={"events": "none"})], fetch=fetcher(body=SCOREBOARD))
    )
    said = obs.evidence.removeprefix("events is ").removesuffix(", expected 'none'")
    assert len(said) == SHOWN


def test_a_timeout_counts_as_a_failure():
    (obs,) = run(web_check([watched()], fetch=fetcher(error=asyncio.TimeoutError())))
    assert not obs.ok and obs.kind is Kind.DOWN and obs.urgency is Urgency.CRITICAL
    assert obs.title == "page did not answer"
    assert obs.evidence == f"timed out after {LISTED['page']['timeout_s']}s"


def test_a_connection_error_is_down_and_names_the_error_type_only():
    (obs,) = run(web_check([watched(production=False)], fetch=fetcher(error=OSError("refused"))))
    assert obs.kind is Kind.DOWN and obs.urgency is Urgency.WARNING
    assert obs.title == "page is unreachable" and obs.evidence == "OSError"


def test_the_recorded_500_is_down_and_its_title_ends_with_the_first_line_of_its_body():
    (obs,) = run(web_check([watched("broken", expect_status=200)], fetch=fetcher(ERROR)))
    assert not obs.ok and obs.kind is Kind.DOWN
    assert obs.title == "broken answered 500: <html>"  # the body opens "<html>" then CRLF
    assert obs.evidence == "status 500, expected 200"


def test_the_evidence_is_the_status_alone_whatever_the_body_says():
    # An accepted finding reopens on its evidence: two different bodies under one status must
    # give one evidence, and only the title differs.
    (a,) = run(web_check([watched()], fetch=fetcher(ERROR)))
    (b,) = run(web_check([watched()], fetch=fetcher(ERROR, body=SCOREBOARD)))
    assert a.evidence == b.evidence == "status 500, expected 200"
    assert a.title != b.title


def test_a_long_first_line_is_cut_to_what_evidence_keeps():
    (obs,) = run(web_check([watched(expect_status=204)], fetch=fetcher(body=SCOREBOARD)))
    said = obs.title.split(": ", 1)[1]
    assert obs.title.startswith("page answered 200: ")
    assert said == SCOREBOARD[:SHOWN] and len(said) == SHOWN < len(SCOREBOARD)


def test_an_empty_body_is_named_by_its_status_alone():
    # The recorded 500 with its body injected empty.
    (obs,) = run(web_check([watched()], fetch=fetcher(ERROR, body="")))
    assert obs.title == "page answered 500"


def test_only_the_first_line_of_a_multi_line_body_is_named():
    (obs,) = run(web_check([watched()], fetch=fetcher(ERROR)))
    assert "head" not in obs.title and "\n" not in obs.title and "\r" not in obs.title


def test_a_missing_field_is_quietly_wrong():
    (obs,) = run(web_check([watched(expect_json={"nope": 1})], fetch=fetcher(body=SCOREBOARD)))
    assert obs.kind is Kind.QUIETLY_WRONG and obs.evidence == "field nope is missing"


def test_a_html_body_where_json_is_expected_is_quietly_wrong():
    (obs,) = run(web_check([watched(expect_json={"events": 1})]))
    assert obs.kind is Kind.QUIETLY_WRONG and obs.evidence == "body is not JSON"


def test_a_json_list_where_an_object_is_expected_is_quietly_wrong():
    body = json.dumps(json.loads(SCOREBOARD)["events"])
    (obs,) = run(web_check([watched(expect_json={"events": 1})], fetch=fetcher(body=body)))
    assert obs.kind is Kind.QUIETLY_WRONG and obs.evidence == "body is not a JSON object"


def test_several_wrong_fields_are_all_named():
    (obs,) = run(
        web_check(
            [watched(expect_json={"nope": 1, "events": "none"})], fetch=fetcher(body=SCOREBOARD)
        )
    )
    assert obs.evidence.startswith("field nope is missing; events is ")


def test_without_expected_fields_only_the_status_counts():
    (obs,) = run(web_check([watched(expect_json=None)], fetch=fetcher(body=SCOREBOARD)))
    assert obs.ok


def test_one_unexpected_exception_for_a_url_leaves_the_others_reporting():
    async def fetch(url, timeout_s):
        if url == ERROR["url"]:
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")
        return PAGE["status"], PAGE["body"]

    bad, good = run(web_check([watched("broken"), watched()], fetch=fetch))
    assert not bad.ok and bad.kind is Kind.DOWN and bad.key == "url:broken"
    assert "UnicodeDecodeError" in bad.evidence
    assert good.ok and good.key == "url:page"


def test_web_check_schedule_is_a_multiple_of_the_tick_and_can_confirm():
    check = web_check([watched()])
    assert check.interval == timedelta(minutes=watch()["checks"]["web"]["every_min"])
    assert check.confirm == pace("web")["confirm"]
    assert check.watches_production
    assert not web_check([watched("broken")]).watches_production
    Runner(None, [check], lambda: None, **RUNNER)  # the interval-vs-confirm guard accepts it


# ---- CertCheck ----


def domains(production_of_other=False):
    return [
        WatchedDomain(DOMAIN, DOMAINS[0]["owner"], DOMAINS[0]["production"]),
        WatchedDomain(OTHER, DOMAINS[1]["owner"], production_of_other),
    ]


def cert_check(now, reader=None, **kw):
    args = dict(domains=domains()[:1], warn_days=WARN_DAYS, crit_days=CRIT_DAYS)
    return CertCheck(
        **{**args, **kw},
        timeout_s=CERT_TIMEOUT,
        reader=reader or (lambda domain, timeout_s: NOT_AFTER),
        clock=lambda: now,
        **pace("certs"),
    )


def expiry(check):
    return [o for o in run(check) if o.key.startswith("cert:")]


def failed_reads(check):
    return [o for o in run(check) if o.key.startswith("cert-read:") and not o.ok]


def days_before(days):
    return EXPIRY.astimezone(NY) - timedelta(days=days)


def test_a_certificate_inside_the_warning_window_is_heading_for_a_wall():
    days = (WARN_DAYS + CRIT_DAYS) // 2
    (obs,) = expiry(cert_check(days_before(days)))
    assert not obs.ok and obs.kind is Kind.HEADING_FOR_A_WALL
    assert obs.urgency is Urgency.WARNING and obs.owner == DOMAINS[0]["owner"]
    assert obs.key == f"cert:{DOMAIN}"
    assert obs.title == f"certificate of {DOMAIN} expires in {days} days"
    assert obs.evidence == (
        f"notAfter {EXPIRY.astimezone(NY).isoformat()}, {days} days left "
        f"(warn at {WARN_DAYS}, critical at {CRIT_DAYS})"
    )


def test_a_certificate_inside_the_critical_window_is_critical():
    (obs,) = expiry(cert_check(days_before(CRIT_DAYS - 1)))
    assert not obs.ok and obs.urgency is Urgency.CRITICAL


def test_the_window_edges_belong_to_the_nearer_band():
    second = timedelta(seconds=1)
    (at_warn,) = expiry(cert_check(days_before(WARN_DAYS)))
    (outside,) = expiry(cert_check(days_before(WARN_DAYS) - second))
    (at_crit,) = expiry(cert_check(days_before(CRIT_DAYS)))
    (above_crit,) = expiry(cert_check(days_before(CRIT_DAYS) - second))
    assert not at_warn.ok and at_warn.urgency is Urgency.WARNING
    assert outside.ok
    assert at_crit.urgency is Urgency.CRITICAL
    assert above_crit.urgency is Urgency.WARNING and not above_crit.ok


def test_an_expired_certificate_is_critical_and_a_far_one_is_ok():
    (gone,) = expiry(cert_check(days_before(-1)))
    (fine,) = expiry(cert_check(days_before(2 * WARN_DAYS)))
    assert gone.urgency is Urgency.CRITICAL and not gone.ok
    assert gone.title == f"certificate of {DOMAIN} has expired"
    assert fine.ok and fine.urgency is Urgency.WARNING


def test_each_recorded_certificate_reads_through_the_check():
    check = cert_check(
        days_before(2 * WARN_DAYS),
        reader=lambda domain, timeout_s: CERTS[domain]["notAfter"],
        domains=domains(),
    )
    found = {o.key: o for o in run(check)}
    assert set(found) == {f"{p}:{d}" for p in ("cert", "cert-read") for d in (DOMAIN, OTHER)}
    assert all(o.ok for o in found.values())
    other = datetime.strptime(CERTS[OTHER]["notAfter"], "%b %d %H:%M:%S %Y %Z")
    assert found[f"cert:{OTHER}"].evidence.startswith(
        f"notAfter {other.replace(tzinfo=timezone.utc).astimezone(NY).isoformat()}"
    )


def test_a_cert_reader_error_is_that_domains_own_warning_and_others_still_report():
    def reader(domain, timeout_s):
        if domain == DOMAIN:
            raise ssl.SSLError("handshake")
        return CERTS[domain]["notAfter"]

    check = cert_check(days_before(2 * WARN_DAYS), reader=reader, domains=domains())
    (bad,) = failed_reads(check)
    (fine,) = expiry(check)
    assert bad.key == f"cert-read:{DOMAIN}" and bad.urgency is Urgency.WARNING
    assert bad.title == f"cannot read the certificate for {DOMAIN}"
    assert bad.evidence == "SSLError" and bad.kind is Kind.DOWN
    assert fine.ok and fine.key == f"cert:{OTHER}"


def _verify_error(code):
    err = ssl.SSLCertVerificationError(1, "certificate verify failed")
    err.verify_code = code
    return err


def test_an_expired_certificate_refused_by_the_handshake_is_critical_for_production():
    def reader(domain, timeout_s):
        raise _verify_error(10)

    now = EXPIRY.astimezone(NY)
    (prod,) = expiry(cert_check(now, reader=reader))
    (dev,) = expiry(
        cert_check(
            now,
            reader=reader,
            domains=[WatchedDomain(DOMAIN, DOMAINS[0]["owner"], False)],
        )
    )
    assert not prod.ok and prod.urgency is Urgency.CRITICAL
    assert prod.kind is Kind.HEADING_FOR_A_WALL and "expired" in prod.title
    assert prod.key == f"cert:{DOMAIN}"
    assert dev.urgency is Urgency.WARNING


def test_a_read_failure_never_overwrites_a_critical_expiry_finding(tmp_path):
    from atlas.store import Store

    now = days_before(CRIT_DAYS // 2)
    store = Store(tmp_path / "f.db")
    readers = [
        lambda d, t: NOT_AFTER,
        lambda d, t: (_ for _ in ()).throw(TimeoutError("slow")),
        lambda d, t: NOT_AFTER,
    ]
    check = cert_check(now, reader=lambda d, t: readers[step](d, t))
    runner = Runner(store, [check], lambda: now, **RUNNER)

    def state():
        return store.find("certs", f"cert:{DOMAIN}"), store.find("certs", f"cert-read:{DOMAIN}")

    step = 0
    asyncio.run(runner.tick(now))
    expiry_f, read_f = state()
    assert expiry_f.status == "open" and expiry_f.urgency is Urgency.CRITICAL and read_f is None

    step = 1
    later = now + check.interval
    asyncio.run(runner.tick(later))
    expiry_f, read_f = state()
    assert expiry_f.status == "open" and expiry_f.urgency is Urgency.CRITICAL
    assert expiry_f.title.startswith(f"certificate of {DOMAIN} expires in ")
    assert read_f.status == "open" and read_f.urgency is Urgency.WARNING

    step = 2
    asyncio.run(runner.tick(later + check.interval))
    expiry_f, read_f = state()
    assert read_f.status == "recovered"
    assert expiry_f.status == "open" and expiry_f.urgency is Urgency.CRITICAL


def test_another_verification_error_is_a_read_failure_for_that_domain():
    def reader(domain, timeout_s):
        raise _verify_error(18)

    (obs,) = failed_reads(cert_check(EXPIRY, reader=reader))
    assert obs.title == f"cannot read the certificate for {DOMAIN}"
    assert "SSLCertVerificationError" in obs.evidence
    assert not expiry(cert_check(EXPIRY, reader=reader))


def test_a_malformed_not_after_is_that_domains_read_failure():
    (obs,) = failed_reads(cert_check(EXPIRY, reader=lambda d, t: "tomorrow"))
    assert obs.title.startswith("cannot read the certificate")
    assert obs.evidence == "ValueError"


def test_cert_schedule_is_a_fact_read_on_the_listed_interval():
    check = cert_check(EXPIRY)
    assert check.interval == timedelta(minutes=watch()["checks"]["certs"]["every_min"])
    assert check.confirm == pace("certs")["confirm"]
    assert check.confirm.failures == 1 and check.confirm.within == timedelta(0)
    assert not check.watches_production


def test_cert_windows_must_be_ordered():
    with pytest.raises(ValueError):
        cert_check(EXPIRY, warn_days=CRIT_DAYS - 1, crit_days=CRIT_DAYS)


# ---- URLs are redacted wherever Atlas writes one ----

# A URL with credentials built from recorded parts: the VM's scheme, host, port and path, and a
# token that is the sha256 of the recorded page (no real secret exists here).
_PARTS = urlsplit(ERROR["url"])
TOKEN = hashlib.sha256(PAGE["body"].encode()).hexdigest()
USER = TOKEN[16:24]  # the user name, another slice of the same recorded-page hash
REDACTED = f"{_PARTS.scheme}://{_PARTS.hostname}:{_PARTS.port}{_PARTS.path}"
SECRET_URL = (
    f"{_PARTS.scheme}://{USER}:{TOKEN[:16]}@{_PARTS.hostname}:{_PARTS.port}{_PARTS.path}"
    f"?token={TOKEN}#{TOKEN[:8]}"
)


def test_redact_url_keeps_scheme_host_port_and_path_only():
    assert redact_url(SECRET_URL) == REDACTED
    assert redact_url(PAGE["url"]) == PAGE["url"]
    host_only = f"https://{DOMAIN}/x"
    assert redact_url(host_only) == host_only


def _everything(obs):
    return " ".join(str(getattr(obs, f)) for f in obs.__dataclass_fields__)


def test_a_token_in_a_watched_url_appears_in_no_observation(caplog):
    caplog.set_level("DEBUG")
    for error in (None, asyncio.TimeoutError(), OSError("refused")):
        (obs,) = run(web_check([watched(url=SECRET_URL)], fetch=fetcher(error=error)))
        assert TOKEN[:8] not in _everything(obs) and f"{USER}:" not in _everything(obs)
        assert REDACTED in obs.first_check
    (bad,) = run(web_check([watched(url=SECRET_URL)], fetch=fetcher(ERROR)))
    assert TOKEN[:8] not in _everything(bad)
    assert TOKEN[:8] not in caplog.text


# ---- the real I/O defaults ----


async def _serving(routes):
    app = web.Application()
    app.add_routes(routes)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, site._server.sockets[0].getsockname()[1]


def test_default_fetch_reads_status_and_body_and_times_out():
    async def go():
        async def ok(request):
            return web.Response(text=PAGE["body"])

        async def slow(request):
            await asyncio.sleep(2)
            return web.Response(text=ERROR["body"])

        runner, port = await _serving([web.get("/ok", ok), web.get("/slow", slow)])
        try:
            got = await default_fetch(f"http://127.0.0.1:{port}/ok", 5.0)
            with pytest.raises(asyncio.TimeoutError):
                await default_fetch(f"http://127.0.0.1:{port}/slow", 0.2)
        finally:
            await runner.cleanup()
        return got

    assert asyncio.run(go()) == (PAGE["status"], PAGE["body"])


def test_default_fetch_does_not_follow_a_redirect():
    async def go():
        async def moved(request):
            raise web.HTTPFound("/ok")

        async def ok(request):
            return web.Response(text=PAGE["body"])

        runner, port = await _serving([web.get("/moved", moved), web.get("/ok", ok)])
        try:
            return await default_fetch(f"http://127.0.0.1:{port}/moved", 5.0)
        finally:
            await runner.cleanup()

    status, _body = asyncio.run(go())
    assert status == 302


def test_default_cert_reader_uses_the_domain_as_sni(monkeypatch):
    seen = {}

    class Sock:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class Tls(Sock):
        def getpeercert(self):
            return {"notAfter": NOT_AFTER}

    class Ctx:
        def wrap_socket(self, sock, server_hostname):
            seen["sni"] = server_hostname
            return Tls()

    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda addr, timeout: seen.update(addr=addr, t=timeout) or Sock(),
    )
    monkeypatch.setattr(ssl, "create_default_context", lambda: Ctx())
    assert default_cert_reader(DOMAIN, CERT_TIMEOUT) == NOT_AFTER
    assert seen == {"sni": DOMAIN, "addr": (DOMAIN, 443), "t": CERT_TIMEOUT}
