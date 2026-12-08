"""Web: URLs that answer as they should, and certificate expiry."""

import asyncio
import json
import socket
import ssl
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import aiohttp

from atlas.findings import Kind, Observation, Urgency
from atlas.runner import Confirm

NY = ZoneInfo("America/New_York")
TLS_PORT = 443
X509_V_ERR_CERT_HAS_EXPIRED = 10  # OpenSSL verify code
SHOWN = 60  # characters of a field value kept in evidence, and of a body's line in a title

Fetch = Callable[[str, float], Awaitable[tuple[int, str]]]
CertReader = Callable[[str, float], str]


@dataclass(frozen=True)
class WatchedURL:
    name: str
    url: str
    owner: str  # a label of the watch list's owners
    production: bool
    expect_status: int
    expect_json: dict[str, object] | None  # field -> value it must equal; None: status only
    timeout_s: float


@dataclass(frozen=True)
class WatchedDomain:
    domain: str
    owner: str  # a label of the watch list's owners
    production: bool = True


async def default_fetch(url: str, timeout_s: float) -> tuple[int, str]:
    """GET `url`, not following redirects (a redirect is its own status): (status, body text)."""
    timeout = aiohttp.ClientTimeout(total=timeout_s)
    async with (
        aiohttp.ClientSession(timeout=timeout) as session,
        session.get(url, allow_redirects=False) as response,
    ):
        return response.status, await response.text()


def default_cert_reader(domain: str, timeout_s: float) -> str:
    """The certificate's notAfter (e.g. 'Feb 22 23:53:08 2027 GMT'), with `domain` as SNI."""
    context = ssl.create_default_context()
    with (
        socket.create_connection((domain, TLS_PORT), timeout=timeout_s) as sock,
        context.wrap_socket(sock, server_hostname=domain) as tls,
    ):
        return tls.getpeercert()["notAfter"]


def redact_url(url: str) -> str:
    """scheme://host[:port]/path only: no userinfo, query or fragment (they may hold a token)."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{host}{port}{parts.path}"


def _first_line(body: str) -> str:
    """The body's first line; "" for an empty body."""
    return body.splitlines()[0] if body else ""


def _clip(value: object) -> str:
    return repr(value)[:SHOWN]


class WebCheck:
    name = "web"

    def __init__(
        self,
        urls: list[WatchedURL],
        fetch: Fetch = default_fetch,
        *,
        interval: timedelta,
        confirm: Confirm,
    ):
        self.interval, self.confirm = interval, confirm
        self.urls = urls
        self.watches_production = any(watched.production for watched in urls)
        self.fetch = fetch

    async def run(self) -> list[Observation]:
        return [await self._one(watched) for watched in self.urls]

    async def _one(self, watched: WatchedURL) -> Observation:
        def result(ok: bool, kind: Kind, title: str, evidence: str) -> Observation:
            return Observation(
                check=self.name,
                key=f"url:{watched.name}",
                ok=ok,
                kind=kind,
                urgency=Urgency.CRITICAL if watched.production else Urgency.WARNING,
                owner=watched.owner,
                title=title,
                evidence=evidence,
                affects="production" if watched.production else f"what {watched.name} serves",
                first_check=f"curl -si {redact_url(watched.url)}",
            )

        try:
            status, body = await self.fetch(watched.url, watched.timeout_s)
        except asyncio.TimeoutError:
            return result(
                False,
                Kind.DOWN,
                f"{watched.name} did not answer",
                f"timed out after {watched.timeout_s}s",
            )
        except Exception as exc:  # one URL's failure must not hide the others
            return result(False, Kind.DOWN, f"{watched.name} is unreachable", type(exc).__name__)
        if status != watched.expect_status:
            # The body's first line says why (a health check's own words), in the title only: the
            # evidence stays the status, so a body that counts seconds reopens nothing accepted.
            said = _first_line(body)[:SHOWN]
            return result(
                False,
                Kind.DOWN,
                f"{watched.name} answered {status}" + (f": {said}" if said else ""),
                f"status {status}, expected {watched.expect_status}",
            )
        wrong = self._wrong_fields(watched, body)
        if wrong:
            return result(
                False,
                Kind.QUIETLY_WRONG,
                f"{watched.name} answers {status} but its body says otherwise",
                wrong,
            )
        return result(True, Kind.DOWN, f"{watched.name} is fine", f"status {status}")

    @staticmethod
    def _wrong_fields(watched: WatchedURL, body: str) -> str:
        if not watched.expect_json:
            return ""
        try:
            data = json.loads(body)
        except ValueError:
            return "body is not JSON"
        if not isinstance(data, dict):
            return "body is not a JSON object"
        problems = []
        for field, expected in watched.expect_json.items():
            if field not in data:
                problems.append(f"field {field} is missing")
            elif data[field] != expected:
                problems.append(f"{field} is {_clip(data[field])}, expected {_clip(expected)}")
        return "; ".join(problems)


class CertCheck:
    name = "certs"
    watches_production = False  # an expiry is weeks away; each domain's read has its own slot

    def __init__(
        self,
        domains: list[WatchedDomain],
        warn_days: int,
        crit_days: int,
        timeout_s: float,
        reader: CertReader = default_cert_reader,
        clock: Callable[[], datetime] | None = None,
        *,
        interval: timedelta,
        confirm: Confirm,
    ):
        self.interval, self.confirm = interval, confirm
        if crit_days > warn_days:
            raise ValueError("crit_days must not exceed warn_days")
        self.domains = domains
        self.warn_days = warn_days
        self.crit_days = crit_days
        self.timeout_s = timeout_s
        self.reader = reader
        self.clock = clock or (lambda: datetime.now(NY))

    async def run(self) -> list[Observation]:
        now = self.clock()
        found: list[Observation] = []
        for watched in self.domains:
            found += await self._one(watched, now)
        return found

    async def _one(self, watched: WatchedDomain, now: datetime) -> list[Observation]:
        """The expiry reading (cert:<domain>) and the read slot (cert-read:<domain>). A failed
        read reports only the read slot, so it never touches the expiry finding."""
        try:
            raw = await asyncio.to_thread(self.reader, watched.domain, self.timeout_s)
            expiry = datetime.strptime(raw, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
        except ssl.SSLCertVerificationError as exc:
            if exc.verify_code == X509_V_ERR_CERT_HAS_EXPIRED:
                return [
                    self._observation(
                        watched,
                        False,
                        Urgency.CRITICAL if watched.production else Urgency.WARNING,
                        f"certificate of {watched.domain} has expired",
                        "the TLS handshake was refused: certificate has expired",
                        fingerprint=f"cert {watched.domain} expired",
                    ),
                    self._read_slot(watched, None),
                ]
            return [self._read_slot(watched, exc)]
        except Exception as exc:  # one domain's failure must not hide the others
            return [self._read_slot(watched, exc)]
        left = expiry - now
        days = left.days
        ok = left > timedelta(days=self.warn_days)
        critical = left <= timedelta(days=self.crit_days)
        if left <= timedelta(0):
            title = f"certificate of {watched.domain} has expired"
            band = "expired"
        else:
            title = f"certificate of {watched.domain} expires in {days} days"
            band = "within crit" if critical else "beyond warn" if ok else "within warn"
        evidence = (
            f"notAfter {expiry.astimezone(NY).isoformat()}, {days} days left "
            f"(warn at {self.warn_days}, critical at {self.crit_days})"
        )
        reading = self._observation(
            watched,
            ok,
            Urgency.CRITICAL if critical else Urgency.WARNING,
            title,
            evidence,
            fingerprint=f"cert {watched.domain} {band}",
        )
        return [reading, self._read_slot(watched, None)]

    def _read_slot(self, watched: WatchedDomain, exc: Exception | None) -> Observation:
        """ok when the certificate could be read (or refused as expired); else the failure."""
        return self._observation(
            watched,
            exc is None,
            Urgency.WARNING,
            f"cannot read the certificate for {watched.domain}",
            "read" if exc is None else type(exc).__name__,
            Kind.DOWN,
            key=f"cert-read:{watched.domain}",
        )

    def _observation(
        self,
        watched: WatchedDomain,
        ok: bool,
        urgency: Urgency,
        title: str,
        evidence: str,
        kind: Kind = Kind.HEADING_FOR_A_WALL,
        key: str | None = None,
        fingerprint: str = "",
    ) -> Observation:
        return Observation(
            check=self.name,
            key=key or f"cert:{watched.domain}",
            fingerprint=fingerprint,
            ok=ok,
            kind=kind,
            urgency=urgency,
            owner=watched.owner,
            title=title,
            evidence=evidence,
            affects=f"everything served on {watched.domain}",
            first_check=(
                f"openssl s_client -connect {watched.domain}:443 -servername {watched.domain}"
            ),
        )
