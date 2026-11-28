"""Safety checks that run before ink-consuming maintenance."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from prt.models import Ink, Status


@dataclass
class Preflight:
    ok: bool
    blockers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def head_clean_preflight(status: Status) -> Preflight:
    """Head cleaning flushes ink into the waste pad. Refuse when that would hurt."""
    blockers, warnings = [], []
    if status.state in ("unknown", "") or not status.inks:
        blockers.append("printer status is unknown — refresh and try again")
    for ink in status.inks:
        if ink.level is None:
            blockers.append(f"{ink.name} level is unknown")
        elif ink.level <= ink.low:
            blockers.append(
                f"{ink.name} is at {ink.level}% (low level {ink.low}%) — "
                "cleaning may empty it; replace the cartridge first"
            )
    if status.waste in ("almost-full", "full"):
        blockers.append(
            f"waste ink pad is {status.waste.replace('-', ' ')} — "
            "each cleaning adds to it; the printer may lock up when it is full"
        )
    if status.state == "processing":
        blockers.append("printer is busy printing — wait for the job to finish")
    if status.state == "offline":
        blockers.append("printer is offline")
    if not blockers:
        warnings.append("head cleaning uses ink; run a nozzle check first to see if it is needed")
    return Preflight(ok=not blockers, blockers=blockers, warnings=warnings)


def nozzle_check_preflight(status: Status) -> Preflight:
    blockers, warnings = [], []
    if status.state == "offline":
        blockers.append("printer is offline")
    if status.state == "processing":
        blockers.append("printer is busy printing — wait for the job to finish")
    if not any(t.media for t in status.trays):
        warnings.append("no paper reported in any tray — load A4/Letter paper first")
    warnings.append("prints one page using a small amount of each ink")
    return Preflight(ok=not blockers, blockers=blockers, warnings=warnings)


# --- Ink cartridge replacement guide ----------------------------------------------------
# No printer prt knows of takes a network command that moves the head to the replacement position
# (ESC/P2 remote mode has none, IPP neither), so the swap is guided: which cartridges, which panel steps.

PANEL_STEPS = {
    # Epson XP-6000 User's Guide, "Removing and Installing Ink Cartridges" (the XP-6100 shares it).
    ("XP-6000", "XP-6100"): (
        "Have the new cartridges ready: put each one in straight after taking the old one out.",
        "On the printer's panel select Maintenance > Ink Cartridge(s) Replacement > Next > Start "
        "(or follow the ink expended message if the panel shows one).",
        "Lift the scanner unit until it clicks. The print head moves to the replacement position; "
        "never move it by hand.",
        "Squeeze the tab on each old cartridge and lift it straight out. Shake a new black cartridge "
        "4-5 times (not the colours), remove its cap and push it down until it clicks.",
        "Lower the scanner unit and select Completed on the panel. The printer then charges the ink "
        "for a minute or two.",
    ),
}
GENERIC_STEPS = (
    "Have the new cartridges ready: put each one in straight after taking the old one out.",
    "Use the ink replacement option on the printer's panel, or open its cover, as its manual describes. "
    "Never move the print head by hand.",
    "Swap the cartridges, close the printer and confirm on its panel. It may then charge the ink for a minute.",
)


@dataclass
class InkSwapGuide:
    replace: list[Ink]  # expended or nearly: swap these
    low: list[Ink]  # low but still printing: swap now or soon
    steps: list[str]
    model_specific: bool  # the steps name this model's panel menus
    warnings: list[str] = field(default_factory=list)


def ink_replacement_guide(status: Status, model: str | None) -> InkSwapGuide:
    """Which cartridges to swap and how, for the printer's model. Sends nothing to the printer."""
    steps = next((s for models, s in PANEL_STEPS.items() if model and any(m in model for m in models)), None)
    warnings = []
    if status.state == "offline":
        warnings.append("printer is offline — turn it on: the head moves to the replacement position only then")
    if status.state == "processing":
        warnings.append("printer is busy printing — wait for the job to finish before opening it")
    if not status.inks:
        warnings.append("the printer reports no cartridges")
    replace = [i for i in status.inks if i.state == "replace"]
    low = [i for i in status.inks if i.state == "low"]
    return InkSwapGuide(
        replace=replace,
        low=low,
        steps=list(steps or GENERIC_STEPS),
        model_specific=steps is not None,
        warnings=warnings,
    )


def ink_swap_result(before: Status, after: Status) -> list[dict[str, object]]:
    """Each cartridge's level before and after a swap: `replaced` when it went up by 10 points or
    more, or from low to ok; `unchanged` otherwise; `unknown` when either level is not reported."""
    old = {i.name: i for i in before.inks}
    out: list[dict[str, object]] = []
    for ink in after.inks:
        prev = old.get(ink.name)
        was = prev.level if prev else None
        if was is None or ink.level is None:
            result = "unknown"
        elif ink.level - was >= 10 or (prev is not None and prev.state in ("low", "replace") and ink.state == "ok"):
            result = "replaced"
        else:
            result = "unchanged"
        out.append({"name": ink.name, "before": was, "after": ink.level, "result": result})
    return out


SWAP_CHECK_EVERY = 5.0  # seconds between status reads while the printer charges new ink
SWAP_CHECK_TIMEOUT = 90.0  # how long to wait for it by default


def wait_until_charged(
    read_status: Callable[[], Status], timeout: float, on_busy: Callable[[], None] | None = None
) -> Status:
    """Re-read the status until the printer stops charging ink (state ``processing``) or ``timeout`` passes.
    ``on_busy`` is called once, the first time the printer is found busy."""
    deadline = time.monotonic() + timeout
    told = False
    while True:
        st = read_status()
        if st.state != "processing" or time.monotonic() >= deadline:
            return st
        if on_busy and not told:
            on_busy()
            told = True
        time.sleep(SWAP_CHECK_EVERY)


def ink_swap_report(results: list[dict[str, object]], swap: list[str], after: Status) -> list[tuple[str, str, str]]:
    """(level, message, detail) lines for a checked swap: each cartridge that went up, each one that needed
    replacing and did not, and a note when the printer is still charging."""
    lines = []
    for r in results:
        name = str(r["name"]).replace(" ink", "")
        if r["result"] == "replaced":
            lines.append(("ok", f"{name} replaced", f"{r['before']}% → {r['after']}%"))
        elif r["name"] in swap:
            lines.append(
                (
                    "warn",
                    f"{name} still reads {r['after']}%",
                    "if you swapped it, the printer may still be charging — check with `prt ink` in a minute",
                )
            )
    if after.state == "processing":
        lines.append(("info", "the printer is still charging the ink", "check with `prt ink` in a minute"))
    return lines
