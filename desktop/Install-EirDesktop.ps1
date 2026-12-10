[CmdletBinding()]
param([switch]$BuildOnly)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$launcherDir = Join-Path $PSScriptRoot 'bin'
$buildDir = Join-Path $PSScriptRoot '.build'
$launcher = Join-Path $launcherDir 'Eir.exe'
$python = Join-Path $projectRoot 'venv\Scripts\python.exe'
$compiler = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'

if ($env:PROCESSOR_ARCHITECTURE -ne 'AMD64' -or !(Test-Path -LiteralPath $compiler -PathType Leaf)) {
    throw 'Open 64-bit PowerShell on x64 Windows with .NET Framework installed.'
}
if (!(Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Set up Eir and install requirements-ui.txt in its venv before building the desktop launcher.'
}

$null = New-Item -ItemType Directory -Path $buildDir, $launcherDir -Force
$sdkVersion = '1.0.4370.26'
$sdkHash = '1C0DACAC84B70109B3FD42F90C53A0BA942ABC3A87590D7A4E0CCD86E4A06CF4'
$packageName = "microsoft.web.webview2.$sdkVersion.nupkg"
$package = Join-Path $buildDir $packageName
if (!(Test-Path -LiteralPath $package -PathType Leaf)) {
    $download = "$package.download"
    $sdkUri = "https://api.nuget.org/v3-flatcontainer/microsoft.web.webview2/$sdkVersion/$packageName"
    Invoke-WebRequest -UseBasicParsing -Uri $sdkUri -OutFile $download
    if ((Get-FileHash -LiteralPath $download -Algorithm SHA256).Hash -ne $sdkHash) {
        throw 'The downloaded WebView2 SDK failed its checksum check.'
    }
    Move-Item -LiteralPath $download -Destination $package
}
if ((Get-FileHash -LiteralPath $package -Algorithm SHA256).Hash -ne $sdkHash) {
    throw "The cached WebView2 SDK failed its checksum check. Remove $package and rerun the installer."
}

Add-Type -AssemblyName System.IO.Compression.FileSystem
$sdkFiles = @(
    'lib/net462/Microsoft.Web.WebView2.Core.dll'
    'lib/net462/Microsoft.Web.WebView2.WinForms.dll'
    'runtimes/win-x64/native/WebView2Loader.dll'
)
$archive = [IO.Compression.ZipFile]::OpenRead($package)
try {
    foreach ($member in $sdkFiles) {
        $entry = $archive.GetEntry($member)
        if ($null -eq $entry) { throw "The WebView2 SDK is missing $member." }
        $target = Join-Path $buildDir $entry.Name
        [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $target, $true)
    }
} finally {
    $archive.Dispose()
}

$sources = 'EirDesktop.cs', 'EirBackend.cs' | ForEach-Object { Join-Path $PSScriptRoot $_ }
$core = Join-Path $buildDir 'Microsoft.Web.WebView2.Core.dll'
$winForms = Join-Path $buildDir 'Microsoft.Web.WebView2.WinForms.dll'
$stagedLauncher = Join-Path $buildDir 'Eir.exe'
& $compiler /nologo /target:winexe /platform:x64 /langversion:5 /optimize+ /warnaserror+ `
    "/reference:$core" "/reference:$winForms" "/out:$stagedLauncher" @sources
if ($LASTEXITCODE -ne 0) { throw "Eir desktop compilation failed (exit $LASTEXITCODE)." }

foreach ($file in @($core, $winForms, (Join-Path $buildDir 'WebView2Loader.dll'), $stagedLauncher)) {
    Copy-Item -LiteralPath $file -Destination $launcherDir -Force
}
Write-Output "Built $launcher"

if (!$BuildOnly) {
    $programs = [Environment]::GetFolderPath('Programs')
    if (!$programs) { throw 'Windows did not return a Start menu Programs folder for this user.' }
    $shortcutPath = Join-Path $programs 'Eir.lnk'
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($shortcutPath)
    if ((Test-Path -LiteralPath $shortcutPath) -and $shortcut.TargetPath -ne $launcher) {
        throw "A different Eir shortcut already exists at $shortcutPath. The new launcher is available at $launcher."
    }
    $shortcut.TargetPath = $launcher
    $shortcut.WorkingDirectory = $projectRoot
    $shortcut.Description = 'Eir training review and PowerPoint generation'
    $shortcut.Save()
    Write-Output "Start menu shortcut created at $shortcutPath"
}
