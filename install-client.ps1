# Windows PowerShell 5.1+ or PowerShell 7. The client has its own venv and launcher.
& {
    $ErrorActionPreference = 'Stop'
    if ($env:OS -ne 'Windows_NT' -or -not $env:LOCALAPPDATA) {
        throw 'On macOS or Linux use install-client.sh in Bash or Zsh.'
    }
    $root = Join-Path $env:LOCALAPPDATA 'qmt-rpyc-client'
    $venv = Join-Path $root 'venv'
    $python = Join-Path $venv 'Scripts\python.exe'
    $bin = Join-Path $root 'bin'

    function Invoke-QmtClientPython([string[]] $arguments) {
        & $python -I -m @arguments
        if ($LASTEXITCODE -ne 0) {
            throw "Client installation failed (exit $LASTEXITCODE). See the error above."
        }
    }

    function Get-QmtClientPath([string] $existing) {
        if (-not $existing) { return $bin }
        $entries = @($existing -split ';' | Where-Object {
            [Environment]::ExpandEnvironmentVariables($_.Trim().Trim('"')).TrimEnd('\') -ne $bin
        })
        return (@($bin) + $entries) -join ';'
    }

    if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
        $runtime = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue
        $flags = @('-3')
        if (-not $runtime) {
            $runtime = Get-Command python.exe -CommandType Application -ErrorAction SilentlyContinue
            $flags = @()
        }
        if (-not $runtime) { throw 'Install Python 3.9 or later first.' }
        & $runtime.Source @flags -I -c 'import sys; sys.exit(sys.version_info < (3, 9))'
        if ($LASTEXITCODE -ne 0) { throw 'Install Python 3.9 or later first.' }
        & $runtime.Source @flags -I -m venv $venv
        if ($LASTEXITCODE -ne 0) { throw "Unable to create the client environment in $venv" }
    }
    if (-not (Test-Path -LiteralPath (Join-Path $venv 'pyvenv.cfg') -PathType Leaf)) {
        throw "Expected a dedicated client environment in $venv"
    }

    $savedPipConfig = $env:PIP_CONFIG_FILE
    try {
        $env:PIP_CONFIG_FILE = 'nul'
        if (Test-Path -LiteralPath (Join-Path $venv 'Scripts\qmt-rpyc-client.exe') -PathType Leaf) {
            Invoke-QmtClientPython @('qmt_rpyc.cli.client', 'update')
        } else {
            Write-Host 'Installing the qmt-rpyc client from PyPI (network timeout: 120 s) ...'
            Invoke-QmtClientPython @('pip', '--isolated', '--require-virtualenv', '--disable-pip-version-check',
                '--no-input', '--timeout', '120', 'install', '--quiet', '--no-warn-script-location', '--only-binary=:all:',
                '--index-url', 'https://pypi.org/simple', 'qmt-rpyc')
        }
        Invoke-QmtClientPython @('pip', '--isolated', '--disable-pip-version-check', 'check')
        Invoke-QmtClientPython @('qmt_rpyc.cli.client', '--version')
    } finally {
        $env:PIP_CONFIG_FILE = $savedPipConfig
    }

    # A module invocation keeps the pip-generated executable free during client updates.
    New-Item -ItemType Directory -Path $bin -Force | Out-Null
    $launcher = Join-Path $bin 'qmt-rpyc-client.cmd'
    $lines = @('@echo off', '"%~dp0..\venv\Scripts\python.exe" -I -m qmt_rpyc.cli.client %*', 'exit /b %errorlevel%')
    Set-Content -LiteralPath $launcher -Value $lines -Encoding Ascii

    # Preserve unexpanded user variables and the existing registry type.
    $key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey('Environment')
    try {
        $raw = $key.GetValue('Path', $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
        $updated = Get-QmtClientPath $raw
        if ($updated -ne $raw) {
            $kind = [Microsoft.Win32.RegistryValueKind]::ExpandString
            if ($null -ne $raw) { $kind = $key.GetValueKind('Path') }
            $key.SetValue('Path', $updated, $kind)
            & $python -I -c "import ctypes, sys; sys.exit(0 if ctypes.windll.user32.SendMessageTimeoutW(65535, 26, 0, 'Environment', 2, 1000, None) else 1)"
            if ($LASTEXITCODE -ne 0) {
                Write-Warning 'Sign out and back in to refresh PATH in other applications.'
            }
        }
    } finally {
        $key.Dispose()
    }
    $env:Path = Get-QmtClientPath $env:Path
    # init writes the selected profile. Existing users only need a read-only check.
    $profileExists = & $python -I -c 'from qmt_rpyc.config import client_config_path; print(client_config_path().is_file())'
    if ($LASTEXITCODE -ne 0) { throw 'Unable to locate client configuration.' }
    if ($profileExists -eq 'True' -or $env:QMT_RPYC_HOST) {
        Write-Host 'Existing settings preserved. Run qmt-rpyc-client check or qmt-rpyc-client check --profile NAME.'
    } else {
        Write-Host 'Ready. For a first connection, run qmt-rpyc-client init.'
    }
}
