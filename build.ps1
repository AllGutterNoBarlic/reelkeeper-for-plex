# Builds the app into a folder with its own name. A folder starts far quicker than a single file, which unpacks itself every launch.
param(
    [switch]$Zip,       # also pack it, to give to other people
    [switch]$Public     # use the name and logo in "brand", even if there is a "mybrand"
)
$ErrorActionPreference = 'Stop'
$here = $PSScriptRoot
$brand = if ((Test-Path "$here\mybrand") -and -not $Public) { "$here\mybrand" } else { "$here\brand" }
$name = (Get-Content "$brand\brand.json" -Raw -Encoding UTF8 | ConvertFrom-Json).name
if (-not $name -or $name.IndexOfAny([IO.Path]::GetInvalidFileNameChars()) -ge 0) { throw "'$name' cannot be the name of a folder" }
$out = "$here\$name"
if ((Test-Path $out) -and -not (Test-Path "$out\$name.exe")) { throw "$out is not an earlier build, so it is left alone" }
if (Get-Process $name -ErrorAction SilentlyContinue | Where-Object Path -like "$out\*") { throw "$name is running. Quit it from the tray first" }
$tmp = Join-Path $env:TEMP 'reelkeeper-build'
$py = "$tmp\venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    python -m venv "$tmp\venv"
    & $py -m pip install --quiet --disable-pip-version-check 'pywebview==6.2.1' 'pyinstaller==6.22.3'
    if ($LASTEXITCODE) { throw 'Could not install the build tools' }
}
Push-Location $here
try {
    python -m unittest
    if ($LASTEXITCODE) { throw 'Tests failed, so nothing was built' }
    # Numbered only when the build succeeds: build.txt keeps the last one, such as "Build 01 - 12.21.26-1038PM".
    $last = if ((Test-Path "$here\build.txt") -and (Get-Content "$here\build.txt" -Raw) -match '^Build (\d+)') { [int]$Matches[1] } else { 0 }
    $label = 'Build {0:00} - {1}' -f ($last + 1), (Get-Date).ToString('MM.dd.yy-hmmtt', [Globalization.CultureInfo]::InvariantCulture)
    Set-Content "$tmp\build.txt" $label -Encoding ascii
    & $py -m PyInstaller --noconfirm --log-level ERROR --onedir --windowed --name $name `
        --icon "$brand\app.ico" --add-data "$here\index.html;." --add-data "$tmp\build.txt;." --add-data "$brand;brand" `
        --hidden-import window --hidden-import webview --hidden-import clr --recursive-copy-metadata pywebview `
        --exclude-module tkinter --exclude-module unittest --exclude-module pydoc --exclude-module setuptools `
        --distpath "$tmp\dist" --workpath "$tmp\work" --specpath $tmp app.py
    if ($LASTEXITCODE) { throw 'Build failed' }
    # Windows marks files that come out of a downloaded zip, and .NET then refuses to load them. This setting allows it.
    Set-Content "$tmp\dist\$name\$name.exe.config" -Encoding ascii @'
<?xml version="1.0" encoding="utf-8"?>
<configuration><runtime><loadFromRemoteSources enabled="true"/></runtime></configuration>
'@
    if (Test-Path $out) { Remove-Item $out -Recurse -Force }
    Copy-Item "$tmp\dist\$name" $out -Recurse
    Copy-Item "$tmp\build.txt" "$here\build.txt"
    if ($Zip) { Compress-Archive $out "$out.zip" -Force }
    $label
    '{0:N0} MB  {1}' -f ((Get-ChildItem $out -Recurse -File | Measure-Object Length -Sum).Sum / 1MB), "$out\$name.exe"
} finally { Pop-Location }
