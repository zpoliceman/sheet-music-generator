"""Exercise the Windows receiver using a local mirror of the server files."""
from contextlib import contextmanager
import ctypes
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from urllib.parse import quote


ROOT = Path(__file__).resolve().parents[2]
RECEIVER = ROOT / "接收乐谱.ps1"
POWERSHELL = Path(r"C:\Program Files\PowerShell\7\pwsh.exe")
RETURNED = "成品乐谱/服务器回传"
MANIFEST = "全部乐谱.download.json"
NEXT = MANIFEST + ".next"
LABEL = "歌手 - 歌名"
SUFFIXES = {
    "guitar_pdf": "吉他弹唱谱.pdf",
    "vocal_pdf": "人声简谱.pdf",
    "guitar_midi": "吉他弹唱谱.mid",
    "guitar_audio": "吉他弹唱谱.mp3",
    "accompaniment_audio": "原曲伴奏.mp3",
    "mix_audio": "原唱.mp3",
    "vocals_audio": "单人声.mp3",
}
GUITAR = ("guitar_pdf", "guitar_midi", "guitar_audio")
AUDIO_ATTRS = {
    "guitar_midi": "data-midi",
    "guitar_audio": "data-guitar-audio",
    "accompaniment_audio": "data-acc-audio",
    "mix_audio": "data-mix-audio",
    "vocals_audio": "data-vocals-audio",
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def make_snapshot(mirror, version, revisions=None, *, legacy_pdf=False):
    revisions = revisions or {}
    roles = SUFFIXES if version == 2 else ("guitar_pdf", "vocal_pdf")
    files = {}
    for role in roles:
        name = LABEL + "_" + SUFFIXES[role]
        if role == "guitar_pdf" and legacy_pdf:
            name = LABEL + "_吉他伴奏谱.pdf"
        path = f"乐谱/{LABEL}/{name}"
        contents = f"{role} {revisions.get(role, 1)}".encode()
        dest = mirror / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(contents)
        entry = {"path": path, "sha256": digest(contents)}
        if role.endswith("_pdf"):
            entry["pages"] = 2
        if version == 2:
            entry.update(song=LABEL, role=role)
        files[role] = entry

    def html(prefix):
        links = []
        attrs = []
        for role, entry in files.items():
            url = quote(prefix + entry["path"])
            if role.endswith("_pdf") or role == "guitar_midi":
                links.append(f'<a href="{url}">{role}</a>')
            if role in AUDIO_ATTRS:
                attrs.append(f'{AUDIO_ATTRS[role]}="{url}"')
        return "<html>" + "".join(links) + "<button " + " ".join(attrs) + ">试听</button></html>"

    history = f"<html>{version} / {revisions}</html>"
    snapshot = dict(version=version, songs=1, files=list(files.values()), html=html(RETURNED + "/"))
    if version == 2:
        snapshot.update(library_html=html(""), history_html=history, history_sha256=digest(history.encode()))
    (mirror / "全部乐谱.json").write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
    (mirror / "查阅.html").write_text(history, encoding="utf-8")
    return snapshot, files


@contextmanager
def lock_file_for_reading(path):
    """Block replacement of an existing file while allowing a receiver to inspect it."""
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    handle = create(str(path), 0x80000000, 1, None, 3, 0, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        close(handle)


@unittest.skipUnless(os.name == "nt" and POWERSHELL.is_file(), "需要在 Windows 上运行 PowerShell 7")
class ReturnedScoreReceiverTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.workspace = self.base / "电脑"
        self.workspace.mkdir()
        self.remote = self.base / "服务器"
        self.remote.mkdir()
        self.returned = self.workspace / RETURNED

    def receive(self, *args, success=True):
        result = subprocess.run(
            [str(POWERSHELL), "-NoProfile", "-File", str(RECEIVER), "-Workspace", str(self.workspace),
             "-FromDirectory", str(self.remote), *args],
            capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(result.returncode == 0, success, msg=result.stdout + result.stderr)
        return result

    def installed_bytes(self):
        return {
            p.relative_to(self.workspace).as_posix(): p.read_bytes()
            for p in self.workspace.rglob("*")
            if p.is_file() and p.name != ".接收.lock"
        }

    def put_override(self, files, *, version=2):
        marker = (self.returned / files["guitar_pdf"]["path"]).with_suffix(".本机选法.json")
        local = {}
        for role in GUITAR if version == 2 else GUITAR[:1]:
            dest = self.returned / files[role]["path"]
            dest.write_bytes(("本机选法 " + role).encode())
            local[role] = digest(dest.read_bytes())
        if version == 2:
            value = dict(
                version=2, server_sha256={role: files[role]["sha256"] for role in GUITAR},
                local_sha256=local,
            )
        else:
            value = dict(server=files["guitar_pdf"]["sha256"], local=local["guitar_pdf"])
        marker.write_text(json.dumps(value), encoding="utf-8")
        return marker, local

    def test_v1_old_marker_and_offline_check(self):
        snap, files = make_snapshot(self.remote, 1, legacy_pdf=True)
        self.receive()
        marker, local = self.put_override(files, version=1)
        make_snapshot(self.remote, 1, {"vocal_pdf": 2}, legacy_pdf=True)
        self.receive()
        self.assertTrue(marker.exists())
        self.assertEqual(digest((self.returned / files["guitar_pdf"]["path"]).read_bytes()), local["guitar_pdf"])
        before = self.installed_bytes()
        (self.returned / NEXT).write_bytes(b"invalid pending manifest")
        self.remote.rename(self.base / "离线服务器")
        self.receive("-CompleteOnly")
        after = self.installed_bytes()
        self.assertEqual(after.pop(f"{RETURNED}/{NEXT}"), b"invalid pending manifest")
        self.assertEqual(after, before)
        self.assertNotEqual(snap["files"][1]["sha256"], digest((self.returned / files["vocal_pdf"]["path"]).read_bytes()))

    def test_v2_preserves_trio_until_guitar_pdf_changes(self):
        _, files = make_snapshot(self.remote, 2)
        self.receive()
        marker, local = self.put_override(files)
        for role in ("mix_audio", "vocal_pdf"):
            with self.subTest(role=role):
                snapshot, files = make_snapshot(self.remote, 2, {role: 2})
                self.receive()
                self.assertTrue(marker.exists())
                self.assertEqual(digest((self.returned / files[role]["path"]).read_bytes()), files[role]["sha256"])
                for guitar_role in GUITAR:
                    dest = self.returned / files[guitar_role]["path"]
                    self.assertEqual(digest(dest.read_bytes()), local[guitar_role])
                self.assertEqual((self.returned / "查阅.html").read_text("utf-8"), snapshot["history_html"])
                self.assertEqual((self.returned / "全部乐谱.html").read_text("utf-8"), snapshot["library_html"])
                self.receive("-CompleteOnly")
        for changed in ('guitar_audio', 'guitar_midi'):
            _, files = make_snapshot(self.remote, 2, {changed: 2, 'vocal_pdf': 2})
            self.receive()
            self.receive('-CompleteOnly')
            self.assertEqual(json.loads(marker.read_bytes())['local_sha256'], local)
        for changed in ('guitar_pdf',):
            with self.subTest(changed=changed):
                _, files = make_snapshot(self.remote, 2, {changed: 2})
                self.receive()
                self.assertFalse(marker.exists())
                for guitar_role in GUITAR:
                    self.assertEqual(digest((self.returned / files[guitar_role]["path"]).read_bytes()), files[guitar_role]["sha256"])
                self.receive("-CompleteOnly")
                self.put_override(files)

    def test_v1_legacy_override_migrates_as_complete_v2_triplet(self):
        _, files = make_snapshot(self.remote, 1, legacy_pdf=True)
        self.receive()
        marker, _ = self.put_override(files, version=1)
        _, files = make_snapshot(self.remote, 2)
        self.receive()
        self.assertFalse(marker.exists())
        self.assertFalse((self.returned / marker.parent.relative_to(self.returned) / (LABEL + "_吉他伴奏谱.pdf")).exists())
        for entry in files.values():
            self.assertEqual(digest((self.returned / entry["path"]).read_bytes()), entry["sha256"])
        self.receive("-CompleteOnly")

    def test_receives_actual_catalogue_renderer_output(self):
        renderer_path = ROOT / "程序/desktop/returned_catalogue.py"
        spec = importlib.util.spec_from_file_location("returned_catalogue", renderer_path)
        renderer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(renderer)
        _, files = make_snapshot(self.remote, 2)
        roles = {role: self.remote / entry["path"] for role, entry in files.items()}
        pages = {roles[role]: files[role]["pages"] for role in renderer.PDF_ROLES}
        snapshot = renderer.render_library(self.remote / "乐谱", {LABEL: roles}, reported=pages)
        (self.remote / "全部乐谱.json").write_text(json.dumps(snapshot, ensure_ascii=False), "utf-8")
        self.receive()
        self.receive("-CompleteOnly")
        self.assertEqual((self.workspace / "全部乐谱.html").read_text("utf-8"), snapshot["html"])
        self.assertEqual((self.returned / "全部乐谱.html").read_text("utf-8"), snapshot["library_html"])
        self.assertEqual((self.returned / "查阅.html").read_text("utf-8"), snapshot["history_html"])

    def test_partial_install_rolls_back_files_marker_and_all_metadata(self):
        _, files = make_snapshot(self.remote, 2)
        self.receive()
        self.put_override(files)
        before = self.installed_bytes()
        make_snapshot(self.remote, 2, {"guitar_midi": 2, "mix_audio": 2})
        with lock_file_for_reading(self.workspace / "全部乐谱.html"):
            result = self.receive(success=False)
        self.assertIn("Replace", result.stderr)
        self.assertEqual(self.installed_bytes(), before)
        self.receive("-CompleteOnly")
        self.receive()
        self.assertNotEqual(self.installed_bytes(), before)

    def test_invalid_role_path_or_checksum_does_not_change_installed_files(self):
        make_snapshot(self.remote, 2)
        self.receive()
        before = self.installed_bytes()
        for field, value in (
            ("role", "mix_audio"), ("path", "乐谱/../坏文件.pdf"), ("sha256", "z" * 64),
        ):
            with self.subTest(field=field):
                snapshot, _ = make_snapshot(self.remote, 2)
                snapshot["files"][0][field] = value
                (self.remote / "全部乐谱.json").write_text(json.dumps(snapshot, ensure_ascii=False), "utf-8")
                self.receive(success=False)
                self.assertEqual(self.installed_bytes(), before)

    def test_failed_download_preserves_catalogues_and_missing_installed_file_fails_offline(self):
        _, files = make_snapshot(self.remote, 2)
        self.receive()
        before = self.installed_bytes()
        _, files = make_snapshot(self.remote, 2, {"guitar_audio": 2, "mix_audio": 2})
        (self.remote / files["mix_audio"]["path"]).write_bytes(b"bad download")
        self.receive(success=False)
        self.assertEqual(self.installed_bytes(), before)
        (self.returned / files["guitar_audio"]["path"]).unlink()
        self.receive("-CompleteOnly", success=False)

    def test_changed_remote_manifest_is_refetched_before_replacing_installed_files(self):
        make_snapshot(self.remote, 2)
        replacement = self.base / "服务器新版"
        replacement.mkdir()
        snapshot, _ = make_snapshot(replacement, 2, {"mix_audio": 2})
        copy_line = next(i for i, line in enumerate(RECEIVER.read_text("utf-8").splitlines(), 1)
                         if "[IO.File]::Copy((Join-Path $FromDirectory $remote)" in line)
        command = r"""
        $global:manifestReads = 0
        $null = Set-PSBreakpoint -Script $env:RECEIVER_PATH -Line $env:RECEIVER_COPY_LINE -Action {
            if ($remote -eq '全部乐谱.json') {
                $global:manifestReads++
                if ($global:manifestReads -eq 2) {
                    foreach ($file in Get-ChildItem -File -Recurse -LiteralPath $env:RECEIVER_REPLACEMENT) {
                        $relative = [IO.Path]::GetRelativePath($env:RECEIVER_REPLACEMENT, $file.FullName)
                        [IO.File]::Copy($file.FullName, (Join-Path $env:RECEIVER_REMOTE $relative), $true)
                    }
                }
            }
        }
        & $env:RECEIVER_PATH -Workspace $env:RECEIVER_WORKSPACE -FromDirectory $env:RECEIVER_REMOTE
        """
        result = subprocess.run(
            [str(POWERSHELL), "-NoProfile", "-Command", command],
            env={**os.environ, "RECEIVER_PATH": str(RECEIVER), "RECEIVER_COPY_LINE": str(copy_line),
                 "RECEIVER_REMOTE": str(self.remote), "RECEIVER_WORKSPACE": str(self.workspace),
                 "RECEIVER_REPLACEMENT": str(replacement)},
            capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        self.assertIn("服务器已发布新版本", result.stdout)
        installed = json.loads((self.returned / MANIFEST).read_bytes())
        self.assertEqual(installed, snapshot)
        self.receive("-CompleteOnly")


if __name__ == "__main__":
    unittest.main()
