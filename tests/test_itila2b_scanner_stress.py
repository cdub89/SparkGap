"""itila2b scanner under ThreadSanitizer: the per-bin DSP runs without the scanner lock while a decode
thread, getters and setters run (tests/itila2b_scanner_stress.c, 5 s here; give the binary a longer
time by hand).  No data race is reported."""
import platform
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "tests" / "itila2b_scanner_stress.c"
SECONDS = 5


def test_no_data_race_between_feed_decode_getters_and_setters(tmp_path: Path) -> None:
    gcc, setarch = shutil.which("gcc"), shutil.which("setarch")
    if not gcc or not setarch:
        pytest.skip("gcc or setarch not found")
    out = tmp_path / "stress"
    built = subprocess.run([gcc, "-std=gnu11", "-fsanitize=thread", "-O1", "-g", "-pthread", f"-I{REPO}",
                            "-o", str(out), str(SRC), "-lm"], capture_output=True, text=True, check=False)
    if built.returncode:
        pytest.skip(f"no ThreadSanitizer build: {built.stderr[-300:]}")
    # TSan needs the address space laid out without randomisation on newer kernels
    run = subprocess.run([setarch, platform.machine(), "-R", str(out), str(SECONDS)], capture_output=True,
                         text=True, timeout=SECONDS + 120, check=False)
    assert "ThreadSanitizer" not in run.stderr, run.stderr[-4000:]
    assert run.returncode == 0, run.stderr[-2000:]
    assert "decoded 1" in run.stdout, run.stdout
