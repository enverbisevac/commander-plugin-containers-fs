# Containers Filesystem for Commander

A cross-platform [Commander](https://enver.bisevac.com/commander) protocol-v1 plugin
that lets you browse and manage the filesystems of Docker, Podman, and
containerd/nerdctl containers as ordinary Commander folders. Copy files in or
out, create folders, rename entries, and delete them from the same dual-pane UI.

This is an **advanced** plugin (`visibility: "advanced"`): it appears in the marketplace,
Places, and pane navigation only when Commander is in Advanced mode.

## Requirements

At least one container CLI on your `PATH` (or in a common install location the plugin
probes — `~/.docker/bin`, `/usr/local/bin`, Homebrew, `/opt/podman/bin`, Docker.app, and
Windows Program Files):

- `docker`, `podman`, or `nerdctl`.

The root view lists every installed CLI even when its daemon is stopped. Reads use a
fast `sh`/`find`/`stat` path where available and fall back to a streamed `engine cp … -`
tar read for stopped or distroless containers. No third-party Python packages are used,
so it runs the same on macOS, Linux, and Windows.

## Install

Python 3.9 or newer is recommended (only used to shell out to the container CLI).

```sh
./install.sh
```

Restart Commander (in Advanced mode). Open **Places → Containers**, or navigate to
`containers:///`. The tree is provider → container → inner path. Provider and
container roots are structural and remain immutable; paths inside a container
support copy-in/out, mkdir, rename, and delete.

The engine's `cp` command can usually copy in/out of stopped containers.
Creating, renaming, and deleting run `mkdir`, `mv`, and `rm` inside the
container, so those actions require a running container with the corresponding
utility available (a distroless image may intentionally omit them).

To install manually, copy this directory to Commander's user plugin folder:

- macOS: `~/Library/Application Support/Commander/plugins/containers-fs`
- Linux: `${XDG_DATA_HOME:-~/.local/share}/commander/plugins/containers-fs`
- Windows: `%APPDATA%\Commander\plugins\containers-fs`

## Test and develop

The test suite uses only the Python standard library (fakes the container CLIs), so it
needs no daemon:

```sh
python3 -m unittest discover -s tests -v
```

Run the fs methods directly against a real engine:

```sh
python3 containersfs.py fs.list '{"uri":"containers:///"}'
python3 containersfs.py fs.list '{"uri":"containers://docker/<container>/etc"}'
python3 containersfs.py fs.get '{"uri":"containers:///Docker/<container>/etc/hosts","local":"/tmp/hosts","overwrite":true}'
```

The program writes exactly one JSON reply to stdout. Diagnostics belong on stderr.
A handled problem returns exit status 0 with `{"ok":false,"error":"..."}`, allowing
Commander to fall back safely.

## Adding another engine

`CliProvider` shares the compatible `ps`/`exec`/`cp` subset across Docker,
Podman, and nerdctl. To support another same-dialect CLI, add one entry to
`PROVIDERS`; for a different API, subclass `Provider` and implement the browse,
copy, mkdir, rename, and delete methods.

## Protocol

Commander drives a plugin as a one-shot subprocess: `<exec...> <method> <paramsJson>`,
reading one JSON object from stdout. This plugin implements the writable `fs`
capability (`fs.list`, `fs.read`, `fs.get`, `fs.put`, `fs.mkdir`, `fs.rename`,
`fs.delete`) for the `containers` scheme and advertises a `containers:///` root.
The full wire protocol and catalog schema live in the
[Commander documentation](https://enver.bisevac.com/commander).

## Packaging

A marketplace entry points at a zip of `plugin.json` + the executable at its root, plus
the archive's SHA-256 checksum. The [commander-plugins](https://github.com/enverbisevac/commander-plugins)
catalog builds that automatically from the pinned submodule.

## License

MIT.
