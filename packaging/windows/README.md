# Windows entry point launchers

The launcher runs the ZIP payload appended to its executable with the virtual
environment’s adjacent `python.exe` or `pythonw.exe`. Console and GUI entry
points use separate Windows subsystems. The launcher uses Win32 directly and
needs no separately installed C runtime.

Run `packaging/windows/build-launchers.ps1` on a Windows x64 machine with the
Visual Studio C++ x64 and ARM64 build tools to regenerate the four binaries in
`src/evok/_launchers/`. The initial binaries came from the
[Windows build for `be09dcc`](https://github.com/wispsy/evok/actions/runs/49318213704).
A release wheel carries these binaries, so installing Evok requires no compiler.
