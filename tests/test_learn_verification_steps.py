from pathlib import Path
import subprocess
import sys
import tarfile

WEB = Path(__file__).resolve().parents[1] / "web"


def test_learn_distinguishes_download_check_and_bitcoin():
    page = (WEB / "learn.html").read_text()
    assert "python3 verify.py receipt.json --file my-original-file.jpg" in page
    assert "./verify.sh" not in page
    assert "does not check Bitcoin" in page
    assert "ots verify -f my-original-file.jpg btc.ots" in page
    assert "independently validated Bitcoin chain data" in page
    assert "Pending proofs may never upgrade" in page
    assert "every receipt we ever issued" not in page
    assert "proof files for the calendars that accepted the submission" in page
    level2 = page.split("<!-- LEVEL 2 -->")[1].split("<!-- LEVEL 3 -->")[0]
    assert "earliest Bitcoin block:" not in level2


def test_downloaded_kit_has_working_local_check(tmp_path):
    archive = WEB / "verify/orphograph-verify-0.1.tar.gz"
    needed = ["verify.py", "examples/sample/receipt.json", "examples/sample/sample.txt"]
    with tarfile.open(archive) as tar:
        names = needed + [n for n in tar.getnames() if n.startswith("examples/sample/") and n.endswith(".ots")]
        assert len(names) > len(needed)
        for name in names:
            dest = tmp_path / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(name) as member:
                dest.write_bytes(member.read())
    cmd = [sys.executable, "verify.py", "examples/sample/receipt.json", "--file", "examples/sample/sample.txt"]
    good = subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True, check=True)
    assert "STRUCTURE OK" in good.stdout and "did NOT check Bitcoin" in good.stdout
    original = tmp_path / "examples/sample/sample.txt"
    original.write_bytes(original.read_bytes()+b"\x00")
    changed = subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True)
    assert changed.returncode == 3 and "file matches:   NO" in changed.stdout
