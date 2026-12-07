# Project Renaissance: unreleased changes

- Libvirt guest status is parsed consistently when the host uses a non-English locale.
- Linux and Windows snapshot commands expose snapshot listings as JSON. External disk-only snapshots are explicit; a failed request does not silently switch methods. Restore still requires confirmation unless explicitly approved with `--yes`.
- `vmtools plan` validates local Linux and Windows templates without creating a guest. `vmtools test-apply` rehearses definition and rollback on the stock, in-memory `test:///default` libvirt connection, regardless of production URI settings.
- `vmtools inventory --json` also backs the optional read-only QuickShell card. It reports a failed query as unavailable and neither installs itself into iNiR nor starts or stops guests.

## Verify locally

Concurrent ISO downloads now exclude each other per destination through
the same local lock used throughout cache validation, staging, resume
and publication. A competing request exits before using the transport.
The saved partial stays available for a retry after the holder exits.

From a checkout with Python 3 and pytest, use `PYTHONPATH=src python3 -m pytest -q`. To exercise the real definition rehearsal, also install or make available `virsh` with its built-in test driver and `xorriso`. This fixture uses only temporary files and points the default production URI at a nonexistent socket:

```sh
(
  set -eu
  fixture=$(mktemp -d)
  trap 'rm -rf -- "$fixture"' EXIT
  export VMTOOLS_HOME="$fixture/storage" XDG_CONFIG_HOME="$fixture/config"
  export LIBVIRT_DEFAULT_URI="qemu+unix:///system?socket=$fixture/no-service"
  export VIRSH_DEFAULT_CONNECT_URI="$LIBVIRT_DEFAULT_URI"
  mkdir -p "$fixture/media"
  printf 'local fixture\n' > "$fixture/media/readme.txt"
  xorriso -as mkisofs -quiet -o "$fixture/fixture.iso" "$fixture/media"
  printf '%s\n' '{"schema":1,"name":"fixture","guest":"linux","cpus":2,"ram_gib":3,"disk_gib":8,"iso":"fixture.iso"}' > "$fixture/template.json"
  python3 bin/run-tool.py vmtools plan "$fixture/template.json" --save-template "$fixture/normalized.json"
  python3 bin/run-tool.py vmtools test-apply "$fixture/normalized.json"
  test ! -e "$VMTOOLS_HOME"
)
```

The real test-driver rehearsal verified CPU and RAM metadata, a shut-off guest definition, and rollback to the original inventory. Separate disposable BIOS and UEFI guests on libvirt 12.8.0/QEMU 10.2.4 verified cold external snapshot/revert by checking restored disk bytes and starting the guests again; those tests used CPU emulation.

## Limits and release gates

The template tools do not verify ISO authenticity or bootability and do not apply templates to production. Disk-only snapshots omit RAM and are not standalone backups. The snapshot tests do not establish guest-agent quiescing, memory or NVRAM restoration, or compatibility with older drivers. Do not run a restore against a real guest without explicit approval, a separate backup, and verified driver/storage support. Review and approve packaging, installation, iNiR integration, or publication separately.
