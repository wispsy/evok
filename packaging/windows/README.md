# Windows entry point launchers

The launcher runs the ZIP payload appended to its executable with the virtual
environment’s adjacent `python.exe` or `pythonw.exe`. Console and GUI entry
points use separate Windows subsystems. The launcher uses Win32 directly and
needs no separately installed C runtime.

Run `packaging/windows/build-launchers.ps1` on a Windows x64 machine with the
Visual Studio C++ x64 and ARM64 build tools to regenerate the launchers in
`src/evok/_launchers/`. The initial binaries came from the
[Windows build for `be09dcc`](https://github.com/wispsy/evok/actions/runs/49318213704).
A release wheel carries these binaries, so installing Evok requires no compiler.

## Managed tool launchers

The managed console launcher runs the Python ZIP payload using the interpreter
path stored as UTF-16LE in the ZIP comment, followed by a four-byte little-endian
length. It passes the original Windows argument tail to Python.
