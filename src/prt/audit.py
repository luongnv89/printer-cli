"""`prt audit`: what needs attention on a printer, from what prt reads of it. Read-only: nothing here prints.

The CLI gathers the reads (IPP attributes, status, jobs, scanner, SNMP, the host's addresses); this module turns
them into findings and a verdict, and fills the gaps IPP leaves from SNMP.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from prt.drivers.base import Driver
from prt.models import PrinterInfo, Severity, Status, Target
from prt.transport import resolve, snmp

SEVERITY_ORDER = [Severity.ERROR, Severity.WARNING, Severity.INFO]
VERDICT = {Severity.ERROR: "err", Severity.WARNING: "warn"}

# Waste-pad states `Status.waste` reports that need attention, when no alert already says so.
WASTE_FINDINGS = {
    "full": (Severity.ERROR, "waste ink pad full — printer needs service"),
    "almost-full": (Severity.WARNING, "waste ink pad almost full — service soon"),
}


@dataclass
class Finding:
    severity: Severity
    code: str
    message: str


def findings(st: Status, reachable: bool) -> list[Finding]:
    """What needs attention, worst first: not answering, stopped, refusing jobs, the printer's alerts, the waste pad."""
    out: list[Finding] = []
    if not reachable:
        out.append(Finding(Severity.ERROR, "unreachable", "not answering — status is the last one seen"))
    elif st.state == "stopped":
        out.append(Finding(Severity.ERROR, "stopped", "printer stopped — see its panel"))
    elif not st.accepting:
        out.append(Finding(Severity.WARNING, "not-accepting-jobs", "printer is not accepting jobs"))
    # A full waste pad stops the printer, whatever severity its reason carried (an Epson sends "-warning").
    out += [
        Finding(Severity.ERROR if a.code.startswith("marker-waste-full") else a.severity, a.code, a.message)
        for a in st.alerts
    ]
    if st.waste in WASTE_FINDINGS and not any(a.code.startswith("marker-waste") for a in st.alerts):
        severity, message = WASTE_FINDINGS[st.waste]
        out.append(Finding(severity, f"waste-{st.waste}", message))
    out.sort(key=lambda f: SEVERITY_ORDER.index(f.severity))
    return out


def verdict(found: list[Finding]) -> str:
    """`err` when anything is an error, `warn` when anything is a warning, else `ok` (notes do not count)."""
    for severity in (Severity.ERROR, Severity.WARNING):
        if any(f.severity == severity for f in found):
            return VERDICT[severity]
    return "ok"


def network_facts(d: Driver | None, target: Target, timeout: float) -> tuple[list[str], dict[str, Any]]:
    """The host's IP addresses and the printer's SNMP facts, through the driver when there is one."""
    if d is not None:
        return d.addresses(), d.snmp_facts()
    return resolve.addresses(target.host), snmp.facts(target.host, target.snmp_community, timeout=min(timeout, 1.5))


def fill_from_snmp(info: PrinterInfo, facts: dict[str, Any]) -> None:
    """Serial, page count and uptime from SNMP where IPP did not give them."""
    if not info.serial and facts.get("serial"):
        info.serial = facts["serial"]
    if info.page_count is None and isinstance(facts.get("page_count"), int):
        info.page_count = facts["page_count"]
    if info.uptime_seconds is None and isinstance(facts.get("uptime_seconds"), int):
        info.uptime_seconds = facts["uptime_seconds"]
