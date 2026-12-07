"""vmtools — umbrella CLI / TUI for windowsvm, linuxvm, androidvm.

Wraps the existing sibling CLIs (stdlib menu UX matching apple-vm-tools).
Does not replace iosvm/macosvm; those stay on apple-vm-tools.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path

from . import __version__, libvirt
from .app import Parser, add_global_flags, apply_global_flags, topic
from .app import main as app_main
from .menu import menu
from .ui import EXIT_OK, EXIT_STATE, OUT, STYLE, Fail

SIBLINGS = (
    ("windowsvm", "Windows Construct (QEMU/KVM/libvirt)"),
    ("linuxvm", "Linux Construct (QEMU/KVM/libvirt)"),
    ("androidvm", "Android Construct (Docker-Android-Pro)"),
)

APPLE = (
    ("iosvm", "iOS VM Manager (apple-vm-tools / Inferno)"),
    ("macosvm", "macOS VM Manager (apple-vm-tools / OSX-KVM)"),
)


def build_parser() -> argparse.ArgumentParser:
    p = Parser(
        prog="vmtools",
        description="Umbrella for windowsvm / linuxvm / androidvm. Follow the white rabbit.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Matrix construct suite — sibling of iosvm/macosvm.\n"
            "  vmtools            interactive TUI\n"
            "  vmtools tui        same\n"
            "  vmtools doctor     host checks (read-only)\n"
            "  vmtools list       list VMs across tools\n"
            "  windowsvm tui | linuxvm tui | androidvm tui"
        ),
    )
    add_global_flags(p)
    p.add_argument("--version", action="version", version=f"vmtools {__version__}")
    sub = p.add_subparsers(dest="command", metavar="<command>")

    def add(name, help, handler):
        sp = sub.add_parser(name, help=help)
        sp.set_defaults(handler=handler)
        return sp

    add("help", "show this help", lambda a: (p.print_help(), EXIT_OK)[1])
    add("tui", "interactive suite menu", cmd_tui)
    add("doctor", "run windowsvm/linuxvm/androidvm doctor (read-only)", cmd_doctor)
    add("list", "list VMs across windowsvm/linuxvm/androidvm", cmd_list)
    add("status", "short suite status", cmd_status)
    sp = add("inventory", "read-only libvirt domain inventory (JSON)", cmd_inventory)
    sp.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit JSON (the default)")

    sp = add("plan", "validate a local VM template and dry-run file preflight", cmd_plan)
    sp.add_argument("template", type=Path)
    sp.add_argument("--save-template", type=Path, help="atomically save a normalized template to a new JSON file")
    sp.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit JSON (the default)")

    sp = add("fingerprint-template", "report settings and a local ISO SHA-256 as portable JSON", cmd_fingerprint_template)
    sp.add_argument("template", type=Path)
    sp = add("verify-template", "compare a template and its local ISO against an unsigned fingerprint", cmd_verify_template)
    sp.add_argument("template", type=Path)
    sp.add_argument("fingerprint", type=Path)

    sp = add("rebind-template", "recreate a portable template beside a verified recovered ISO", cmd_rebind_template)
    sp.add_argument("fingerprint", type=Path, help="separately trusted template fingerprint")
    sp.add_argument("destination", type=Path, help="new template JSON in the same directory as the ISO")
    sp.add_argument("--iso", required=True, help="recovered ISO basename (no path) beside the destination")

    sp = add("inspect-disk-chain", "read local QCOW2 backing headers without opening a VM", cmd_inspect_disk_chain)
    sp.add_argument("root", type=Path, help="local directory containing every chain layer")
    sp.add_argument("image", help="top QCOW2 filename relative to the root or a local absolute path inside it")
    sp.add_argument("--template", type=Path, help="require all layers to exactly match this local template's disk_gib")

    for command, help_text, handler in (
        ("fingerprint-disk-chain", "record unsigned SHA-256 fingerprints of a stopped local QCOW2 chain", cmd_fingerprint_disk_chain),
        ("verify-disk-chain", "compare a stopped local QCOW2 chain to an expected fingerprint", cmd_verify_disk_chain),
    ):
        sp = add(command, help_text, handler)
        sp.add_argument("root", type=Path, help="local directory containing every chain layer")
        sp.add_argument("image", help="top QCOW2 filename within the root")
        if command == "verify-disk-chain":
            sp.add_argument("fingerprint", type=Path, help="separately trusted disk-chain fingerprint")

    sp = add("stage-disk-chain", "stage a verified relative-backed QCOW2 chain in a new local directory", cmd_stage_disk_chain)
    sp.add_argument("root", type=Path)
    sp.add_argument("image")
    sp.add_argument("fingerprint", type=Path, help="separately trusted chain fingerprint")
    sp.add_argument("destination", type=Path, help="new directory outside the source chain root")

    sp = add("verify-raw", "verify local raw backup SHA-256 and exact template disk capacity", cmd_verify_raw)
    sp.add_argument("source")
    sp.add_argument("--sha256", required=True, help="expected source SHA-256 from a separately trusted copy or record")
    sp.add_argument("--template", required=True, type=Path, help="template whose disk_gib must exactly match the source")

    sp = add("stage-raw", "stage a verified flat backup as a new local raw image", cmd_stage_raw)
    sp.add_argument("source")
    sp.add_argument("destination")
    sp.add_argument("--sha256", required=True, help="expected source SHA-256 from a separately trusted copy or record")

    sp.add_argument("--template", type=Path, help="require the source to exactly match this template's disk_gib")

    sp = add("fingerprint-ovmf", "record exact local OVMF CODE and VARS bytes without booting", cmd_fingerprint_ovmf)
    sp.add_argument("code", type=Path)
    sp.add_argument("variables", type=Path)
    sp = add("stage-ovmf-vars", "make a new private VARS copy after verifying exact CODE and VARS bytes", cmd_stage_ovmf_vars)
    sp.add_argument("code", type=Path)
    sp.add_argument("variables", type=Path)
    sp.add_argument("fingerprint", type=Path, help="separately trusted OVMF pair fingerprint")
    sp.add_argument("destination", type=Path, help="new private .fd file")

    sp = add("restore-plan", "check stopped offline disk, template/media and optional OVMF in one dry-run", cmd_restore_plan)
    sp.add_argument("template", type=Path)
    sp.add_argument("template_fingerprint", type=Path)
    sp.add_argument("root", type=Path)
    sp.add_argument("image")
    sp.add_argument("disk_fingerprint", type=Path)
    sp.add_argument("--ovmf", type=Path, nargs=3, metavar=("CODE", "VARS", "FINGERPRINT"))
    sp.add_argument("--save-report", type=Path, help="publish a new redacted JSON report only when all checks pass")

    sp = add("stage-restore-set", "publish a complete verified offline restore set in a new private directory", cmd_stage_restore_set)
    sp.add_argument("template", type=Path)
    sp.add_argument("template_fingerprint", type=Path)
    sp.add_argument("root", type=Path)
    sp.add_argument("image")
    sp.add_argument("disk_fingerprint", type=Path)
    sp.add_argument("destination", type=Path)
    sp.add_argument("--ovmf", type=Path, nargs=3, metavar=("CODE", "VARS", "FINGERPRINT"))

    sp = add("test-apply", "rehearse a template definition and rollback on the in-memory test driver only", cmd_test_apply)
    sp.add_argument("template", type=Path)

    for name, label in SIBLINGS:
        sp = add(name, f"dispatch to {name} (pass remaining args)", cmd_dispatch)
        sp.add_argument("tool_args", nargs=argparse.REMAINDER, help=f"args for {name}")

    return p


def _run_tool(tool: str, args: Sequence[str]) -> int:
    """Run a sibling on PATH, or fall back to in-tree module."""
    exe = shutil.which(tool)
    if exe:
        return subprocess.call([exe, *args])
    # Dev / source tree: import the module CLI
    mod = __import__(f"{tool}.cli", fromlist=["main"])
    return int(mod.main(list(args)) or EXIT_OK)


def cmd_tui(args=None) -> int:
    """Suite picker — wraps per-tool interactive roots / tui."""
    OUT.say()
    OUT.say(topic("VM Construct"))
    OUT.say(STYLE.dim("windowsvm · linuxvm · androidvm  |  iosvm/macosvm are apple-vm-tools"))
    OUT.say("─" * 40)

    def open_windows():
        from windowsvm.cli import interactive_root
        interactive_root()

    def open_linux():
        from linuxvm.cli import interactive_root
        interactive_root()

    def open_android():
        from androidvm.cli import interactive_root
        interactive_root()

    def do_doctor():
        cmd_doctor(argparse.Namespace(json=False))

    def do_list():
        cmd_list(argparse.Namespace(json=False))

    menu(
        "Choose a construct",
        [
            ("1", "Windows Construct  (windowsvm)", open_windows),
            ("2", "Linux Construct    (linuxvm)", open_linux),
            ("3", "Android Construct  (androidvm)", open_android),
            ("d", "Doctor (all three)", do_doctor),
            ("l", "List VMs", do_list),
        ],
    )
    return EXIT_OK


def cmd_doctor(args) -> int:
    """Read-only host checks; does not stop running VMs."""
    if getattr(args, "json", False):
        OUT.warn("vmtools doctor --json: running each tool with --json separately")
    code = EXIT_OK
    for tool, label in SIBLINGS:
        OUT.say()
        OUT.say(topic(f"doctor · {tool}"))
        OUT.say(STYLE.dim(label))
        sys.stdout.flush()
        rc = _run_tool(tool, ["doctor"] + (["--json"] if getattr(args, "json", False) else []))
        if rc not in (0, None):
            code = rc
    OUT.say()
    OUT.say(STYLE.dim("Note: iosvm/macosvm doctor are separate (apple-vm-tools). pixel15 left running."))
    return code


def cmd_list(args) -> int:
    code = EXIT_OK
    for tool, _label in SIBLINGS:
        OUT.say()
        OUT.say(topic(f"list · {tool}"))
        sys.stdout.flush()
        rc = _run_tool(tool, ["list"] + (["--json"] if getattr(args, "json", False) else []))
        if rc not in (0, None):
            code = rc
    return code


def cmd_status(args) -> int:
    OUT.say()
    OUT.say(topic("VM Construct status"))
    for tool, label in SIBLINGS:
        path = shutil.which(tool) or "(dev import)"
        OUT.say(f"  {STYLE.bold(tool):<24} {label}")
        OUT.note(path)
    OUT.say()
    OUT.say(STYLE.dim("Apple siblings (not managed here):"))
    for tool, label in APPLE:
        path = shutil.which(tool) or "(missing)"
        OUT.say(f"  {tool:<24} {label}")
        OUT.note(path)
    return EXIT_OK


def cmd_inventory(args) -> int:
    domains = libvirt.list_domains(strict=True, timeout=6)
    print(json.dumps({"schema": 1, "domains": [asdict(domain) for domain in domains]}))
    return EXIT_OK


def cmd_plan(args) -> int:
    from .templates import build_plan, load_template, save_template

    template = load_template(args.template)
    plan = build_plan(template)
    if args.save_template is not None:
        destination = args.save_template.resolve()
        reserved = {Path(plan["storage"][key]).resolve() for key in ("disk_path", "metadata_path")}
        if destination in reserved:
            raise Fail("cannot save a template at a planned guest output path", EXIT_STATE)
        save_template(args.save_template, template)
        plan["saved_template"] = str(args.save_template.absolute())
    OUT.emit_json(plan)
    return EXIT_OK


def cmd_fingerprint_template(args) -> int:
    from .template_fingerprint import fingerprint_template
    from .templates import load_template

    OUT.emit_json(fingerprint_template(load_template(args.template)))
    return EXIT_OK


def cmd_verify_template(args) -> int:
    from .template_fingerprint import compare_fingerprints, fingerprint_template, load_fingerprint
    from .templates import load_template

    expected = load_fingerprint(args.fingerprint)
    current = fingerprint_template(load_template(args.template))
    report = compare_fingerprints(expected, current)
    OUT.emit_json(report)
    return EXIT_OK if report["matches"] else EXIT_STATE


def cmd_rebind_template(args) -> int:
    from .template_rebind import rebind_template

    OUT.emit_json(rebind_template(args.fingerprint, args.destination, args.iso))
    return EXIT_OK


def cmd_inspect_disk_chain(args) -> int:
    from .disk_chain import inspect_disk_chain

    OUT.emit_json(inspect_disk_chain(args.root, args.image, args.template))
    return EXIT_OK


def cmd_fingerprint_disk_chain(args) -> int:
    from .disk_fingerprint import fingerprint_disk_chain

    OUT.emit_json(fingerprint_disk_chain(args.root, args.image))
    return EXIT_OK


def cmd_verify_disk_chain(args) -> int:
    from .disk_fingerprint import fingerprint_disk_chain, load_disk_fingerprint, verify_disk_fingerprint

    expected = load_disk_fingerprint(args.fingerprint)
    result = verify_disk_fingerprint(expected, fingerprint_disk_chain(args.root, args.image))
    OUT.emit_json(result)
    return EXIT_OK if result["matches"] else EXIT_STATE


def cmd_stage_disk_chain(args) -> int:
    from .disk_stage import stage_disk_chain

    OUT.emit_json(stage_disk_chain(args.root, args.image, args.fingerprint, args.destination))
    return EXIT_OK


def cmd_verify_raw(args) -> int:
    from .raw_stage import verify_raw

    OUT.emit_json(verify_raw(args.source, args.sha256, args.template))
    return EXIT_OK


def cmd_stage_raw(args) -> int:
    from .raw_stage import stage_raw

    OUT.emit_json(stage_raw(args.source, args.destination, args.sha256, args.template))
    return EXIT_OK


def cmd_fingerprint_ovmf(args) -> int:
    from .ovmf_backup import fingerprint_ovmf

    OUT.emit_json(fingerprint_ovmf(args.code, args.variables))
    return EXIT_OK


def cmd_stage_ovmf_vars(args) -> int:
    from .ovmf_backup import stage_ovmf_vars

    OUT.emit_json(stage_ovmf_vars(args.code, args.variables, args.fingerprint, args.destination))
    return EXIT_OK


def cmd_restore_plan(args) -> int:
    from .restore_plan import restore_plan, save_restore_report

    report = restore_plan(args.template, args.template_fingerprint, args.root, args.image,
                          args.disk_fingerprint, args.ovmf)
    if report["ready"] and args.save_report is not None:
        save_restore_report(args.save_report, report)
    OUT.emit_json(report)
    return EXIT_OK if report["ready"] else EXIT_STATE


def cmd_stage_restore_set(args) -> int:
    from .restore_set import stage_restore_set

    OUT.emit_json(stage_restore_set(args.template, args.template_fingerprint, args.root, args.image,
                                    args.disk_fingerprint, args.destination, args.ovmf))
    return EXIT_OK


def cmd_test_apply(args) -> int:
    from .rehearsal import rehearse_template
    from .templates import load_template

    OUT.emit_json(rehearse_template(load_template(args.template)))
    return EXIT_OK


def cmd_dispatch(args) -> int:
    tool = args.command
    rest = list(getattr(args, "tool_args", []) or [])
    # argparse REMAINDER keeps a leading '--' sometimes
    if rest and rest[0] == "--":
        rest = rest[1:]
    return _run_tool(tool, rest)


def interactive_root() -> int:
    return cmd_tui(None)


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        apply_global_flags(argparse.Namespace(verbose=False, debug=False, quiet=False, json=False))
        try:
            return interactive_root()
        except Fail as exc:
            OUT.error(str(exc))
            if exc.hint:
                OUT.hint(exc.hint)
            return exc.code
    return app_main(build_parser, argv)


if __name__ == "__main__":
    raise SystemExit(main())
