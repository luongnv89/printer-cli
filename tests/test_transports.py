from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from prt.discovery import Discovered, cups_bonjour_queues, known_to_system, merge
from prt.models import PrintOptions, ScanSettings
from prt.printing import cups_print, match_queue
from prt.transport import escl, snmp

CAPS = (Path(__file__).parent / "fixtures" / "escl-caps.xml").read_bytes()
# An internal entity: harmless here, but the same DTD trick makes billion-laughs and external-entity payloads.
ENTITY_CAPS = (
    b'<!DOCTYPE x [<!ENTITY m "Evil Scanner">]>'
    b'<scan:ScannerCapabilities xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"'
    b' xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm">'
    b"<pwg:MakeAndModel>&m;</pwg:MakeAndModel>"
    b"<scan:XResolution>300</scan:XResolution>"
    b"</scan:ScannerCapabilities>"
)
ENTITY_STATE = (
    b'<!DOCTYPE x [<!ENTITY s "Idle">]>'
    b'<scan:ScannerStatus xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"'
    b' xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm"><pwg:State>&s;</pwg:State></scan:ScannerStatus>'
)


def test_escl_capabilities():
    caps = escl.parse_capabilities(CAPS)
    assert caps.make_model == "EPSON XP-6000 Series"
    assert caps.sources == ["platen"]
    assert caps.resolutions == [100, 200, 300, 600, 1200]
    assert "RGB24" in caps.color_modes and "application/pdf" in caps.formats
    assert (caps.max_width, caps.max_height) == (2550, 3510)


def test_escl_refuses_unreadable_xml():
    with pytest.raises(escl.ScanError, match="scanner sent unreadable XML"):
        escl.parse_capabilities(b"not xml")


def test_escl_refuses_entity_declarations():
    with pytest.raises(escl.ScanError, match="scanner sent unreadable XML"):
        escl.parse_capabilities(ENTITY_CAPS)
    with pytest.raises(escl.ScanError, match="scanner sent unreadable XML"):
        escl.parse_state(ENTITY_STATE)


def test_escl_scan_falls_back_to_default_caps_on_hostile_capabilities():
    def handler(req: httpx.Request):
        if req.url.path.endswith("ScannerCapabilities"):
            return httpx.Response(200, content=ENTITY_CAPS)
        if req.method == "POST":
            return httpx.Response(201, headers={"Location": "http://s/eSCL/ScanJobs/1"})
        if req.url.path.endswith("NextDocument"):
            return httpx.Response(200, content=b"%PDF-1.4 scan")
        return httpx.Response(200)

    c = escl.ESCLClient("http://s/eSCL", transport=httpx.MockTransport(handler))
    # 150 dpi is not among the hostile reply's resolutions: the scan only goes ahead on the default caps.
    assert c.scan(ScanSettings(dpi=150), poll=0) == b"%PDF-1.4 scan"


def test_escl_settings_xml():
    xml = escl.build_settings(ScanSettings(format="jpeg", dpi=600, mode="gray", area="a4"))
    assert "<scan:ColorMode>Grayscale8</scan:ColorMode>" in xml
    assert "<scan:XResolution>600</scan:XResolution>" in xml
    assert "<pwg:Width>2480</pwg:Width>" in xml and "image/jpeg" in xml
    with pytest.raises(escl.ScanError):
        escl.build_settings(ScanSettings(format="tiff"))


def test_escl_scan_flow():
    calls = []

    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path))
        if req.url.path.endswith("ScannerCapabilities"):
            return httpx.Response(200, content=CAPS)
        if req.method == "POST":
            return httpx.Response(201, headers={"Location": "http://10.0.0.5/eSCL/ScanJobs/abc"})
        if req.url.path.endswith("NextDocument"):
            n = sum(1 for c in calls if c[1].endswith("NextDocument"))
            return httpx.Response(503) if n == 1 else httpx.Response(200, content=b"%PDF-1.4 scan")
        return httpx.Response(200)

    c = escl.ESCLClient("https://scanner:443/eSCL", transport=httpx.MockTransport(handler))
    stages = []
    data = c.scan(ScanSettings(), progress=stages.append, poll=0)
    assert data == b"%PDF-1.4 scan"
    assert ("GET", "/eSCL/ScanJobs/abc/NextDocument") in calls
    assert stages[0] == "starting" and stages[-1] == "done"


def test_escl_rejects_unsupported_dpi():
    def handler(req):
        return httpx.Response(200, content=CAPS)

    c = escl.ESCLClient("http://s/eSCL", transport=httpx.MockTransport(handler))
    with pytest.raises(escl.ScanError, match="dpi"):
        c.scan(ScanSettings(dpi=150))


def test_snmp_round_trip():
    pkt = snmp.encode_get([snmp.PRT_LIFETIME_COUNT], "public", 42)
    assert pkt[0] == 0x30 and b"public" in pkt
    assert snmp.decode_oid(snmp.encode_oid("1.3.6.1.4.1.1248.1.2")[2:]) == "1.3.6.1.4.1.1248.1.2"
    # Hand-built GetResponse: counter32 1538 for the page-count OID
    oid = snmp.encode_oid(snmp.PRT_LIFETIME_COUNT)
    vb = snmp._tlv(0x30, oid + snmp._tlv(snmp.COUNTER32, (1538).to_bytes(2, "big")))
    pdu = snmp._tlv(snmp.GET_RESPONSE, snmp._int(42) + snmp._int(0) + snmp._int(0) + snmp._tlv(0x30, vb))
    msg = snmp._tlv(0x30, snmp._int(0) + snmp._tlv(4, b"public") + pdu)
    assert snmp.decode_response(msg) == {snmp.PRT_LIFETIME_COUNT: 1538}


def test_discovery_merge_prefers_plain_ipp_and_maps_scanner():
    found = {}
    txt = {"uuid": "abc", "ty": "EPSON XP-6000 Series", "rp": "ipp/print"}
    merge(found, "_ipps._tcp.local.", "EPSON XP-6000 Series", "EPSON721655.local", 631, ["192.168.1.70"], txt)
    merge(found, "_ipp._tcp.local.", "EPSON XP-6000 Series", "EPSON721655.local", 631, ["192.168.1.70"], txt)
    merge(
        found, "_uscan._tcp.local.", "EPSON XP-6000 Series", "EPSON721655.local", 443, [], {"uuid": "abc", "rs": "eSCL"}
    )
    (d,) = found.values()
    assert d.ipp and not d.ipp_tls and d.scanner and d.scan_tls and d.scan_port == 443
    assert d.services == ["ipp", "escl"]
    assert d.suggested_name() == "xp-6000"
    assert d.to_target().scan_port == 443


LPSTAT_V = (
    "device for EPSON_XP_6000_Series: dnssd://EPSON%20XP-6000%20Series._ipps._tcp.local./?uuid=cfe92100-67c4\n"
    "device for Pantum_M7100DW_Series_368C8F: "
    "dnssd://Pantum%20M7100DW%20Series%20368C8F._ipps._tcp.local./?uuid=94674115-4103\n"
    "device for Pantum_copy: dnssd://Pantum%20M7100DW%20Series%20368C8F._ipp._tcp.local./?uuid=94674115-4103\n"
    "device for HP: dnssd://HP%20OfficeJet%20Pro%206970%20%5B1D426D%5D._ipp._tcp.local./\n"
    "device for Office: ipp://office.local/ipp/print\n"
    "device for Old_LPD: dnssd://Old%20Printer._printer._tcp.local./\n"
)


def test_cups_bonjour_queues_reads_ipp_dnssd_devices_only():
    assert cups_bonjour_queues(LPSTAT_V) == [
        ("EPSON XP-6000 Series", "_ipps._tcp", "cfe92100-67c4"),
        ("Pantum M7100DW Series 368C8F", "_ipps._tcp", "94674115-4103"),
        ("Pantum M7100DW Series 368C8F", "_ipp._tcp", "94674115-4103"),
        ("HP OfficeJet Pro 6970 [1D426D]", "_ipp._tcp", None),
    ]


def _system(monkeypatch, cached, have=("lpstat", "ippfind")):
    """Stub lpstat (LPSTAT_V) and ippfind (`cached`: "instance.regtype" -> printf line); log the commands."""
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if cmd[0] == "lpstat":
            return SimpleNamespace(returncode=0, stdout=LPSTAT_V, stderr="")
        line = cached.get(cmd[3].removesuffix(".local."), "")
        return SimpleNamespace(returncode=0 if line else 1, stdout=line, stderr="")

    monkeypatch.setattr("prt.discovery.shutil.which", lambda name: f"/usr/bin/{name}" if name in have else None)
    monkeypatch.setattr("subprocess.run", fake_run)
    return calls


PANTUM_CACHE = {
    "Pantum M7100DW Series 368C8F._ipp._tcp": "Pantum-368C8F.local.\t631\tipp/print\t\tPantum M7100DW Series\n",
    "Pantum M7100DW Series 368C8F._ipps._tcp": "Pantum-368C8F.local.\t443\tipp/print\t\tPantum M7100DW Series\n",
    "Pantum M7100DW Series 368C8F._uscan._tcp": "Pantum-368C8F.local.\t8080\t\teSCL\tPantum M7100DW Series\n",
}


def test_known_to_system_resolves_a_sleeping_printer_from_the_cache(monkeypatch):
    """The Epson answered; the Pantum (two queues, one device) did not but is cached; the HP is not cached."""
    calls = _system(monkeypatch, PANTUM_CACHE)
    epson = Discovered(name="EPSON XP-6000 Series", host="EPSON721655.local", uuid="CFE92100-67C4", ipp=True)
    hp, pantum = known_to_system([epson], timeout=1.5)
    assert (hp.name, hp.host, hp.uuid, hp.answered, hp.services) == (
        "HP OfficeJet Pro 6970 [1D426D]",
        "",
        None,
        False,
        ["ipp"],
    )
    assert (pantum.host, pantum.make_model, pantum.uuid, pantum.answered) == (
        "Pantum-368C8F.local",
        "Pantum M7100DW Series",
        "94674115-4103",
        False,
    )
    assert pantum.to_target("p").ipp_port == 631 and not pantum.ipp_tls and pantum.ipp_path == "/ipp/print"
    assert (pantum.scan_port, pantum.scan_tls, pantum.scan_path) == (8080, False, "/eSCL")
    lookups = [c for c in calls if c[0] == "ippfind"]
    assert len(lookups) == 8 and all(c[1:3] == ["-T", "1.5"] for c in lookups)  # 2 devices x 4 regtypes
    assert not any("EPSON" in c[3] for c in lookups)


def test_known_to_system_without_ippfind_names_printers_only(monkeypatch):
    _system(monkeypatch, PANTUM_CACHE, have=("lpstat",))
    found = known_to_system([])
    assert [(d.name, d.host, d.answered) for d in found] == [
        ("EPSON XP-6000 Series", "", False),
        ("HP OfficeJet Pro 6970 [1D426D]", "", False),
        ("Pantum M7100DW Series 368C8F", "", False),
    ]


def test_known_to_system_without_cups_finds_nothing(monkeypatch):
    calls = _system(monkeypatch, PANTUM_CACHE, have=())
    assert known_to_system([]) == [] and calls == []


def test_cups_queue_matching():
    out = (
        "device for EPSON_XP_6000_Series: dnssd://EPSON%20XP-6000%20Series._ipps._tcp.local./?uuid=cfe92100-67c4\n"
        "device for Pantum: ipp://pantum.local/ipp/print\n"
    )
    assert match_queue(out, "cfe92100-67c4", "x") == "EPSON_XP_6000_Series"
    assert match_queue(out, None, "pantum.local") == "Pantum"
    assert match_queue(out, None, "nothing") is None


def test_cups_print_passes_an_absolute_path(monkeypatch, tmp_path):
    commands = []
    monkeypatch.setattr(
        "subprocess.run",
        lambda cmd, **kw: commands.append(cmd) or SimpleNamespace(returncode=0, stdout="request id is q-3", stderr=""),
    )
    monkeypatch.chdir(tmp_path)
    assert cups_print("q", Path("-o.pdf"), PrintOptions()) == 3
    last = commands[0][-1]
    assert Path(last).is_absolute() and Path(last).name == "-o.pdf"
    assert commands[0][commands[0].index("-t") + 1] == "-o.pdf"  # the job title keeps the file name
