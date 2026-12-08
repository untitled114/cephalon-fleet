"""Atlas's checks, and the ones his watch list configures.

The watch list configures a check by having its section (atlas.config's kinds); this package
builds each kind every Atlas has, and build_checks builds what the watch list configures, the
add-on's kinds included, in rank order. Nothing here reads a source: the checks read when they
run.
"""

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import TYPE_CHECKING

from atlas.checks.deploys import DeploysCheck
from atlas.checks.host import HostCheck
from atlas.checks.snapshot import SnapshotCheck
from atlas.checks.units import UnitsCheck
from atlas.checks.web import CertCheck, WebCheck

if TYPE_CHECKING:  # pragma: no cover
    from atlas.config import Settings

Clock = Callable[[], datetime]


def pace(settings: "Settings", name: str) -> dict:
    """The check's interval and confirm from the watch list (checks.<name>)."""
    return settings.watch.checks[name].as_kwargs()


def build_units(settings: "Settings", watched, clock: Clock, extras: Mapping) -> UnitsCheck:
    return UnitsCheck(watched.units, watched.restarts, clock=clock, **pace(settings, "units"))


def build_snapshot(settings: "Settings", watched, clock: Clock, extras: Mapping) -> SnapshotCheck:
    return SnapshotCheck(
        path=watched.path,
        max_age=watched.max_age,
        containers=watched.containers,
        journal_over_cap_pct=watched.journal_over_cap_pct,
        clock=clock,
        flapping=watched.flapping,
        sections=watched.sections,
        **pace(settings, "snapshot"),
    )


def build_host(settings: "Settings", watched, clock: Clock, extras: Mapping) -> HostCheck:
    return HostCheck(
        watched.mounts,
        watched.disk_warn_pct,
        watched.disk_crit_pct,
        watched.mem_warn_pct,
        **pace(settings, "host"),
    )


def build_web(settings: "Settings", watched, clock: Clock, extras: Mapping) -> WebCheck:
    return WebCheck(watched, **pace(settings, "web"))


def build_certs(settings: "Settings", watched, clock: Clock, extras: Mapping) -> CertCheck:
    return CertCheck(
        watched.domains,
        watched.warn_days,
        watched.crit_days,
        watched.timeout_s,
        clock=clock,
        **pace(settings, "certs"),
    )


def build_deploys(settings: "Settings", watched, clock: Clock, extras: Mapping) -> DeploysCheck:
    return DeploysCheck(watched, settings.state_dir / "deploys.json", **pace(settings, "deploys"))


def build_checks(settings: "Settings", clock: Clock, **extras) -> list:
    """Each check the watch list configures, in rank order. `extras` reach every kind's build
    (a reader a test hands in, for example)."""
    watch = settings.watch
    return [
        kind.build(settings, watch.configured[kind.name], clock, extras) for kind in watch.kinds
    ]
