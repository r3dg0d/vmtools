# VM Tools

Sibling CLI/TUI suite for personal VMs on NixOS, matching the look and feel of `iosvm` / `macosvm`.

| Command | Role |
|---------|------|
| `vmtools` | Umbrella TUI / doctor / list (this repo) |
| `windowsvm` | Windows Construct — QEMU/KVM/libvirt |
| `linuxvm` | Linux Construct — QEMU/KVM/libvirt |
| `androidvm` | Android Construct — Docker-Android-Pro |
| `iosvm` | iOS Construct — iOS kernels to a root shell on qemu-sptm (darwin-vm); Xcode Simulator via a macOS guest |
| `macosvm` | macOS Construct — QEMU/KVM + OpenCore (OSX-KVM recipe), or Docker-OSX |

## Apple guests (iosvm / macosvm)

Apple software is **never bundled**. You either `import` files you obtained yourself (normally on
your own Mac), or ask for an explicit `fetch` straight from Apple's public servers. See
[docs/MACOSVM.md](docs/MACOSVM.md) and [docs/IOSVM.md](docs/IOSVM.md), including how to get each
file on a Mac.

```bash
nix-build nix/apple-assets.nix -o ~/.local/share/vmtools/apple/assets   # OpenCore/OVMF + darwin-vm helpers (dev checkout)
macosvm doctor
macosvm import ~/Mac-share/BaseSystem.dmg          # or an installer .img / Install macOS *.app / InstallAssistant.pkg
macosvm create --name mac --version sonoma && macosvm start mac && macosvm display mac
iosvm import ~/Mac-share/darwin-vm/firmware --name ios27      # finished on the Mac (get_files.sh + fix_perms.sh)
iosvm create --name iphone && iosvm start iphone && iosvm console iphone
```

## Quick start

```bash
vmtools doctor          # read-only host checks (does not stop VMs)
vmtools list
vmtools                 # interactive suite menu (or: vmtools tui)

windowsvm tui           # Windows Construct menu
linuxvm tui
androidvm tui

windowsvm doctor
linuxvm doctor
androidvm status

windowsvm create --iso /path/to/windows.iso
linuxvm create          # interactive; CachyOS / Debian / Fedora first
androidvm setup         # requires ANDROIDVM_DOCKER_* or ~/.config/vmtools/secrets.env
```

Default libvirt URI is `qemu:///session` so disks under `~/.local/share/vmtools/` work without making `$HOME` world-searchable. Switch to system with:

```bash
windowsvm config libvirt_uri qemu:///system
```

(System URI needs images in a libvirt-accessible pool such as `/var/lib/libvirt/images`.)

## TUI / GUI

- **Terminal menus** (stdlib, no extra deps): bare `windowsvm` / `linuxvm` / `androidvm` / `vmtools`, or the explicit `tui` subcommand.
- **Desktop entries** (Matrix-ish Construct names): `VM Construct`, `Windows Construct`, `Linux Construct`, `Android Construct` under `share/applications/` (also `~/.local/share/applications/` on this host). They launch `ghostty -e <tool> tui`.
- Guest GUIs stay as before: `windowsvm gui` / `linuxvm gui` → virt-manager; `androidvm gui` → noVNC.

## Local VM template preflight

Write a small JSON template for a Linux or Windows guest and inspect the plan
before running the existing interactive create workflow:

```json
{
  "schema": 1,
  "name": "sandbox-linux",
  "guest": "linux",
  "cpus": 4,
  "ram_gib": 8,
  "disk_gib": 64,
  "iso": "./installer.iso"
}
```

```bash
vmtools plan template.json
vmtools plan template.json --save-template normalized.json
```

The planner resolves paths relative to the input template and reports proposed
QCOW2/metadata paths, available disk space and CPU warnings as JSON. It checks
for a recognizable ISO 9660 or UDF descriptor, not media authenticity, media
bootability, domain-name availability on libvirt, or whether the guest can
actually boot on this host. Disk capacity is logical size, not an allocation
reservation. The planner does not contact libvirt, create a VM or disk, download
media, or configure networking.

The optional save writes a normalized template with an absolute ISO path to a
new JSON file; it will not replace an existing file. Its parent directory must
already exist. Run `plan` on that saved template to recheck it later. There is
no command to apply a template to production libvirt.

### Record and compare a template

```bash
vmtools fingerprint-template template.json > expected-fingerprint.json
vmtools verify-template template.json expected-fingerprint.json
```

The fingerprint records the normalized guest settings, local ISO byte count
and SHA-256, not any local paths. An identical ISO in a different directory
still matches. Keep the fingerprint before moving or changing the template
or image. Both commands only read the files and emit JSON. Verification exits
with status 10 for a mismatch and reports which settings or media changed.
Hashing reads the whole ISO. An unsigned fingerprint checks local
reproducibility, not origin, licensing, signature validity, or bootability.

### Recreate a template next to recovered installation media

```sh
vmtools rebind-template expected-fingerprint.json ./recovered/template.json --iso recovered.iso
vmtools verify-template ./recovered/template.json expected-fingerprint.json
```

This reconstructs only the fingerprint's validated settings and writes the
ISO basename, not a workstation path. The media must already be a regular
`.iso` next to the destination. VMTools verifies its size, ISO descriptor
and SHA-256 before publishing a new template, without downloading media
or overwriting an existing file. Move the pair together to keep it portable.
The existing folder must be user-owned and not group/world writable, with no
symlink path components; publication uses Linux procfs. Keep the media
unchanged or verify again before use. This is not an installer, a signature
check, or proof that the ISO will boot.

### Rehearse a definition and rollback

```bash
vmtools test-apply normalized.json
```

This explicitly uses only the stock, in-memory libvirt `test:///default`
driver. It requires `virsh` with the built-in test driver available. It
rechecks the local template and storage paths, defines a uniquely named
temporary fixture, verifies its CPU and memory and that it is shut off,
undefines it, and verifies the original inventory. The fixture disappears
with the connection even if a check fails. The configured libvirt URI is
never consulted. No guest starts and the ISO, storage and network are not
attached or created. This verifies the definition-and-rollback sequence,
not bootability or compatibility with a real hypervisor.

## Snapshots and recovery

`linuxvm` and `windowsvm` share the same snapshot workflow:

```bash
linuxvm snapshot my-vm pre-update --description "Before system update"
linuxvm --json snapshots my-vm
linuxvm restore my-vm pre-update
```

Restore discards changes made since the snapshot and asks for confirmation unless
you explicitly pass `--yes`. VMTools never forces a rejected restore. If snapshot
creation fails, it does not automatically switch to external overlays. Choose
`--disk-only` explicitly if the VM's storage and libvirt driver support external
disk snapshots. Add `--quiesce` to require guest-agent filesystem freeze; if that
fails the CLI does not silently retry without it. Disk-only snapshots exclude
RAM and are not standalone backups.

VMTools has exercised this cold external snapshot and revert workflow with
libvirt 12.8.0 and QEMU 10.2.4 using disposable CPU-emulated BIOS and UEFI
fixtures. The test compared actual disk bytes before and after a restore, and
then started the guest again. This does not verify guest-agent quiescing,
memory-state restoration, NVRAM rollback, or support on older libvirt drivers.

Before retrying a failed operation, check the snapshot list and the backing chain.
If the driver will not revert an external snapshot, preserve the base image and
all overlays; do not remove snapshot metadata or move an overlay to force recovery.
Check the driver error and make a separate backup before choosing a driver-specific
recovery workflow.

### Inspect a stopped guest's QCOW2 backing chain

```bash
vmtools inspect-disk-chain /path/to/local-chain snapshots/current.qcow2
vmtools inspect-disk-chain /path/to/local-chain snapshots/current.qcow2 --template template.json
```

This read-only preflight reports local backing layers from top to base. All
layers must be regular, clean QCOW2 v3 images under the specified directory;
symlinks, path escapes, network or image-option names, non-QCOW2 backings and
external data files are rejected. Keep the complete chain and stop the guest
before inspecting it. The command reads at most the first metadata cluster
from each of up to 16 layers. Optionally, `--template` requires every
layer's virtual size (not host file size) to equal `disk_gib` from the
validated local template. The first mismatch reports its layer number
(top is 1) and fails without emitting a success report. This is a
deliberately strict recovery gate: a mixed-size chain can be valid in QEMU.
It does not run QEMU, contact libvirt, open guest
filesystems, repair images, perform a restore, or prove full image integrity.
It does not validate libvirt snapshot metadata or confirm that an image is
unused, and it cannot prove multiple files stayed unchanged between reads.

### Verify unchanged files in a stopped QCOW2 backup

```sh
vmtools fingerprint-disk-chain ./original top.qcow2 > known-chain.json
vmtools verify-disk-chain ./backup top.qcow2 known-chain.json
```

Store the fingerprint separately from the backup and trust how it was made.
Unlike header-only inspection, this reads the entire logical file of every
local backing layer. It does not start QEMU or contact libvirt. The report can
identify changed layer numbers (top is 1), and verification exits nonzero
on mismatch. The record does not contain root paths or filenames and can be
used for a byte-preserving relocated copy whose backing references still
resolve within its root. It is unsigned, not a filesystem or QCOW2 allocation
integrity check, and must be done only on stopped, stable images. Conversion
or rewrites can legitimately change the exact bytes.

### Stage a verified QCOW2 backup in a new directory

```sh
vmtools stage-disk-chain ./backup top.qcow2 known-chain.json ./staged-chain
```

This copies only the chain's local relative-backed layers and verifies the
copied files against the separately trusted fingerprint. Only then does it
publish the new directory. The destination must be outside the source root;
its existing parent must be user-owned and not writable by group or others.
Staging uses Linux `/proc` and a filesystem supporting no-replace directory
rename. It does not preserve sparseness, so budget for the full QCOW2 files.
Absolute backing paths are refused rather than rewritten, and any existing
destination is left alone. Stop the guest first; no live VM is accessed.
This does not attach, start or validate a guest, certify authenticity, or
guarantee recovery after power loss. An interrupted process can leave a
private `.vmtools-chain-*` scratch directory.

### Stage a stopped VM's OVMF variable store

```sh
vmtools fingerprint-ovmf old-CODE.fd saved-VARS.fd > trusted-ovmf.json
vmtools stage-ovmf-vars selected-CODE.fd saved-VARS.fd trusted-ovmf.json ./recovery-VARS.fd
```

Keep the unsigned fingerprint separately from the backup. For a stopped
VM, this checks both explicit files against that record before publishing
a new owner-only VARS copy, leaving CODE and the source VARS untouched.
It does not discover firmware, read VM definitions, parse variable values,
or start a guest. The record includes only per-role sizes and checksums.
It is not a compatibility, Secure Boot, or authenticity check: record
the files from a configuration you already trust. The raw file sizes must
be 4 KiB-aligned and at most 64 MiB each. Symlinks are refused and the
destination parent must be user-owned, not group/world-writable, and
support hard links (Linux procfs is required for pinned publication).
Treat the VARS copy as private: it can contain sensitive settings from
the guest. Do not share it just to demonstrate a match.

### Run one offline cold-restore check

```sh
vmtools restore-plan ./recovered/template.json trusted-template.json \
  ./staged-chain top.qcow2 trusted-chain.json \
  --ovmf ./CODE.fd ./VARS.fd trusted-ovmf.json --save-report ./restore-check.json
```

Use records you made from separate trusted originals. The dry-run compares
the staged template and ISO, reads every file in the relative-backed chain,
and requires **all** virtual capacities to equal the template disk size.
If you supply `--ovmf`, it also checks the selected CODE/VARS byte pair.
Otherwise the report marks firmware as not requested, not passed. A mismatch
returns nonzero and does not publish a saved report. A successful report
omits paths, fingerprints, and the VM name, never overwrites an existing
report, and is not an executable restore plan. Without `--save-report`
nothing is written by the command. Keep everything stopped and stable:
matching the unsigned records does not guarantee actual boot or recovery.

### Stage a complete offline restore set

```sh
vmtools stage-restore-set ./recovered/template.json trusted-template.json \
  ./staged-chain top.qcow2 trusted-chain.json ./restore-set \
  --ovmf ./CODE.fd ./VARS.fd trusted-ovmf.json
```

Start with stopped, stable files and fingerprints kept separately from
the backup. The command copies the selected ISO, a portable template, only
the QCOW2 backing chain, and optionally the exact OVMF pair. It reopens
the staged files and checks the entire set before publishing the new
private directory. It includes local copies of the trusted records in
`checks/` and the non-executable `restore-check.json`. Keep the directory
private if it includes guest firmware variables. A successful report
does not attach disks, configure a hypervisor, or prove a guest will boot.

The destination must be outside the disk root, with an existing private
user-owned parent and no symlink path components. This copies full file
bytes, not sparse extents, and requires Linux procfs and no-replace
directory rename. An interrupted process can leave private
`.vmtools-set-*` scratch files, and this does not guarantee power-loss
durability. Existing destinations are never replaced.

### Stage a flat backup as a new raw image

```bash
vmtools verify-raw backup.raw --sha256 EXPECTED_HASH --template template.json
vmtools stage-raw backup.raw recovery-copy.raw --sha256 EXPECTED_HASH --template template.json
```

Use a separately trusted SHA-256 for a stopped guest's flat, 512-byte-aligned
raw backup. VMTools verifies the bytes while copying to a private staging
directory, then publishes a new owner-only file without replacing an existing
name. Both paths must be local `.raw` files without symlink components, and
the existing destination directory must be user-owned and not writable by
other users. The destination filesystem must support hard links and have
room for the full raw image, including sparse source regions.

`verify-raw` reads but does not copy the image. It checks the full SHA-256
and requires an exact byte match to `disk_gib` in a valid local template
(including readable, recognized installation media). The optional
`stage-raw --template` applies the same capacity check to the open source
before writing the staged copy. A separate successful verification is not a
reservation; staging rechecks the source and its digest. Capacity matching
does not verify bootability, partition layout, or guest compatibility.

This operation does not attach or start a VM, restore snapshots, copy QCOW2
overlays, check the guest filesystem or authenticate a backup. A sudden
process or machine crash can leave private staging files; the command does
not promise power-loss durability. If normal cleanup fails after publication,
the command still reports success and lists the remaining private directory
as `staging_cleanup_pending`. Keep the original backup.

## Optional QuickShell VM card

Run the standalone card from a checkout with QuickShell 0.3 and this version of
`vmtools` plus `virsh` on PATH:

```bash
vmtools inventory --json
quickshell --path ./widgets/quickshell/shell.qml
```

The widget is not installed, enabled, or added to iNiR automatically. It polls
the configured libvirt URI every 15 seconds using the same read-only inventory
command shown above. It does not start or stop any guest. A failed or timed-out
query is reported as unavailable, not as zero VMs. Guests managed outside that
libvirt connection (including Docker Android guests) are not shown.

### Optional read-only template preflight card

The standalone preflight card is separate from the VM inventory card. Pass
an absolute local template path explicitly. An optional previously saved
fingerprint also compares the template settings and reads the full ISO to
hash it:

```bash
VMTOOLS_PREFLIGHT_TEMPLATE="$PWD/normalized.json" \
VMTOOLS_PREFLIGHT_FINGERPRINT="$PWD/expected-fingerprint.json" \
quickshell --path ./widgets/quickshell/preflight.qml
```

Omit `VMTOOLS_PREFLIGHT_FINGERPRINT` to run only the local template and storage
checks. With no valid template path, the card runs nothing. It checks once
on launch and only again when you press **Recheck**. It shows resource totals
and check status without displaying local paths. The card does not query
libvirt, apply a template, stage a backup, or start a VM. It is not installed
or enabled in iNiR; checking ISO bytes is not authenticity verification.

## Install (this machine)

System package (NixOS): `windowsvm` / `linuxvm` / `androidvm` on PATH via `apple-virtualization` → `packages/vmtools`. After a rebuild that picks up ≥0.1.1, `vmtools` is on PATH too.

Dev wrappers (no rebuild):

```bash
export PATH="$HOME/.local/bin:$PATH"   # → Projects/vmtools via bin/run-tool.py
```

## Android / Docker-Android-Pro

`androidvm` manages the Pro backend. Credentials must be provided legitimately:

- env: `ANDROIDVM_DOCKER_USER` + `ANDROIDVM_DOCKER_TOKEN`
- or file: `~/.config/vmtools/secrets.env` (mode `0600`, never commit)

`androidvm setup` runs `docker login` only with those credentials. No bypass of sponsor gates.

**Rotate any token that was pasted into chat.**

## Layout

```text
~/.local/share/vmtools/{isos,disks,cache,metadata,logs,android}/
~/.config/vmtools/config.json
~/.config/vmtools/secrets.env   # optional, gitignored location outside repo
```

## Docs

See `docs/` for architecture, per-tool notes, ISO sources, NixOS, verification, and agent handoff.

## License

MIT — see [LICENSE](LICENSE).

### Optional iNiR local template preflight

VMTools wheels and the Nix package ship the custom widget under
`share/vmtools/widgets/inir/vmtools-preflight/`. Copy that directory as
`vmtools-preflight` into `${XDG_CONFIG_HOME:-$HOME/.config}/inir/widgets/`,
then select **VMTools Preflight** from iNiR's custom widgets. Before
launching iNiR, set `VMTOOLS_PREFLIGHT_TEMPLATE` in its environment to
the absolute path of a local VM template and ensure `vmtools` is on its
PATH. Focus the card and press Space, or click it, to check. No scans run
at startup or in the background. The card only calls the read-only
`vmtools plan` command; it shows requested resources and warns on
failure. It does not contact libvirt, compare a fingerprint, or verify
whether a guest can boot. The separate standalone widgets remain in
`share/vmtools/widgets/quickshell/`.
