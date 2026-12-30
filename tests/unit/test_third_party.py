"""docs/third_party.md names what the archives bring that others made, in exactly the versions that are pinned here."""
import importlib.util
import io
import json
from pathlib import Path
import re
import tarfile
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[2]


def script(name):
    spec = importlib.util.spec_from_file_location("third_party_" + name, ROOT / "scripts" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


release, windows = script("build_linux_release"), script("build_windows_portable")


class ThirdPartyTests(unittest.TestCase):
    def setUp(self):
        self.text = (ROOT / "docs/third_party.md").read_text(encoding="utf-8")
        self.lock = json.loads((release.PACKAGES / "linux-packages-lock.json").read_text(encoding="utf-8"))

    def bundle(self, folder, lock_name):
        """The archive itself, which is not in the repository; None where it does not lie beside its pin."""
        lock = json.loads((folder / lock_name).read_text(encoding="utf-8"))
        path = folder / lock["archive"]
        if not path.is_file():
            self.skipTest(f"{lock['archive']} is not in this copy")
        return tarfile.open(path)

    def test_every_linux_package_is_named_and_no_other(self):
        self.assertIn(f"`{self.lock['archive']}`", self.text)
        brought = {*self.lock["engines"], *(tool["path"].rsplit("/", 1)[1] for tool in self.lock["tools"].values())}
        named = set(re.findall(r"[\w.-]+-linux-ubuntu24-v\d+|cutadapt-[\w.-]+-linux-v\d+|[\d.]+-metapool-v\d+", self.text))
        self.assertEqual(named, brought)

    def test_the_ubuntu_image_is_the_pinned_one(self):
        image = json.loads((ROOT / "vendor/ubuntu-24.04-wsl/ubuntu-lock.json").read_text(encoding="utf-8"))
        for value in (image["file"], image["sha256"], image["source_url"].rsplit("/", 1)[0]):
            self.assertIn(value, self.text)

    def test_the_libraries_beside_the_programs_are_the_named_ones(self):
        found = set()
        with self.bundle(release.PACKAGES, "linux-packages-lock.json") as tar:
            for member in tar:
                if member.isfile() and "/runtime/lib" in member.name:
                    data = tar.extractfile(member).read()
                    glibc = re.search(rb"GNU C Library \(Ubuntu GLIBC ([^)]+)\)", data)
                    note = re.search(rb'\{"type":"deb","os":"ubuntu","name":"([^"]+)","version":"([^"]+)"', data)
                    if glibc or note:
                        found.add(("glibc", glibc[1].decode()) if glibc else (note[1].decode(), note[2].decode()))
        self.assertGreaterEqual(len(found), 2)
        table = self.text.split("## The libraries beside those programs")[1].split("\n## ")[0]
        self.assertEqual({(name, version) for name, version in re.findall(r"\| (glibc|gcc-14) \[([^\]]+)\]", table)}, found)

    def test_the_python_of_the_linux_archive_is_the_named_one(self):
        with self.bundle(release.PYTHON, "linux-python-lock.json") as tar:
            manifest = json.load(io.TextIOWrapper(tar.extractfile("python/bundle-manifest.json"), encoding="utf-8"))
        table = self.text.split("## Only in the archive for Linux")[1]
        self.assertEqual({line.split("\t")[1] for line in manifest["packages"]}, set(re.findall(r" \[([^\]]+)\]\(https://launchpad", table)))

    def test_the_python_for_windows_is_the_pinned_package(self):
        pin = json.loads(windows.PYTHON_PIN.read_text(encoding="utf-8"))
        for value in (f"CPython {pin['version']} for x64", pin["url"], pin["sha256"]):
            self.assertIn(value, self.text)

    def test_the_folder_for_windows_is_built_with_that_package_alone(self):
        taken = ["DLLs/a.dll", "Doc/html/license.html", "LICENSE.txt", "Lib/os.py", "python.exe", "tcl/tk8.6/license.terms"]
        with tempfile.TemporaryDirectory() as folder:
            package, pin = Path(folder) / "python.zip", Path(folder) / "pin.json"
            with zipfile.ZipFile(package, "w") as archive:
                for name in (*taken, "Doc/html/index.html", "include/Python.h", "libs/python3.lib"):
                    archive.writestr(name, name)
            named = {"file": "python.zip", "url": "https://www.python.org/", "sha256": "0" * 64}
            pin.write_text(json.dumps(named), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "is not the pinned python.zip"):
                windows.unpack_python(package, Path(folder) / "refused", pin)
            self.assertFalse((Path(folder) / "refused").exists())
            pin.write_text(json.dumps({**named, "sha256": windows.sha256(package)}), encoding="utf-8")
            unpacked = windows.unpack_python(package, Path(folder) / "taken", pin)
            self.assertEqual(sorted(path.relative_to(unpacked).as_posix() for path in unpacked.rglob("*") if path.is_file()), taken)

    def test_the_notices_of_that_python_travel_with_it(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder).resolve()
            for name in (*windows.ROOT_RUNTIME, "DLLs/_ssl.pyd", "Lib/os.py", "Lib/encodings/__init__.py", "Lib/tkinter/__init__.py", "Lib/sqlite3/__init__.py",
                         *(f"tcl/{part}/init.tcl" for part in windows.TCL_DIRECTORIES), "tcl/tk8.6/license.terms", windows.LICENSE_PAGE):
                (runtime / name).parent.mkdir(parents=True, exist_ok=True)
                (runtime / name).write_text("Regents of the University of California", encoding="utf-8")
            (runtime / "LICENSE.txt").write_text("PYTHON SOFTWARE FOUNDATION LICENSE, Microsoft Distributable Code, Julian R Seward, libffi - Copyright, Apache License, "
                                                 "Regents of the University of California", encoding="utf-8")
            page = "Thai Open Source Software Center, Jean-loup Gailly"
            (runtime / windows.LICENSE_PAGE).write_text(page, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "lacks a notice that has to travel with it: Stefan Krah"):
                windows.runtime_sources(runtime)
            (runtime / windows.LICENSE_PAGE).write_text(page + ", Stefan Krah", encoding="utf-8")
            self.assertEqual(sorted(name for name in windows.runtime_sources(runtime) if name.startswith("licenses/")),
                             ["licenses/Python-LICENSE.txt", "licenses/Python-incorporated-software.html", "licenses/Tcl-Tk-license.terms"])

    def test_a_link_leads_to_the_version_it_names(self):
        links = re.findall(r"\[([^\]]+)\]\(https://launchpad\.net/ubuntu/\+source/[^/]+/([^)]+)\)", self.text)
        self.assertGreater(len(links), 15)
        for shown, where in links:
            self.assertEqual(shown, where)


if __name__ == "__main__":
    unittest.main()
