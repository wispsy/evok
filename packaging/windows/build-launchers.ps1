param([string] $OutputDirectory = 'src/evok/_launchers')

$ErrorActionPreference = 'Stop'
$source = Join-Path $PSScriptRoot 'launcher.c'
$output = (New-Item -ItemType Directory -Force $OutputDirectory).FullName
$vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio/Installer/vswhere.exe'
$installation = & $vswhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
if (-not $installation) { throw 'Visual Studio C++ build tools are required' }
$environment = Join-Path $installation 'VC/Auxiliary/Build/vcvarsall.bat'
$scratch = Join-Path ([System.IO.Path]::GetTempPath()) ([System.Guid]::NewGuid().ToString())
New-Item -ItemType Directory $scratch | Out-Null

try {
    foreach ($arch in @{ amd64 = 'x64'; arm64 = 'x64_arm64' }.GetEnumerator()) {
        foreach ($mode in @('console', 'windows', 'managed')) {
            $executable = Join-Path $output "$($arch.Key)-$mode.exe"
            $define = switch ($mode) {
                'windows' { '/DGUI' }
                'managed' { '/DMANAGED' }
                default { '' }
            }
            $subsystem = if ($mode -eq 'windows') { 'windows' } else { 'console' }
            $command = Join-Path $scratch 'build.cmd'
            @"
@echo off
call "$environment" $($arch.Value) >nul || exit /b 1
cl.exe /nologo /W4 /WX /Od /GS- /Zl /TC $define /Fo"$scratch\launcher.obj" "$source" /link /Brepro /NODEFAULTLIB /ENTRY:launch /SUBSYSTEM:$subsystem /OUT:"$executable" kernel32.lib
"@ | Set-Content -Encoding ascii $command
            & $command
            if ($LASTEXITCODE) { throw "Could not build $($arch.Key) $mode launcher" }
        }
    }
} finally {
    Remove-Item -Recurse -Force $scratch
}
