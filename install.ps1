# DevFlow installer (Windows PowerShell).
#   irm https://raw.githubusercontent.com/mathiasmora2232/DevFlow/main/install.ps1 | iex
# Options (env): $env:DEVFLOW_VERSION = "0.5.2" (default: latest) · $env:DEVFLOW_INSTALL_MODE = "pipx" | "venv"
# Installs the wheel published in GitHub Releases after verifying its SHA-256. Never asks for credentials.
$ErrorActionPreference = "Stop"
$Repo = "mathiasmora2232/DevFlow"
$Version = if ($env:DEVFLOW_VERSION) { $env:DEVFLOW_VERSION } else { "latest" }
$Mode = if ($env:DEVFLOW_INSTALL_MODE) { $env:DEVFLOW_INSTALL_MODE } else { "auto" }
$HomeDir = if ($env:DEVFLOW_HOME) { $env:DEVFLOW_HOME } else { Join-Path $HOME ".devflow" }
$Headers = @{ "User-Agent" = "devflow-installer" }

function Find-Python {
  foreach ($cmd in @(@("py", "-3"), @("python"), @("python3"))) {
    $exe = Get-Command $cmd[0] -ErrorAction SilentlyContinue
    if (-not $exe) { continue }
    $probe = @($cmd | Select-Object -Skip 1) + @("-c", "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)")
    & $cmd[0] @probe 2>$null
    if ($LASTEXITCODE -eq 0) { return ,$cmd }
  }
  throw "DevFlow necesita Python 3.10 o superior (https://www.python.org/downloads/)."
}

$Py = Find-Python
$PyExe = $Py[0]; $PyArgs = @($Py | Select-Object -Skip 1)

$Api = if ($Version -eq "latest") { "https://api.github.com/repos/$Repo/releases/latest" } else { "https://api.github.com/repos/$Repo/releases/tags/v$($Version.TrimStart('v'))" }
$Release = Invoke-RestMethod -Uri $Api -Headers $Headers
$Wheel = $Release.assets | Where-Object { $_.name -like "*.whl" } | Select-Object -First 1
$Sums = $Release.assets | Where-Object { $_.name -eq "SHA256SUMS" } | Select-Object -First 1
if (-not $Wheel) { throw "La release $($Release.tag_name) no tiene wheel publicado." }
if (-not $Sums) { throw "La release no publica SHA256SUMS; no instalo un paquete sin verificar." }
Write-Host "devflow-install: instalando DevFlow $($Release.tag_name)"

$Tmp = Join-Path ([System.IO.Path]::GetTempPath()) ("devflow-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $Tmp | Out-Null
try {
  $WheelPath = Join-Path $Tmp $Wheel.name
  Invoke-WebRequest -Uri $Wheel.browser_download_url -OutFile $WheelPath -Headers $Headers -UseBasicParsing
  $SumsText = (Invoke-WebRequest -Uri $Sums.browser_download_url -Headers $Headers -UseBasicParsing).Content
  if ($SumsText -is [byte[]]) { $SumsText = [System.Text.Encoding]::UTF8.GetString($SumsText) }
  $Line = ($SumsText -split "`n") | Where-Object { $_ -match ("\s" + [regex]::Escape($Wheel.name) + "\s*$") } | Select-Object -First 1
  if (-not $Line) { throw "SHA256SUMS no lista $($Wheel.name)" }
  $Expected = ($Line -split "\s+")[0].ToLower()
  $Actual = (Get-FileHash -Algorithm SHA256 -Path $WheelPath).Hash.ToLower()
  if ($Expected -ne $Actual) { throw "Checksum incorrecto para $($Wheel.name)" }
  Write-Host "devflow-install: checksum SHA-256 verificado"

  if ($Mode -eq "auto") { $Mode = if (Get-Command pipx -ErrorAction SilentlyContinue) { "pipx" } else { "venv" } }
  if ($Mode -eq "pipx") {
    pipx install --force $WheelPath
  } else {
    $Venv = Join-Path $HomeDir "venv"
    & $PyExe @PyArgs -m venv $Venv
    $VPy = Join-Path $Venv "Scripts\python.exe"
    & $VPy -m pip install --quiet --upgrade pip
    & $VPy -m pip install --quiet --force-reinstall $WheelPath
    $Scripts = Join-Path $Venv "Scripts"
    $UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
    if (-not ($UserPath -split ";" | Where-Object { $_ -eq $Scripts })) {
      [Environment]::SetEnvironmentVariable("Path", "$UserPath;$Scripts", "User")
      $env:Path = "$env:Path;$Scripts"
      Write-Host "devflow-install: agregado $Scripts a tu PATH de usuario (abre una terminal nueva)"
    }
  }
  devflow --version
  Write-Host "devflow-install: listo. Siguiente: devflow stellar-login · devflow agentes add claude_code · devflow skills instalar"
} finally {
  Remove-Item -Recurse -Force $Tmp -ErrorAction SilentlyContinue
}
