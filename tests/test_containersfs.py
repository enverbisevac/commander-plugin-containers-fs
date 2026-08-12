import importlib.util
import os
import pathlib
import tempfile
import unittest
from unittest import mock


ROOT = pathlib.Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("containersfs", ROOT / "containersfs.py")
containersfs = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(containersfs)


class ContainersFsTests(unittest.TestCase):
    class FakeProvider(containersfs.Provider):
        key = "fake"
        label = "Fake"

        def probe(self):
            return True

        def list_containers(self):
            return ["web"]

        def list_directory(self, container, path):
            assert (container, path) == ("web", "/etc")
            return [containersfs.entry("hosts", False, 12, 34)]

        def read_file(self, container, path, max_bytes):
            assert (container, path, max_bytes) == ("web", "/etc/hosts", 4)
            return b"host"

        def copy_out(self, container, path, local):
            self.last = ("get", container, path, local)
            pathlib.Path(local).write_text("copied out")

        def copy_in(self, local, container, path, is_dir):
            self.last = ("put", local, container, path, is_dir)

        def mkdir(self, container, path):
            self.last = ("mkdir", container, path)

        def rename(self, container, path, new_path):
            self.last = ("rename", container, path, new_path)

        def delete(self, container, path, is_dir):
            self.last = ("delete", container, path, is_dir)

    def test_parse_uri_levels(self):
        self.assertEqual(containersfs.parse_uri("containers:///"), [])
        self.assertEqual(
            containersfs.parse_uri("containers:///Docker/web/etc/nginx"),
            ["Docker", "web", "etc", "nginx"],
        )

    def test_parse_uri_rejects_parent_segments(self):
        with self.assertRaises(containersfs.ProviderError):
            containersfs.parse_uri("containers:///Docker/web/etc/../secret")

    def test_parse_ps_output_prefers_name_and_falls_back_to_id(self):
        data = b"abc123\tweb\tnginx:latest\trunning\ndef456\t\tbusybox\texited\n"
        self.assertEqual(containersfs.parse_ps_output(data), ["web", "def456"])

    def test_parse_nul_safe_stat_records(self):
        data = b"\0".join(
            [
                b"/tmp/a file", b"f", b"12", b"1700000000",
                b"/tmp/sub", b"d", b"4096", b"1700000001", b"",
            ]
        )
        self.assertEqual(
            containersfs.parse_stat_records(data),
            [
                {"name": "a file", "is_dir": False, "size": 12, "mtime": 1700000000},
                {"name": "sub", "is_dir": True, "size": 0, "mtime": 1700000001},
            ],
        )

    def test_provider_lookup_is_label_or_key_case_insensitive(self):
        self.assertEqual(containersfs.provider_for("docker").key, "docker")
        self.assertEqual(containersfs.provider_for("Nerdctl").key, "nerdctl")

    def test_cli_discovery_does_not_depend_on_gui_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            cli = pathlib.Path(tmp) / "docker"
            cli.write_text("#!/bin/sh\n")
            cli.chmod(0o755)
            real_isfile = os.path.isfile

            def fake_isfile(path):
                return real_isfile(cli) if path == "/usr/local/bin/docker" else False

            with mock.patch.object(containersfs.shutil, "which", return_value=None), \
                 mock.patch.object(containersfs.os.path, "isfile", side_effect=fake_isfile), \
                 mock.patch.object(containersfs.os, "access", return_value=True):
                self.assertEqual(containersfs.resolve_command("docker"), "/usr/local/bin/docker")

    def test_provider_contract_drives_all_filesystem_levels(self):
        original = containersfs.PROVIDERS
        containersfs.PROVIDERS = [self.FakeProvider()]
        try:
            self.assertEqual(containersfs.do_list("containers:///"), [containersfs.entry("Fake", True)])
            self.assertEqual(containersfs.do_list("containers:///Fake/"), [containersfs.entry("web", True)])
            self.assertEqual(
                containersfs.do_list("containers:///Fake/web/etc"),
                [containersfs.entry("hosts", False, 12, 34)],
            )
            self.assertEqual(containersfs.do_read("containers:///Fake/web/etc/hosts", 4), "aG9zdA==")
        finally:
            containersfs.PROVIDERS = original

    def test_writable_contract_routes_exact_container_and_local_paths(self):
        original = containersfs.PROVIDERS
        fake = self.FakeProvider()
        containersfs.PROVIDERS = [fake]
        try:
            with tempfile.TemporaryDirectory() as tmp:
                out = os.path.join(tmp, "hosts")
                containersfs.do_get("containers:///Fake/web/etc/hosts", out, True)
                self.assertEqual(pathlib.Path(out).read_text(), "copied out")
                self.assertEqual(fake.last[:3], ("get", "web", "/etc/hosts"))
                self.assertTrue(fake.last[3].startswith(out + ".commander-part-"))

                containersfs.do_put(out, "containers:///Fake/web/tmp/hosts", False, True)
                self.assertEqual(fake.last, ("put", out, "web", "/tmp/hosts", False))
                containersfs.do_mkdir("containers:///Fake/web/tmp/new")
                self.assertEqual(fake.last, ("mkdir", "web", "/tmp/new"))
                containersfs.do_rename(
                    "containers:///Fake/web/tmp/old",
                    "containers:///Fake/web/tmp/new",
                )
                self.assertEqual(fake.last, ("rename", "web", "/tmp/old", "/tmp/new"))
                containersfs.do_delete("containers:///Fake/web/tmp/new", True)
                self.assertEqual(fake.last, ("delete", "web", "/tmp/new", True))
        finally:
            containersfs.PROVIDERS = original

    def test_writes_cannot_target_provider_or_container_roots(self):
        for uri in ("containers:///", "containers:///Docker", "containers:///Docker/web"):
            with self.assertRaises(containersfs.ProviderError):
                containersfs.writable_target(uri)

    def test_directory_copy_in_targets_contents_not_nested_basename(self):
        provider = containersfs.CliProvider("fake", "Fake", "fake")
        provider._run = mock.Mock()
        provider.copy_in("/local/folder", "web", "/tmp/folder", True)
        provider._run.assert_called_once_with(
            ["cp", os.path.join("/local/folder", "."), "web:/tmp/folder"],
            timeout=3600,
        )

    def test_failed_copy_out_preserves_an_existing_destination(self):
        original = containersfs.PROVIDERS
        fake = self.FakeProvider()
        fake.copy_out = mock.Mock(side_effect=containersfs.ProviderError("copy failed"))
        containersfs.PROVIDERS = [fake]
        try:
            with tempfile.TemporaryDirectory() as tmp:
                out = pathlib.Path(tmp) / "hosts"
                out.write_text("original")
                with self.assertRaises(containersfs.ProviderError):
                    containersfs.do_get("containers:///Fake/web/etc/hosts", str(out), True)
                self.assertEqual(out.read_text(), "original")
                self.assertEqual(list(out.parent.glob("hosts.commander-part-*")), [])
        finally:
            containersfs.PROVIDERS = original


if __name__ == "__main__":
    unittest.main()
