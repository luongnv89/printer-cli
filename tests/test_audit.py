"""prt audit: findings and verdict, SNMP facts, address lookup, and the overview/status fixes that came with it (#91)."""

import json
import socket

import pytest

from prt import audit, cache
from prt.cli import main
from prt.drivers.fake import FakeDriver
from prt.drivers.ipp import IPPDriver, firmware_version, model_name
from prt.models import Alert, Ink, PrinterInfo, Severity, Status, Target
from prt.transport import resolve, snmp


def run(capsys, *args):
    code = main(list(args))
    out, err = capsys.readouterr()
    return code, out, err


def _error(err):
    return json.loads(err.splitlines()[-1])["error"]


# --- firmware, model, duplicate reasons ------------------------------------------------------

# A Pantum M7100DW lists three firmware components and a placeholder model in its device ID.
PANTUM = {
    "printer-make-and-model": "Pantum M7100DW Series",
    "printer-device-id": "MFG:Pantum;CMD:DW-PS,DW-PCL,URF;MDL:-Printer;CLS:PRINTER;DES:Pantum;",
    "printer-firmware-name": ["IPP", "URF", "FirmwareVersion"],
    "printer-firmware-string-version": ["2.0", "1.5", "2.A.0.7"],
}


def test_firmware_components_give_one_version_string():
    assert firmware_version(PANTUM) == "2.A.0.7"
    assert firmware_version({"printer-firmware-string-version": "20.50.NU30Q6"}) == "20.50.NU30Q6"
    unnamed = {"printer-firmware-string-version": ["1.0", "2.0"]}
    assert firmware_version(unnamed) == "1.0, 2.0"
    assert firmware_version({}) is None
    same = {"printer-firmware-name": ["Firmware", "Firmware"], "printer-firmware-string-version": ["1", "2"]}
    assert firmware_version(same) == "1, 2"


def test_overview_never_shows_a_python_list_for_firmware():
    info = IPPDriver(Target("pantum", "printer.invalid")).parse_info(PANTUM)
    assert info.firmware == "2.A.0.7" and isinstance(info.firmware, str)
    assert info.extra["firmware_components"] == {"IPP": "2.0", "URF": "1.5", "FirmwareVersion": "2.A.0.7"}


def test_a_placeholder_model_falls_back_to_make_and_model():
    info = IPPDriver(Target("pantum", "printer.invalid")).parse_info(PANTUM)
    assert info.model == "M7100DW Series" and info.vendor == "Pantum"
    assert model_name("XP-6000 Series", "EPSON XP-6000 Series", "EPSON") == "XP-6000 Series"
    assert model_name(None, "HP OfficeJet Pro 6970", "HP") == "OfficeJet Pro 6970"
    assert model_name("-Printer", "Pantum", "Pantum") is None


def test_a_reason_sent_twice_gives_one_alert():
    attrs = {"printer-state": 3, "printer-state-reasons": ["marker-waste-full-warning"] * 2}
    st = IPPDriver(Target("p", "printer.invalid")).parse_status(attrs)
    assert [a.code for a in st.alerts] == ["marker-waste-full-warning"]
    assert st.reasons == ["marker-waste-full-warning"] and st.waste == "full"


def test_a_cached_status_with_a_repeated_alert_loads_it_once():
    twice = Alert("marker-waste-full-warning", Severity.WARNING, "waste ink pad full — printer needs service")
    cache.save("ghost", Status(state="idle", alerts=[twice, twice], reasons=[twice.code, twice.code]))
    st = cache.load("ghost")
    assert st is not None and len(st.alerts) == 1 and st.reasons == [twice.code]


# --- SNMP facts ---------------------------------------------------------------------------------


def _agent(answers, silent_after=None):
    """A fake snmp.get: answers one OID per request, an error for the others; silent after N requests."""
    asked = []

    def get(host, oids, community="public", timeout=2.0, retries=1, port=161):
        asked.append(oids[0])
        if silent_after is not None and len(asked) > silent_after:
            raise snmp.NoResponse("no SNMP response")
        if oids[0] not in answers:
            raise snmp.SNMPError("SNMP error-status 2")
        return {oids[0]: answers[oids[0]]}

    return get, asked


def test_snmp_facts_one_object_at_a_time(monkeypatch):
    get, _ = _agent(
        {
            snmp.SYS_DESCR: b"MFG:Pantum;MDL:M7100DW series;",
            snmp.SYS_NAME: b"M7100DW",
            snmp.SYS_LOCATION: b"unknown",
            snmp.PRT_SERIAL: b"",
            snmp.SYS_UPTIME: 30642,
            snmp.IF_PHYS_ADDRESS.format(1): b"",
            snmp.IF_PHYS_ADDRESS.format(2): bytes([0, 0, 0x5E, 0, 0x53, 1]),
        }
    )
    monkeypatch.setattr(snmp, "get", get)
    facts = snmp.facts("printer.invalid")
    assert facts == {
        "sys_descr": "MFG:Pantum;MDL:M7100DW series;",
        "sys_name": "M7100DW",
        "uptime_seconds": 306,
        "mac": "00:00:5e:00:53:01",
    }


def test_snmp_facts_from_a_silent_printer_are_empty(monkeypatch):
    get, asked = _agent({}, silent_after=0)
    monkeypatch.setattr(snmp, "get", get)
    assert snmp.facts("printer.invalid") == {} and len(asked) == 1


def test_snmp_facts_stop_when_the_printer_goes_quiet(monkeypatch):
    get, asked = _agent({snmp.SYS_DESCR: b"Printer", snmp.SYS_NAME: b"P1"}, silent_after=3)
    monkeypatch.setattr(snmp, "get", get)
    assert snmp.facts("printer.invalid") == {"sys_descr": "Printer", "sys_name": "P1"}
    assert len(asked) == 4  # the question it did not answer is the last one asked


def test_a_malformed_snmp_reply_is_an_snmp_error():
    for data in (b"\x30", b"\x30\x03\x02\x01\x00", b"\x30\x0b\x02\x01\x00\x04\x00\xa2\x04\x02\x01\x01\x02"):
        with pytest.raises(snmp.SNMPError):
            snmp.decode_response(data)


def test_snmp_facts_survive_one_lost_packet(monkeypatch):
    lost = []

    def get(host, oids, community="public", timeout=2.0, retries=1, port=161):
        if oids[0] == snmp.SYS_NAME and not lost:
            lost.append(oids[0])
            if not retries:
                raise snmp.NoResponse("no SNMP response")
        if oids[0] in (snmp.SYS_DESCR, snmp.SYS_NAME):
            return {oids[0]: b"P1"}
        raise snmp.SNMPError("SNMP error-status 2")

    monkeypatch.setattr(snmp, "get", get)
    assert snmp.facts("printer.invalid") == {"sys_descr": "P1", "sys_name": "P1"}


def test_snmp_text_drops_control_characters():
    assert snmp._text(b"Office\x1b[2J 2") == "Office[2J 2"
    assert snmp._text(b"\x00\x00") is None


# --- addresses -------------------------------------------------------------------------------------


def test_addresses_ipv4_first_without_link_local(monkeypatch):
    infos = [
        (socket.AF_INET6, 1, 6, "", ("fe80::1%en0", 0, 0, 4)),
        (socket.AF_INET6, 1, 6, "", ("2001:db8::7", 0, 0, 0)),
        (socket.AF_INET, 1, 6, "", ("192.0.2.7", 0)),
        (socket.AF_INET, 1, 6, "", ("192.0.2.7", 0)),
    ]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: infos)
    assert resolve.addresses("printer.local") == ["192.0.2.7", "2001:db8::7"]


def test_a_self_assigned_ipv4_address_is_kept(monkeypatch):
    infos = [(socket.AF_INET, 1, 6, "", ("169.254.10.20", 0))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: infos)
    assert resolve.addresses("printer.local") == ["169.254.10.20"]


def test_addresses_of_an_ip_and_of_a_name_that_does_not_resolve(monkeypatch):
    assert resolve.addresses("192.0.2.9") == ["192.0.2.9"]

    def fail(*a, **k):
        raise socket.gaierror("nodename nor servname provided")

    monkeypatch.setattr(socket, "getaddrinfo", fail)
    assert resolve.addresses("gone.local") == []


# --- findings ------------------------------------------------------------------------------------------


def test_findings_worst_first_and_the_verdict():
    st = FakeDriver().status()
    found = audit.findings(st, reachable=True)
    assert [f.severity for f in found] == sorted((f.severity for f in found), key=audit.SEVERITY_ORDER.index)
    assert audit.verdict(found) == "err"
    assert audit.verdict([]) == "ok"
    assert audit.verdict([audit.Finding(Severity.INFO, "note", "a note")]) == "ok"


def test_findings_for_a_printer_that_is_not_answering_or_stopped():
    assert audit.findings(Status(state="offline", stale=True), reachable=False)[0].code == "unreachable"
    assert audit.findings(Status(state="stopped"), reachable=True)[0].severity == Severity.ERROR
    assert audit.findings(Status(state="idle", accepting=False), reachable=True)[0].code == "not-accepting-jobs"


def test_a_full_waste_pad_is_an_error_with_or_without_an_alert():
    plain = audit.findings(Status(state="idle", waste="full"), reachable=True)
    assert [(f.severity, f.code) for f in plain] == [(Severity.ERROR, "waste-full")]
    warned = Alert("marker-waste-full-warning", Severity.WARNING, "waste ink pad full — printer needs service")
    found = audit.findings(Status(state="idle", waste="full", alerts=[warned]), reachable=True)
    assert [(f.severity, f.code) for f in found] == [(Severity.ERROR, "marker-waste-full-warning")]


def test_snmp_fills_what_ipp_left_out():
    info = PrinterInfo(name="p", make_model="P", vendor="P", host="h", driver="ipp", serial="KEEP")
    audit.fill_from_snmp(info, {"serial": "SNMP", "page_count": 12, "uptime_seconds": 60})
    assert (info.serial, info.page_count, info.uptime_seconds) == ("KEEP", 12, 60)


# --- the command -----------------------------------------------------------------------------------------


def test_audit_plain(capsys):
    code, out, _ = run(capsys, "-p", "demo", "audit")
    lines = out.splitlines()
    assert code == 0 and lines[0] == "verdict\terr"
    assert "finding\terror\tink-c\tCyan 1% — replace cartridge" in lines
    assert "network\taddresses\t192.0.2.10" in lines and "network\tmac\t00:00:5e:00:53:01" in lines
    assert "hardware\tpages printed\t1,538" in lines and "software\tfirmware\t20.50.NU30Q6" in lines
    assert "job\t42\tnozzle-check\tcompleted\tprt\t1" in lines
    assert not any(ln.startswith("alert\t") for ln in lines)  # the alerts are the findings


def test_audit_json(capsys):
    code, out, _ = run(capsys, "-p", "demo", "audit", "-f", "json")
    data = json.loads(out)
    assert code == 0 and data["reachable"] is True and data["verdict"] == "err"
    assert data["network"]["addresses"] == ["192.0.2.10"] and data["network"]["mac"] == "00:00:5e:00:53:01"
    assert data["info"]["serial"] == "X00000000" and data["info"]["page_count"] == 1538
    assert data["status"]["state"] == "idle" and [j["id"] for j in data["jobs"]] == [41, 42]
    assert {"severity", "code", "message"} <= set(data["findings"][0])


def test_audit_boxed(capsys, monkeypatch):
    monkeypatch.setenv("FORCE_COLOR", "1")
    code, out, _ = run(capsys, "-p", "demo", "audit")
    assert code == 0 and "audit · EPSON XP-6000 Series · demo" in out
    assert "findings" in out and "recent jobs" in out and "err · 4 findings" in out


def test_audit_needs_no_yes_in_agent_mode(capsys, monkeypatch):
    monkeypatch.setenv("PRT_AGENT", "1")
    code, out, _ = run(capsys, "-p", "demo", "audit", "-f", "json")
    assert code == 0 and json.loads(out)["verdict"] == "err"


def test_audit_sends_nothing_to_print(capsys, monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("audit must not print")

    for name in ("submit", "print_file", "send_raw", "identify", "test_page", "nozzle_check", "head_clean"):
        monkeypatch.setattr(FakeDriver, name, refuse)
    assert run(capsys, "-p", "demo", "audit")[0] == 0


@pytest.fixture
def ghost(capsys, monkeypatch):
    """A saved printer that does not answer, with a status cached from earlier; SNMP stays silent."""
    monkeypatch.setattr(snmp, "facts", lambda *a, **k: {})
    st = FakeDriver().status()
    st.inks = [Ink("Black ink", "#000000", 80)]
    cache.save("ghost", st)
    assert run(capsys, "printers", "add", "ghost", "127.0.0.1")[0] == 0


def test_audit_of_a_printer_that_is_not_answering(capsys, ghost):
    code, out, err = run(capsys, "--timeout", "0.5", "-p", "ghost", "-f", "json", "audit")
    data = json.loads(out)
    assert code == 1 and _error(err)["kind"] == "stale"
    assert data["reachable"] is False and data["info"] is None and data["status"]["stale"] is True
    assert data["findings"][0]["code"] == "unreachable" and data["network"]["addresses"] == ["127.0.0.1"]
    code, out, _ = run(capsys, "--timeout", "0.5", "-p", "ghost", "audit")
    assert code == 1 and out.startswith("verdict\terr\nfinding\terror\tunreachable")
    assert "network\thost\t127.0.0.1" in out


def test_audit_of_a_printer_that_is_not_answering_boxed(capsys, ghost, monkeypatch):
    monkeypatch.setenv("FORCE_COLOR", "1")
    code, out, _ = run(capsys, "--timeout", "0.5", "-p", "ghost", "audit")
    assert code == 1 and "audit · ghost\x1b" in out and "not answering" in out
    assert "last seen" in out and "err · " in out and "cached" in out
    assert "snmp" not in out  # nothing to show when SNMP did not answer


def test_two_cartridges_sharing_a_short_label_keep_an_alert_each():
    inks = {"printer-state": 3, "marker-names": ["Photo Blue ink", "Pale Blue ink"], "marker-levels": [10, 12]}
    st = IPPDriver(Target("p", "printer.invalid")).parse_status(inks)
    assert [a.code for a in st.alerts] == ["ink-pb", "ink-pb"] and len({a.message for a in st.alerts}) == 2


def test_audit_without_an_answer_or_a_cache_fails(capsys, monkeypatch):
    monkeypatch.setattr(snmp, "facts", lambda *a, **k: {})
    code, out, err = run(capsys, "--timeout", "0.5", "-p", "127.0.0.1", "-f", "json", "audit")
    assert code == 1 and out == "" and _error(err)["kind"] == "unreachable"
