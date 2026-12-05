"""Relocate and exercise a compiled Clownfish macOS application."""

import os
import plistlib
import subprocess
import sys
import tempfile
from pathlib import Path


def run(*command, **kwargs):
    return subprocess.run(command, check=True, timeout=60, **kwargs)


def main():
    source = Path(sys.argv[1]).resolve()
    with tempfile.TemporaryDirectory(prefix="clownfish-relocated-") as directory:
        outside = Path(directory)
        app = outside / "Clownfish.app"
        run("ditto", str(source), str(app))
        contents = app / "Contents"
        with (contents / "Info.plist").open("rb") as stream:
            info = plistlib.load(stream)
        assert info["CFBundleIdentifier"] == "tech.wispsy.clownfish"
        executable = contents / "MacOS" / info["CFBundleExecutable"]
        assert (
            run("lipo", "-archs", str(executable), text=True, capture_output=True).stdout.strip()
            == "arm64"
        )
        run("codesign", "--verify", "--deep", "--strict", str(app))
        for resource in (
            "Resources/Clownfish.icns",
            "MacOS/tcl-files/init.tcl",
            "MacOS/tk-files/tk.tcl",
            "MacOS/clownfish/clownfish.png",
        ):
            assert (contents / resource).is_file(), resource
        stdout = outside / "ui.log"
        stderr = outside / "ui-errors.log"
        run(
            "open",
            "-n",
            "-W",
            "-g",
            "-j",
            "--stdout",
            str(stdout),
            "--stderr",
            str(stderr),
            str(app),
            "--args",
            "--smoke-test",
            cwd=outside,
        )
        assert "GUI smoke test passed successfully" in stdout.read_text()
        pty = run(
            str(executable),
            "--command",
            'test -t 0 && printf "Clownfish PTY passed\n"',
            cwd=outside,
            env={"PATH": os.defpath, "TERM": "xterm-256color"},
            text=True,
            capture_output=True,
        )
        assert "Clownfish PTY passed" in pty.stdout
    print("Qualified relocated Clownfish app, Tcl/Tk resources, GUI launch and PTY")


if __name__ == "__main__":
    main()
