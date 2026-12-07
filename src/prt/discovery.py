"""Find printers and scanners on the LAN with mDNS/DNS-SD (Bonjour).

A printer in power save stops answering mDNS while the computer's print system (CUPS, as on
macOS) still lists it, so `discover` also reports the CUPS queues that point at a Bonjour
printer which did not answer, resolved from the system's Bonjour cache where it still can be.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from urllib.parse import parse_qs, unquote, urlsplit

from prt.models import Target

SERVICES = ["_ipp._tcp.local.", "_ipps._tcp.local.", "_uscan._tcp.local.", "_uscans._tcp.local."]
# Regtypes looked up in the system's Bonjour cache for a printer that did not answer.
CACHED_SERVICES = ["_ipp._tcp", "_ipps._tcp", "_uscan._tcp", "_uscans._tcp"]
MAX_PARALLEL_LOOKUPS = 16


@dataclass
class Discovered:
    name: str  # Bonjour instance name, e.g. "EPSON XP-6000 Series"
    host: str  # e.g. "EPSON721655.local"
    addresses: list[str] = field(default_factory=list)
    make_model: str | None = None
    uuid: str | None = None
    ipp: bool = False
    ipp_port: int = 631
    ipp_path: str = "/ipp/print"
    ipp_tls: bool = False
    scanner: bool = False
    scan_port: int | None = None
    scan_tls: bool | None = None
    scan_path: str = "/eSCL"
    admin_url: str | None = None
    # False for a printer the print system knows that did not answer just now (likely asleep).
    # Its host comes from the system's Bonjour cache, and is "" when the cache no longer has it.
    answered: bool = True

    @property
    def services(self) -> list[str]:
        out = []
        if self.ipp:
            out.append("ipps" if self.ipp_tls else "ipp")
        if self.scanner:
            out.append("escl")
        return out

    def suggested_name(self) -> str:
        base = (self.make_model or self.name).lower()
        for junk in (" series", "epson ", "hp ", "canon ", "brother "):
            base = base.replace(junk, " ")
        return "-".join(base.split())[:24] or "printer"

    def to_target(self, name: str | None = None) -> Target:
        return Target(
            name=name or self.suggested_name(),
            host=self.host,
            ipp_port=self.ipp_port,
            ipp_path=self.ipp_path,
            ipp_tls=self.ipp_tls,
            scan_port=self.scan_port,
            scan_tls=self.scan_tls,
            scan_path=self.scan_path,
        )


def _txt(info) -> dict[str, str]:
    out = {}
    for k, v in (info.properties or {}).items():
        key = k.decode(errors="replace") if isinstance(k, bytes) else str(k)
        val = v.decode(errors="replace") if isinstance(v, bytes) else ("" if v is None else str(v))
        out[key.lower()] = val
    return out


def merge(
    found: dict[str, Discovered],
    service: str,
    instance: str,
    host: str,
    port: int,
    addresses: list[str],
    txt: dict[str, str],
) -> None:
    """Fold one DNS-SD record into the per-device table (keyed by UUID, else host)."""
    key = (txt.get("uuid") or host).lower()
    d = found.get(key)
    if d is None:
        d = found[key] = Discovered(name=instance, host=host)
    d.addresses = sorted(set(d.addresses) | set(addresses))
    d.make_model = d.make_model or txt.get("ty") or None
    d.uuid = d.uuid or txt.get("uuid") or None
    d.admin_url = d.admin_url or txt.get("adminurl") or None
    if service.startswith("_ipp"):
        tls = service.startswith("_ipps")
        if not d.ipp or (d.ipp_tls and not tls):  # prefer plain IPP: fewer TLS quirks on embedded devices
            d.ipp, d.ipp_port, d.ipp_tls = True, port, tls
            d.ipp_path = "/" + (txt.get("rp") or "ipp/print").strip("/")
    elif service.startswith("_uscan"):
        tls = service.startswith("_uscans") or port == 443
        d.scanner, d.scan_port, d.scan_tls = True, port, tls
        d.scan_path = "/" + (txt.get("rs") or "eSCL").strip("/")


def discover(timeout: float = 3.0, system: bool = True) -> list[Discovered]:
    """Printers and scanners that answer mDNS within `timeout` seconds.

    With `system`, followed by the printers the print system knows that did not answer
    (`answered=False`, see `known_to_system`).
    """
    found = _browse(timeout)
    if system:
        found += known_to_system(found, timeout=min(timeout, 2.0))
    return found


def _browse(timeout: float) -> list[Discovered]:
    from zeroconf import ServiceBrowser, ServiceListener, Zeroconf

    found: dict[str, Discovered] = {}
    pending: list[tuple[str, str]] = []

    class Listener(ServiceListener):
        def add_service(self, zc, type_, name):
            pending.append((type_, name))

        def update_service(self, zc, type_, name):
            pending.append((type_, name))

        def remove_service(self, zc, type_, name):
            pass

    zc = Zeroconf()
    try:
        browsers = [ServiceBrowser(zc, s, Listener()) for s in SERVICES]
        deadline = time.monotonic() + timeout
        seen: set[tuple[str, str]] = set()
        while time.monotonic() < deadline or pending:
            if not pending:
                time.sleep(0.1)
                continue
            type_, name = pending.pop(0)
            if (type_, name) in seen:
                continue
            seen.add((type_, name))
            info = zc.get_service_info(type_, name, timeout=1500)
            if not info or not info.server:
                continue
            instance = name.removesuffix("." + type_)
            merge(found, type_, instance, info.server.rstrip("."), info.port or 0, info.parsed_addresses(), _txt(info))
        for b in browsers:
            b.cancel()
    finally:
        zc.close()
    return sorted(found.values(), key=lambda d: d.name.lower())


_DNSSD_NAME = re.compile(r"^(?P<name>.+)\.(?P<regtype>_ipps?\._tcp)\.local\.?$", re.IGNORECASE)


def cups_bonjour_queues(lpstat_v: str) -> list[tuple[str, str, str | None]]:
    """(instance name, regtype, UUID) of each CUPS queue whose device is a Bonjour IPP printer.

    Parses `lpstat -v` lines such as
    `device for Q: dnssd://Pantum%20M7100DW%20Series%20368C8F._ipps._tcp.local./?uuid=9467…`.
    """
    out = []
    for line in lpstat_v.splitlines():
        m = re.match(r"device for \S+?:\s+(dnssd://\S+)", line)
        if not m:
            continue
        uri = urlsplit(m.group(1))
        dm = _DNSSD_NAME.match(unquote(uri.netloc))
        if not dm:
            continue
        uuid = parse_qs(uri.query).get("uuid", [""])[0]
        out.append((dm["name"], dm["regtype"].lower(), uuid or None))
    return out


def _lookup_cached(instance: str, regtype: str, timeout: float) -> tuple[str, int, dict[str, str]] | None:
    """(host, port, TXT) of one Bonjour service from the system's DNS-SD cache, via `ippfind`."""
    fmt = "%s\t%s\t%s\t%s\t%s\n"
    fields = ["{service_hostname}", "{service_port}", "{txt_rp}", "{txt_rs}", "{txt_ty}"]
    cmd = ["ippfind", "-T", f"{timeout:g}", f"{instance}.{regtype}.local.", "-x", "printf", fmt, *fields, ";"]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 3)
    except (OSError, subprocess.SubprocessError):
        return None
    for line in res.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 5 and parts[0] and parts[1].isdigit():
            host, port, rp, rs, ty = parts
            return host.rstrip("."), int(port), {"rp": rp, "rs": rs, "ty": ty}
    return None


def known_to_system(found: list[Discovered], timeout: float = 2.0) -> list[Discovered]:
    """Printers the print system (CUPS) knows over Bonjour that are not in `found`.

    Each comes back with `answered=False`. Its host, ports and paths are read from the system's
    Bonjour cache with `ippfind` when it is installed and the cache still has them; otherwise the
    host is "" and the printer cannot be saved, only named.
    """
    if not shutil.which("lpstat"):
        return []
    try:
        lpstat = subprocess.run(
            ["lpstat", "-v"], capture_output=True, text=True, timeout=5, env={**os.environ, "LC_ALL": "C"}
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    uuids = {d.uuid.lower() for d in found if d.uuid}
    names = {d.name.lower() for d in found}
    missing: dict[str, tuple[str, str | None]] = {}  # one device can have several queues
    for name, _regtype, uuid in cups_bonjour_queues(lpstat):
        if (uuid and uuid.lower() in uuids) or name.lower() in names:
            continue
        missing.setdefault((uuid or name).lower(), (name, uuid))
    if not missing:
        return []

    resolved: dict[str, Discovered] = {}
    # An instance name starting with "-" would be read as an option by ippfind: name it only.
    jobs = [
        (key, name, uuid, rt)
        for key, (name, uuid) in missing.items()
        if not name.startswith("-")
        for rt in CACHED_SERVICES
    ]
    if jobs and shutil.which("ippfind"):
        with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL_LOOKUPS, len(jobs))) as pool:
            answers = list(pool.map(lambda j: _lookup_cached(j[1], j[3], timeout), jobs))
        for (key, name, uuid, rt), answer in zip(jobs, answers):
            if answer:
                host, port, txt = answer
                merge(resolved, rt, name, host, port, [], txt | {"uuid": key if uuid else ""})
    out = []
    for key, (name, uuid) in missing.items():
        d = resolved.get(key) if uuid else next((r for r in resolved.values() if r.name == name), None)
        if d is None or not d.ipp:
            d = Discovered(name=name, host="", uuid=uuid, ipp=True)
        d.uuid, d.answered = uuid, False
        out.append(d)
    return sorted(out, key=lambda d: d.name.lower())
