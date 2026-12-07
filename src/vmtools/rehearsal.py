"""Rehearse a definition and rollback only in libvirt's in-memory test driver."""

from __future__ import annotations

import os
import re
import uuid
import xml.etree.ElementTree as ET

from .proc import run
from .templates import Template, build_plan
from .ui import EXIT_STATE, Fail

_TEST_URI = "test:///default"
_MARKERS = ("::vmtools-before::", "::vmtools-defined::", "::vmtools-uuid::",
            "::vmtools-state::", "::vmtools-xml::", "::vmtools-rolled-back::")


def _test_virsh(command: str, xml: str | None = None) -> str:
    # Never read the configured libvirt URI or accept a caller-supplied URI.
    result = run(
        ["virsh", "--quiet", "--connect", _TEST_URI, command],
        env={**os.environ, "LC_ALL": "C"}, timeout=12, input_text=xml, check=False,
    )
    if result.returncode:
        detail = result.stderr.strip()
        raise Fail(f"test-driver rehearsal failed{': ' + detail if detail else ''}", EXIT_STATE)
    return result.stdout


def _names(lines: str) -> set[str]:
    return {line.strip() for line in lines.splitlines() if line.strip()}


def _domain_xml(name: str, identity: uuid.UUID, template: Template) -> str:
    domain = ET.Element("domain", type="test")
    ET.SubElement(domain, "name").text = name
    ET.SubElement(domain, "uuid").text = str(identity)
    ET.SubElement(domain, "memory", unit="MiB").text = str(template.ram_gib * 1024)
    ET.SubElement(domain, "vcpu").text = str(template.cpus)
    ET.SubElement(ET.SubElement(domain, "os"), "type").text = "hvm"
    # No disks, ISO, NICs or host devices are attached, and we never boot.
    return ET.tostring(domain, encoding="unicode")


def _resources_match(xml: str, template: Template) -> bool:
    try:
        definition = ET.fromstring(xml)
    except ET.ParseError:
        return False
    memory = definition.find("memory")
    return (
        memory is not None and memory.get("unit") == "KiB"
        and memory.text == str(template.ram_gib * 1024**2)
        and definition.findtext("vcpu") == str(template.cpus)
        and definition.find("devices/disk") is None and definition.find("devices/interface") is None
    )


def rehearse_template(template: Template) -> dict:
    """Preflight and verify define + undefine on one ephemeral virsh connection."""
    build_plan(template)
    identity = uuid.uuid4()
    name = f"vmtools-rehearsal-{identity.hex}"
    baseline = _names(_test_virsh("list --all --name"))
    if name in baseline:
        raise Fail("test-driver domain name collision; rehearsal did not define anything", EXIT_STATE)
    # This URI starts a fresh copy of libvirt's compiled-in test fixture for
    # each connection. Fail closed if the expected stock fixture is not present.
    if baseline != {"test"}:
        raise Fail("unexpected default libvirt test inventory; refusing rehearsal", EXIT_STATE)

    # Every token in the virsh mini-language is fixed or UUID-derived.
    # The XML goes through stdin: no shell or temporary path interpolation.
    before, defined, ident, state, observed_xml, rolled = _MARKERS
    command = "; ".join((
        f"echo {before}", "list --all --name",
        "define /dev/stdin --validate",
        f"echo {defined}", "list --all --name",
        f"echo {ident}", f"domuuid {name}", f"echo {state}", f"domstate {name}",
        f"echo {observed_xml}", f"dumpxml --inactive {name}", f"undefine {name}", f"echo {rolled}", "list --all --name",
    ))
    response = _test_virsh(command, _domain_xml(name, identity, template))
    split = re.split("(" + "|".join(map(re.escape, _MARKERS)) + ")", response)
    parts = split[::2]
    if (
        tuple(split[1::2]) != _MARKERS or parts[0].strip()
        or _names(parts[1]) != baseline
        or _names(parts[2]) != baseline | {name}
        or parts[3].strip() != str(identity)
        or parts[4].strip() != "shut off"
        or not _resources_match(parts[5].strip(), template)
        or _names(parts[6]) != baseline
    ):
        raise Fail("could not verify temporary definition and rollback in the test driver", EXIT_STATE)
    return {
        "schema": 1,
        "backend": _TEST_URI,
        "template_name": template.name,
        "temporary_domain": name,
        "defined": True,
        "verified_resources": {"cpus": template.cpus, "ram_gib": template.ram_gib},
        "rolled_back": True,
        "guest_started": False,
        "storage_or_network_created": False,
    }
