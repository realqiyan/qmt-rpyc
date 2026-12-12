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
    $downloadTimeoutSeconds = 120
    $downloadProgressSeconds = 10
    $index = 'https://pypi.org/simple'
    $minimumVersion = '0.10.7'
    $pip = @('-I', '-u', '-m', 'pip', '--isolated', '--disable-pip-version-check', '--no-input',
             '--timeout', "$downloadTimeoutSeconds")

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

    function Find-QmtPython {
        if (Test-Path -LiteralPath $manager -PathType Leaf) { return $manager }
        foreach ($name in @('py.exe', 'python.exe')) {
            $runtime = Get-Command $name -CommandType Application -ErrorAction SilentlyContinue
            if (-not $runtime) { continue }
            $flags = @()
            if ($name -eq 'py.exe') { $flags = @('-3') }
            # Launch Python directly so a timeout stops pip, not just py.exe.
            $probe = 'import json, sys; print(json.dumps(sys.executable if sys.version_info >= (3, 9) and sys.maxsize > 2**32 else None))'
            $result = & $runtime.Source @flags -I -c $probe
            if ($LASTEXITCODE -eq 0 -and $result) {
                $python = $result | ConvertFrom-Json
                if ($python) { return $python }
            }
        }
        throw 'Install 64-bit Python 3.9 or later with venv and pip first.'
    }

    function Invoke-QmtPipDownload([string] $python, [string] $directory) {
        # Match update: pip selects the stable wheel and checks the PyPI index hash.
        $options = $pip + @('download', '--no-deps', '--only-binary=:all:', '--index-url', $index,
                            '--dest', '.', "qmt-rpyc>=$minimumVersion")
        $start = [Diagnostics.ProcessStartInfo]::new()
        $start.FileName = $python
        $start.UseShellExecute = $false
        $start.WorkingDirectory = $directory
        $start.Arguments = $options -join ' '
        $start.EnvironmentVariables['TEMP'] = $directory
        $start.EnvironmentVariables['TMP'] = $directory

        # pip --timeout limits socket inactivity. Also bound the entire download, including retries.
        Write-Host "Downloading qmt-rpyc from PyPI with pip (timeout: $downloadTimeoutSeconds s) ..."
        $timer = [Diagnostics.Stopwatch]::StartNew()
        $process = [Diagnostics.Process]::Start($start)
        try {
            while ($true) {
                $remaining = $downloadTimeoutSeconds * 1000 - $timer.ElapsedMilliseconds
                if ($remaining -le 0) {
                    throw "pip download timed out after $downloadTimeoutSeconds s. Check access to pypi.org and files.pythonhosted.org."
                }
                $wait = [Math]::Min($remaining, $downloadProgressSeconds * 1000)
                if ($process.WaitForExit([int]$wait)) { break }
                if ($wait -lt $remaining) {
                    Write-Host "Waiting for pip download ($([int]$timer.Elapsed.TotalSeconds)/$downloadTimeoutSeconds s) ..."
                }
            }
            if ($process.ExitCode -ne 0) {
                throw "pip download failed (exit $($process.ExitCode)). See the pip error above."
            }
        } finally {
            if (-not $process.HasExited) {
                $process.Kill()
                $process.WaitForExit()
            }
            $process.Dispose()
        }
    }

    function Get-QmtServerWheel([string] $directory) {
        $wheels = @(Get-ChildItem -LiteralPath $directory -File -Filter '*.whl')
        if ($wheels.Count -ne 1 -or $wheels[0].Name -cnotmatch '^qmt_rpyc-([0-9]+\.[0-9]+\.[0-9]+)-py3-none-any\.whl$' -or
            [version]$Matches[1] -lt [version]$minimumVersion) {
            throw "Expected one stable qmt-rpyc wheel (version $minimumVersion or later) from PyPI."
        }
        return @{ Path = $wheels[0].FullName; Version = $Matches[1] }
    }

    function Install-QmtRelease([string[]] $installerArgs) {
        $temp = Join-Path ([IO.Path]::GetTempPath()) ('qmt-rpyc-' + [guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $temp | Out-Null
        $savedPipConfig = $env:PIP_CONFIG_FILE
        try {
            $python = Find-QmtPython
            $env:PIP_CONFIG_FILE = 'nul'
            Invoke-QmtPipDownload $python $temp
            $package = Get-QmtServerWheel $temp
            if (-not (Test-Path -LiteralPath $manager -PathType Leaf)) {
                Write-Host 'Creating the independent manager with 64-bit Python ...'
                Invoke-QmtSetupCommand $python @('-I', '-m', 'venv', (Join-Path $root 'manager'))
            }
            & $manager -I -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) and sys.maxsize > 2**32 and sys.prefix != sys.base_prefix else 1)'
            if ($LASTEXITCODE -ne 0) { throw 'The manager requires a 64-bit Python 3.9+ virtual environment.' }
            $managerPip = $pip + @('--require-virtualenv')
            Write-Host "Installing qmt-rpyc $($package.Version) and manager dependencies from PyPI ..."
            Invoke-QmtSetupCommand $manager ($managerPip + @('--retries', '1', 'install',
                '--force-reinstall', '--only-binary=:all:', '--index-url', $index,
                ($package.Path + '[server]')))
            Invoke-QmtSetupCommand $manager ($managerPip + @('check'))

            # Use the same verified wheel for the manager and service. Only the
            # deployment module owns draining, configuration and release selection.
            $deploy = @('-I', '-m', 'qmt_rpyc.cli.deployment')
            if ($installerArgs -contains '--repair-manager') {
                Invoke-QmtSetupCommand $manager ($deploy + $installerArgs)
                return
            }
            Write-Host "Preparing and verifying the service environment for $($package.Version) ..."
            Invoke-QmtSetupCommand $manager ($deploy + @('--wheel', $package.Path, '--version', $package.Version) + $installerArgs)
            if ($installerArgs.Count -eq 0 -and -not (Test-Path -LiteralPath (Join-Path $root 'config.env'))) {
                # Do not pick up an unrelated .env from the caller's directory.
                Push-Location -LiteralPath $temp
                try {
                    Invoke-QmtSetupCommand $server @('init')
                } finally {
                    Pop-Location
                }
            }
        } finally {
            $env:PIP_CONFIG_FILE = $savedPipConfig
            Remove-Item -LiteralPath $temp -Recurse -Force
        }
    }

    if (Test-Path -LiteralPath $manifest -PathType Leaf) {
        if (-not (Test-Path -LiteralPath $server -PathType Leaf) -or
            -not (Test-Path -LiteralPath $manager -PathType Leaf)) {
            Write-Host 'Restoring the managed launcher ...'
            Install-QmtRelease @('--repair-manager')
        }
        Write-Host 'Checking for service updates on PyPI ...'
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
