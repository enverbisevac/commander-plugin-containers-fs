#!/usr/bin/env python3
"""Writable Commander filesystem for local container engines (protocol v1).

The public filesystem is stable while engine integrations live behind the
small Provider interface below:

    containers:///                         detected providers
    containers:///Docker/                  Docker containers
    containers:///Docker/my-app/etc/       files inside one container

Docker, Podman, and nerdctl intentionally share CliProvider because the small
command subset used here (ps, exec, cp) is compatible. A future engine with a
different API can implement Provider without changing URI parsing or Commander.
"""

import base64
import json
import os
import posixpath
import shutil
import subprocess
import sys
import tarfile
import urllib.parse


SCHEME = "containers"
COMMAND_TIMEOUT = 20
MAX_LIST_OUTPUT = 8 * 1024 * 1024
MAX_ARCHIVE_SCAN = 128 * 1024 * 1024
MAX_ENTRIES = 10_000


def resolve_command(command):
    """Find an engine CLI even under a desktop app's minimal GUI PATH."""
    found = shutil.which(command)
    if found:
        return found

    home = os.path.expanduser("~")
    names = [command]
    if os.name == "nt" and not command.lower().endswith(".exe"):
        names.append(command + ".exe")
    dirs = [
        os.path.join(home, ".docker", "bin"),
        "/usr/local/bin",
        "/opt/homebrew/bin",
        "/opt/podman/bin",
        "/Applications/Docker.app/Contents/Resources/bin",
    ]
    program_files = os.environ.get("ProgramFiles")
    if program_files:
        dirs.extend([
            os.path.join(program_files, "Docker", "Docker", "resources", "bin"),
            os.path.join(program_files, "RedHat", "Podman"),
        ])
    for directory in dirs:
        for name in names:
            candidate = os.path.join(directory, name)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


class ProviderError(Exception):
    pass


def reply(obj):
    print(json.dumps(obj, ensure_ascii=False))
    raise SystemExit(0)


def fail(message):
    reply({"ok": False, "error": str(message)})


def entry(name, is_dir, size=0, mtime=0):
    return {
        "name": name,
        "is_dir": bool(is_dir),
        "size": max(0, int(size or 0)),
        "mtime": int(mtime or 0),
    }


def parse_uri(uri):
    parsed = urllib.parse.urlsplit(uri)
    if parsed.scheme.lower() != SCHEME or parsed.netloc:
        raise ProviderError("not a containers URI")
    parts = [urllib.parse.unquote(p) for p in parsed.path.split("/") if p]
    if any(p in (".", "..") or "\x00" in p for p in parts):
        raise ProviderError("invalid container path")
    return parts


def parse_ps_output(data):
    """Parse our tab-delimited ps template into stable container names."""
    containers = []
    seen = set()
    for raw in data.decode("utf-8", "replace").splitlines():
        fields = raw.split("\t")
        if not fields or not fields[0].strip():
            continue
        ident = fields[0].strip()
        names = fields[1].strip() if len(fields) > 1 else ""
        name = (names.split(",", 1)[0] or ident).lstrip("/")
        if not name or "/" in name or name in seen:
            name = ident
        if name in seen:
            continue
        seen.add(name)
        containers.append(name)
    return containers


def parse_stat_records(data):
    """Decode NUL-separated path/kind/size/mtime records from LIST_SCRIPT."""
    fields = data.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()
    if len(fields) % 4:
        raise ProviderError("container returned an invalid directory listing")
    result = []
    for i in range(0, len(fields), 4):
        path = fields[i].decode("utf-8", "replace")
        name = posixpath.basename(path.rstrip("/"))
        if not name or name in (".", "..") or "/" in name:
            continue
        kind = fields[i + 1] == b"d"
        try:
            size = int(fields[i + 2] or b"0")
            mtime = int(fields[i + 3] or b"0")
        except ValueError:
            size, mtime = 0, 0
        result.append(entry(name, kind, 0 if kind else size, mtime))
    return result


LIST_SCRIPT = r'''
dir=$1
find "$dir" -mindepth 1 -maxdepth 1 -exec sh -c '
  for p do
    if [ -d "$p" ]; then kind=d; else kind=f; fi
    size=$(stat -L -c %s "$p" 2>/dev/null || printf 0)
    mtime=$(stat -L -c %Y "$p" 2>/dev/null || printf 0)
    printf "%s\0%s\0%s\0%s\0" "$p" "$kind" "$size" "$mtime"
  done
' commander-list {} +
'''.strip()


class LimitedReader:
    """Bound a streamed `engine cp ... -` archive without buffering it."""

    def __init__(self, stream, limit):
        self.stream = stream
        self.limit = limit
        self.total = 0

    def read(self, size=-1):
        if size < 0:
            size = self.limit - self.total + 1
        data = self.stream.read(size)
        self.total += len(data)
        if self.total > self.limit:
            raise ProviderError("container directory is too large to browse safely")
        return data


class Provider:
    """Minimal engine contract. Add new engines by implementing these methods."""

    key = ""
    label = ""

    def probe(self):
        raise NotImplementedError

    def list_containers(self):
        raise NotImplementedError

    def list_directory(self, container, path):
        raise NotImplementedError

    def read_file(self, container, path, max_bytes):
        raise NotImplementedError

    def copy_out(self, container, path, local):
        raise NotImplementedError

    def copy_in(self, local, container, path, is_dir):
        raise NotImplementedError

    def mkdir(self, container, path):
        raise NotImplementedError

    def rename(self, container, path, new_path):
        raise NotImplementedError

    def delete(self, container, path, is_dir):
        raise NotImplementedError


class CliProvider(Provider):
    """Docker-style CLI adapter shared by docker, podman, and nerdctl."""

    PS_FORMAT = "{{.ID}}\t{{.Names}}\t{{.Image}}\t{{.State}}"

    def __init__(self, key, label, command):
        self.key = key
        self.label = label
        self.command = command
        self.executable = resolve_command(command)

    def _run(self, args, timeout=COMMAND_TIMEOUT, limit=MAX_LIST_OUTPUT):
        try:
            proc = subprocess.run(
                [self.executable or self.command] + list(args),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ProviderError("%s is unavailable: %s" % (self.label, exc))
        if proc.returncode:
            message = proc.stderr.decode("utf-8", "replace").strip()
            raise ProviderError(message or "%s command failed" % self.label)
        if len(proc.stdout) > limit:
            raise ProviderError("%s returned too much data" % self.label)
        return proc.stdout

    def probe(self):
        # The root represents installed providers. Connectivity is checked
        # when the provider is opened, so a stopped daemon does not make Docker
        # mysteriously disappear from the filesystem.
        return self.executable is not None

    def list_containers(self):
        data = self._run(["ps", "-a", "--format", self.PS_FORMAT])
        return parse_ps_output(data)

    def list_directory(self, container, path):
        # Fast path for normal Linux images. It is NUL-safe for names and needs
        # only sh/find/stat (GNU or BusyBox). Distroless/stopped containers fall
        # back to the engine's archive-copy operation below.
        try:
            data = self._run(
                ["exec", container, "sh", "-c", LIST_SCRIPT, "commander", path]
            )
            return parse_stat_records(data)
        except ProviderError:
            return self._list_via_archive(container, path)

    def _copy_process(self, container, path, contents=False):
        source = path.rstrip("/") or "/"
        if contents:
            source = source + "/." if source != "/" else "/."
        try:
            return subprocess.Popen(
                [self.executable or self.command, "cp", "%s:%s" % (container, source), "-"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as exc:
            raise ProviderError("cannot start %s cp: %s" % (self.label, exc))

    @staticmethod
    def _stop_process(proc):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    def _list_via_archive(self, container, path):
        proc = self._copy_process(container, path, contents=True)
        found = {}
        try:
            reader = LimitedReader(proc.stdout, MAX_ARCHIVE_SCAN)
            with tarfile.open(fileobj=reader, mode="r|*") as archive:
                for member in archive:
                    name = member.name
                    while name.startswith("./"):
                        name = name[2:]
                    name = name.strip("/")
                    if not name or name == ".":
                        continue
                    first, _, remainder = name.partition("/")
                    if first in (".", "..") or not first:
                        continue
                    is_dir = bool(remainder) or member.isdir()
                    current = found.get(first)
                    candidate = entry(
                        first,
                        is_dir,
                        0 if is_dir else member.size,
                        member.mtime,
                    )
                    if current is None or (is_dir and not current["is_dir"]):
                        found[first] = candidate
                    if len(found) > MAX_ENTRIES:
                        raise ProviderError("container directory has too many entries")
            code = proc.wait(timeout=COMMAND_TIMEOUT)
            if code:
                message = proc.stderr.read().decode("utf-8", "replace").strip()
                raise ProviderError(message or "%s cp failed" % self.label)
        except (tarfile.TarError, OSError, subprocess.TimeoutExpired) as exc:
            raise ProviderError("cannot browse container directory: %s" % exc)
        finally:
            self._stop_process(proc)
        return list(found.values())

    def read_file(self, container, path, max_bytes):
        proc = self._copy_process(container, path)
        try:
            reader = LimitedReader(proc.stdout, max(MAX_ARCHIVE_SCAN, max_bytes + 1024 * 1024))
            with tarfile.open(fileobj=reader, mode="r|*") as archive:
                for member in archive:
                    if not member.isfile():
                        continue
                    source = archive.extractfile(member)
                    data = source.read(max_bytes) if source else b""
                    return data
            code = proc.wait(timeout=COMMAND_TIMEOUT)
            if code:
                message = proc.stderr.read().decode("utf-8", "replace").strip()
                raise ProviderError(message or "%s cp failed" % self.label)
            raise ProviderError("container path is not a regular file")
        except (tarfile.TarError, OSError, subprocess.TimeoutExpired) as exc:
            raise ProviderError("cannot read container file: %s" % exc)
        finally:
            self._stop_process(proc)

    def copy_out(self, container, path, local):
        self._run(["cp", "%s:%s" % (container, path), local], timeout=3600)

    def copy_in(self, local, container, path, is_dir):
        # For a directory, copy its contents to the exact target URI. Passing
        # the directory itself would nest its basename when the target exists.
        source = os.path.join(local, ".") if is_dir else local
        self._run(["cp", source, "%s:%s" % (container, path)], timeout=3600)

    def mkdir(self, container, path):
        self._run(["exec", container, "mkdir", "-p", "--", path])

    def rename(self, container, path, new_path):
        self._run(["exec", container, "mv", "--", path, new_path])

    def delete(self, container, path, is_dir):
        args = ["exec", container, "rm", "-rf" if is_dir else "-f", "--", path]
        self._run(args, timeout=3600)


# Same-dialect providers are one-line additions. Engines with a different API
# implement Provider and can be appended here without touching browse routing.
PROVIDERS = [
    CliProvider("docker", "Docker", "docker"),
    CliProvider("podman", "Podman", "podman"),
    CliProvider("nerdctl", "Nerdctl", "nerdctl"),
]


def provider_for(segment):
    folded = segment.casefold()
    for provider in PROVIDERS:
        if folded in (provider.key.casefold(), provider.label.casefold()):
            return provider
    raise ProviderError("unknown container provider: %s" % segment)


def do_list(uri):
    parts = parse_uri(uri)
    if not parts:
        available = [
            entry(provider.label, True)
            for provider in PROVIDERS
            if provider.probe()
        ]
        return sorted(available, key=lambda item: item["name"].casefold())

    provider = provider_for(parts[0])
    if len(parts) == 1:
        return [entry(name, True) for name in provider.list_containers()]

    container = parts[1]
    path = "/" + "/".join(parts[2:]) if len(parts) > 2 else "/"
    items = provider.list_directory(container, path)
    return sorted(items, key=lambda item: (not item["is_dir"], item["name"].casefold()))


def do_read(uri, max_bytes):
    parts = parse_uri(uri)
    if len(parts) < 3:
        raise ProviderError("no container file selected")
    provider = provider_for(parts[0])
    path = "/" + "/".join(parts[2:])
    data = provider.read_file(parts[1], path, max_bytes)
    return base64.b64encode(data).decode("ascii")


def writable_target(uri):
    parts = parse_uri(uri)
    if len(parts) < 3:
        raise ProviderError("select a path inside a container")
    return provider_for(parts[0]), parts[1], "/" + "/".join(parts[2:])


def remove_local_target(path):
    if not os.path.lexists(path):
        return
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def do_get(uri, local, overwrite):
    if not local:
        raise ProviderError("no local target")
    provider, container, path = writable_target(uri)
    parent = os.path.dirname(os.path.abspath(local))
    os.makedirs(parent, exist_ok=True)
    if os.path.lexists(local):
        if not overwrite:
            raise ProviderError("local target already exists")
    stage = "%s.commander-part-%d" % (local, os.getpid())
    remove_local_target(stage)
    print("@progress 0 0", file=sys.stderr, flush=True)
    try:
        provider.copy_out(container, path, stage)
        if os.path.lexists(local):
            remove_local_target(local)
        os.replace(stage, local)
    finally:
        remove_local_target(stage)


def do_put(local, uri, is_dir, overwrite):
    if not local or not os.path.lexists(local):
        raise ProviderError("local source not found")
    provider, container, path = writable_target(uri)
    # Container CLIs replace files and merge directories at an existing target.
    # Refuse the only policy we cannot honor; Commander currently sends overwrite.
    if not overwrite:
        raise ProviderError("non-overwriting copy-in is not supported")
    print("@progress 0 0", file=sys.stderr, flush=True)
    provider.copy_in(local, container, path, bool(is_dir))


def do_mkdir(uri):
    provider, container, path = writable_target(uri)
    provider.mkdir(container, path)


def do_rename(uri, new_uri):
    provider, container, path = writable_target(uri)
    new_provider, new_container, new_path = writable_target(new_uri)
    if provider is not new_provider or container != new_container:
        raise ProviderError("rename must stay in the same container")
    provider.rename(container, path, new_path)


def do_delete(uri, is_dir):
    provider, container, path = writable_target(uri)
    provider.delete(container, path, bool(is_dir))


def main():
    if len(sys.argv) < 3:
        fail("usage: containersfs.py <method> <paramsJson>")
    try:
        params = json.loads(sys.argv[2])
        uri = params.get("uri", "")
        if not uri:
            raise ProviderError("no URI")
        if sys.argv[1] == "fs.list":
            reply({"ok": True, "entries": do_list(uri)})
        if sys.argv[1] == "fs.read":
            limit = max(0, min(int(params.get("maxBytes", 8 * 1024 * 1024)), 24 * 1024 * 1024))
            reply({"ok": True, "data_base64": do_read(uri, limit)})
        if sys.argv[1] == "fs.get":
            do_get(uri, params.get("local", ""), bool(params.get("overwrite", False)))
            reply({"ok": True})
        if sys.argv[1] == "fs.put":
            do_put(
                params.get("local", ""),
                uri,
                params.get("isDir", False),
                bool(params.get("overwrite", False)),
            )
            reply({"ok": True})
        if sys.argv[1] == "fs.mkdir":
            do_mkdir(uri)
            reply({"ok": True})
        if sys.argv[1] == "fs.rename":
            do_rename(uri, params.get("newUri", ""))
            reply({"ok": True})
        if sys.argv[1] == "fs.delete":
            do_delete(uri, params.get("isDir", False))
            reply({"ok": True})
        raise ProviderError("unknown method: %s" % sys.argv[1])
    except (ProviderError, ValueError, TypeError) as exc:
        fail(exc)


if __name__ == "__main__":
    main()
