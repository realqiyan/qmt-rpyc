# Windows PowerShell 5.1+ or PowerShell 7. Keep everything except PATH local to this call.
& {
    $ErrorActionPreference = 'Stop'
    if ($env:OS -ne 'Windows_NT' -or -not $env:LOCALAPPDATA) {
        throw 'Run this command in PowerShell on the Windows machine that runs QMT.'
    }

    $root = Join-Path $env:LOCALAPPDATA 'qmt-rpyc'
    $bin = Join-Path $root 'bin'
    $server = Join-Path $bin 'qmt-rpyc-server.cmd'
    $manager = Join-Path $root 'manager\Scripts\python.exe'
    $manifest = Join-Path $root 'installation.json'

    function Invoke-QmtSetupCommand([string] $program, [string[]] $arguments) {
        & $program @arguments
        if ($LASTEXITCODE -ne 0) {
            throw "qmt-rpyc setup failed (exit $LASTEXITCODE). See the error above."
        }
    }

    function Find-QmtLegacyServer {
        $oldVenv = Join-Path $root 'venv\Scripts\qmt-rpyc-server.exe'
        if (Test-Path -LiteralPath $oldVenv -PathType Leaf) {
            return $oldVenv
        }
        $command = Get-Command -Name 'qmt-rpyc-server.exe' -CommandType Application -ErrorAction SilentlyContinue
        if ($command) {
            return $command.Source
        }
        # Python's per-user installer can leave Scripts off PATH.
        $pattern = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python*\Scripts\qmt-rpyc-server.exe'
        $found = @(Get-Item -Path $pattern -ErrorAction SilentlyContinue)
        if ($found.Count -eq 1) {
            return $found[0].FullName
        }
        if ($found.Count -gt 1) {
            Write-Host 'Select the installation that runs your service:'
            for ($i = 0; $i -lt $found.Count; $i++) {
                Write-Host "[$($i + 1)] $($found[$i].FullName)"
            }
            $choice = Read-Host 'Number'
            if ($choice -notmatch '^[1-9][0-9]*$' -or [int]$choice -gt $found.Count) {
                throw 'No installation selected.'
            }
            return $found[[int]$choice - 1].FullName
        }
    }

    function Get-QmtLauncherPath([string] $existing) {
        # The server bundle also has a client launcher. Prefer a standalone
        # client so its update command cannot switch or stop the server.
        $front = @($bin)
        $clientBin = Join-Path $env:LOCALAPPDATA 'qmt-rpyc-client\bin'
        if (Test-Path -LiteralPath (Join-Path $clientBin 'qmt-rpyc-client.cmd') -PathType Leaf) {
            $front = @($clientBin, $bin)
        }
        if (-not $existing) { return $front -join ';' }
        $entries = @($existing -split ';' | Where-Object {
            [Environment]::ExpandEnvironmentVariables($_.Trim().Trim('"')).TrimEnd('\') -notin $front
        })
        return ($front + $entries) -join ';'
    }

    function Register-QmtLauncher {
        # Keep raw environment references, registry value type and unrelated entries intact.
        $key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey('Environment')
        try {
            $raw = $key.GetValue('Path', $null, [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
            $updated = Get-QmtLauncherPath $raw
            if ($updated -ne $raw) {
                $kind = [Microsoft.Win32.RegistryValueKind]::ExpandString
                if ($null -ne $raw) { $kind = $key.GetValueKind('Path') }
                $key.SetValue('Path', $updated, $kind)
                # Notify Explorer of the user environment change (WM_SETTINGCHANGE).
                & $manager -I -c "import ctypes, sys; sys.exit(0 if ctypes.windll.user32.SendMessageTimeoutW(65535, 26, 0, 'Environment', 2, 1000, None) else 1)"
                if ($LASTEXITCODE -ne 0) {
                    Write-Warning 'Sign out and back in to refresh PATH in other applications.'
                }
            }
        } finally {
            $key.Dispose()
        }
        $env:Path = Get-QmtLauncherPath $env:Path
    }

    function Install-QmtRelease([string[]] $installerArgs) {
        $releases = 'https://github.com/realqiyan/qmt-rpyc/releases'
        $temp = Join-Path ([IO.Path]::GetTempPath()) ('qmt-rpyc-' + [guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $temp | Out-Null
        try {
            $checksums = Join-Path $temp 'SHA256SUMS'
            Invoke-WebRequest -UseBasicParsing -Uri "$releases/latest/download/SHA256SUMS" -OutFile $checksums
            $pattern = '^([a-fA-F0-9]{64})\s+release/(qmt-rpyc-(v[0-9]+\.[0-9]+\.[0-9]+)-windows\.zip)$'
            $lines = @(Get-Content -LiteralPath $checksums | Where-Object { $_ -match $pattern })
            if ($lines.Count -ne 1 -or $lines[0] -notmatch $pattern) {
                throw 'Expected one stable Windows ZIP in the release checksums.'
            }
            $expected = $Matches[1]
            $filename = $Matches[2]
            $tag = $Matches[3]
            $archive = Join-Path $temp $filename
            Write-Host "Downloading qmt-rpyc $tag ..."
            Invoke-WebRequest -UseBasicParsing -Uri "$releases/download/$tag/$filename" -OutFile $archive
            if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $expected) {
                throw 'Windows ZIP checksum mismatch. Installation cancelled.'
            }
            Expand-Archive -LiteralPath $archive -DestinationPath $temp
            $bundle = Join-Path $temp 'qmt-rpyc-windows'
            Push-Location -LiteralPath $bundle
            try {
                Invoke-QmtSetupCommand (Join-Path $bundle 'install-server.bat') $installerArgs
            } finally {
                Pop-Location
            }
        } finally {
            Remove-Item -LiteralPath $temp -Recurse -Force
        }
    }

    if (Test-Path -LiteralPath $manifest -PathType Leaf) {
        if (-not (Test-Path -LiteralPath $server -PathType Leaf) -or
            -not (Test-Path -LiteralPath $manager -PathType Leaf)) {
            Write-Host 'Restoring the managed launcher ...'
            Install-QmtRelease @('--repair-manager')
        }
        Invoke-QmtSetupCommand $server @('update')
    } else {
        $legacy = Find-QmtLegacyServer
        if ($legacy) {
            Write-Host "Migrating $legacy ..."
            Install-QmtRelease @('--migrate', $legacy)
        } else {
            Write-Host 'Installing qmt-rpyc for the current user ...'
            Install-QmtRelease @()
        }
    }

    Invoke-QmtSetupCommand $server @('--version')
    Invoke-QmtSetupCommand $server @('config-path')
    Register-QmtLauncher
    Write-Host 'PATH configured. Run qmt-rpyc-server status to check the service.'
    Write-Host 'If stopped, check the BigQMT strategy, then run qmt-rpyc-server start.'
}
