import hashlib
import io
import pathlib
import tarfile
import tempfile
import unittest
import zipfile
from contextlib import ExitStack
from types import SimpleNamespace
from unittest import mock

from lab import cores


class PinnedReleases(unittest.TestCase):
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        cache = resources.enter_context(tempfile.TemporaryDirectory())
        resources.enter_context(mock.patch.object(cores, "CORES_DIR", pathlib.Path(cache)))

        self.binary = b"fixture binary"
        with io.BytesIO() as stream:
            with zipfile.ZipFile(stream, "w") as archive:
                archive.writestr("xray", self.binary)
            self.archive = stream.getvalue()
        self.pin = {
            **cores.RELEASES["xray"],
            "archive_sha256": hashlib.sha256(self.archive).hexdigest(),
            "sha256": hashlib.sha256(self.binary).hexdigest(),
        }
        resources.enter_context(mock.patch.dict(cores.RELEASES, xray=self.pin))
        self.download = resources.enter_context(mock.patch.object(cores.urllib.request, "urlopen"))

    def test_installs_pinned_archive_and_reuses_verified_cache_offline(self):
        self.download.return_value.__enter__.return_value = io.BytesIO(self.archive)
        installed = cores.check_updates(["xray"])
        request = self.download.call_args.args[0]
        self.assertEqual(
            request.full_url,
            "https://github.com/XTLS/Xray-core/releases/download/v26.11.9/Xray-linux-64.zip",
        )
        self.assertEqual(pathlib.Path(installed["xray"]["path"]).read_bytes(), self.binary)
        self.download.reset_mock()

        self.assertEqual(cores.check_updates(["xray"], offline=True), installed)
        self.download.assert_not_called()

    def test_bad_archive_cannot_overwrite_verified_cache(self):
        self.download.return_value.__enter__.return_value = io.BytesIO(self.archive)
        cores.check_updates(["xray"])
        self.download.return_value.__enter__.return_value = io.BytesIO(b"different archive")

        with self.assertRaisesRegex(SystemExit, "SHA-256 mismatch"):
            cores.check_updates(["xray"], force=True)
        self.assertEqual(cores.installed_path("xray").read_bytes(), self.binary)

    def test_bad_cached_binary_is_rejected_offline(self):
        path = cores.release_path("xray")
        path.parent.mkdir(parents=True)
        path.write_bytes(b"different binary")
        path.chmod(0o755)

        with self.assertRaisesRegex(SystemExit, "no verified cached"):
            cores.check_updates(["xray"], offline=True)
        self.download.assert_not_called()

    def test_tachyon_comes_from_its_pin_or_an_explicit_binary(self):
        self.assertIn("tachyon", cores.ALL)
        with io.BytesIO() as stream:
            with tarfile.open(fileobj=stream, mode="w:gz") as archive:
                member = tarfile.TarInfo("./" + cores.RELEASES["tachyon"]["member"])
                member.size = len(self.binary)
                archive.addfile(member, io.BytesIO(self.binary))
            blob = stream.getvalue()
        pin = {
            **cores.RELEASES["tachyon"],
            "archive_sha256": hashlib.sha256(blob).hexdigest(),
            "sha256": hashlib.sha256(self.binary).hexdigest(),
        }
        self.download.return_value.__enter__.return_value = io.BytesIO(blob)
        opts = SimpleNamespace(bin=[], offline=False, force_update=False, ask_update=False)
        with mock.patch.dict(cores.RELEASES, tachyon=pin):
            resolved = cores.resolve(["tachyon"], opts)["tachyon"]
        self.assertEqual(
            self.download.call_args.args[0].full_url,
            "https://github.com/Dushnilin/tachyon-core/releases/download/v0.6.4/"
            "tachyon-core-linux-amd64-v0.6.4.tar.gz",
        )
        self.assertEqual((resolved["version"], pathlib.Path(resolved["path"]).read_bytes()),
                         ("v0.6.4", self.binary))
        self.download.reset_mock()

        path = cores.CORES_DIR / "tachyon-local"
        path.write_bytes(b"local tachyon")
        path.chmod(0o755)
        opts.bin = [f"tachyon={path}"]
        self.assertEqual(cores.resolve(["tachyon"], opts)["tachyon"]["path"], str(path))
        with self.assertRaisesRegex(SystemExit, "--bin tachyon.v058=PATH"):
            cores.resolve(["tachyon.v058"], opts)
        self.download.assert_not_called()


if __name__ == "__main__":
    unittest.main()
