# NixOS

Host already enables libvirt / QEMU / swtpm / virt-manager via
`modules/apple-virtualization.nix`.

User groups: `libvirtd`, `kvm`, `docker`.

Default URI for these tools: `qemu:///session` (disks under `~/.local/share`).
For `qemu:///system`, put disks in `/var/lib/libvirt/images` (or make `$HOME`
searchable by the qemu user — mode `0700` home will break system URI).

## Package (`nix/package.nix`)

The stdlib-only Python package installs `vmtools`, `windowsvm`, `linuxvm`,
`androidvm`, `iosvm` and `macosvm`. The PATH wrappers expose these core dependencies:

- qemu_kvm, libvirt (`virsh`, `virt-install`), virt-manager, virt-viewer
- guestfs-tools, swtpm, docker-client, curl, coreutils

The Linux and Windows `doctor` commands prefer the UEFI firmware shipped
with the QEMU executable on PATH. They require a CODE and VARS pair from
one directory and report the two selected files.

## Suggested system wire-up (mirror apple-vm-tools)

1. Call `nix/package.nix`. That file is the only package definition
   (version string lives there; currently 0.1.2). `nix/vm-tools.nix`
   only re-exports it. Do not paste a second expression with its own
   version. Set the source path relative to the module containing this code.

   ```nix
   # modules/apple-virtualization.nix (or a new modules/vmtools.nix)
   vmTools = pkgs.callPackage ./path/to/vmtools/nix/package.nix { };
   # ...
   environment.systemPackages = [
     # ...
     vmTools
   ];
   ```

   For a flake pin, `fetchFromGitHub` the tag you want and override `src`.
   Prefetch the narHash; do not invent it. A local path is enough while
   developing.

2. `nixos-rebuild switch`. Confirm:

   ```bash
   which windowsvm linuxvm androidvm
   windowsvm doctor
   linuxvm doctor
   androidvm doctor
   ```

Until wired, the repo installs user wrappers at `~/.local/bin/{windowsvm,linuxvm,androidvm}`
pointing at system `python3` + `bin/run-tool.py`.

## Android Pro secrets

Keep out of the Nix store and out of git:

```bash
install -m 600 /dev/null ~/.config/vmtools/secrets.env
# ANDROIDVM_DOCKER_USER=...
# ANDROIDVM_DOCKER_TOKEN=...
```

`androidvm setup` / `doctor` load that file.

## Libvirt diagnostics

Run `linuxvm doctor` or `windowsvm doctor` to check access using the configured
libvirt connection. Each virsh check uses a read-only connection and a
five-second timeout. For JSON output, put the flag before the subcommand,
for example `linuxvm --json doctor`. Exit status 3 indicates a blocking check.

A session connection uses your own libvirt instance and user networking by
default. A local system connection also checks whether the `default` libvirt
network is active. If the connection is denied, check the relevant service,
socket and authorization policy for the selected URI. A successful probe
confirms read-only access. VM creation and startup also depend on write
authorization and access to the guest's files.

## Guest startup

`linuxvm start NAME` and `windowsvm start NAME` check the selected guest
before issuing a start. Use `resume NAME` for a paused guest. The start
request allows up to 60 seconds. If virsh returns an error or times out,
the command makes a five-second read-only check of the same guest UUID
through the original connection. Review the reported error and current
state before retrying if startup could not be confirmed.
