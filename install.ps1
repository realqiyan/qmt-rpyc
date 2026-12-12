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

    function Get-QmtDownload([string] $uri, [string] $destination) {
        $ProgressPreference = 'SilentlyContinue'
        Write-Host "Downloading $(Split-Path -Leaf $destination) from $([uri]::new($uri).Host) (timeout: $downloadTimeoutSeconds s) ..."
        $options = @{ UseBasicParsing = $true; Uri = $uri; OutFile = $destination; TimeoutSec = $downloadTimeoutSeconds }
        if ((Get-Command Invoke-WebRequest).Parameters.ContainsKey('OperationTimeoutSeconds')) {
            $options.OperationTimeoutSeconds = $downloadTimeoutSeconds
        }
        try {
            Invoke-WebRequest @options
        } catch {
            throw "Download failed for $uri. $($_.Exception.Message)"
        }
    }

    function Get-QmtServerWheel([string] $directory) {
        $metadata = Join-Path $directory 'qmt-rpyc.json'
        Get-QmtDownload 'https://pypi.org/pypi/qmt-rpyc/json' $metadata
        $release = Get-Content -LiteralPath $metadata -Raw -Encoding UTF8 | ConvertFrom-Json
        $version = $release.info.version
        if ($release.info.name -ne 'qmt-rpyc' -or $version -notmatch '^[0-9]+\.[0-9]+\.[0-9]+$' -or
            [version]$version -lt [version]'0.10.7') {
            throw 'Expected a stable qmt-rpyc release with managed installation support from PyPI.'
        }
        $filename = "qmt_rpyc-$version-py3-none-any.whl"
        $wheels = @($release.urls | Where-Object { $_.filename -ceq $filename -and -not $_.yanked })
        if ($wheels.Count -ne 1 -or $wheels[0].url -notmatch '^https://files\.pythonhosted\.org/packages/' -or
            $wheels[0].digests.sha256 -notmatch '^[a-f0-9]{64}$') {
            throw 'Expected one official qmt-rpyc wheel with a SHA256 digest from PyPI.'
        }
        $wheel = Join-Path $directory $filename
        Get-QmtDownload $wheels[0].url $wheel
        if ((Get-FileHash -LiteralPath $wheel -Algorithm SHA256).Hash -ne $wheels[0].digests.sha256) {
            throw 'PyPI wheel checksum mismatch. Installation cancelled.'
        }
        return @{ Path = $wheel; Version = $version }
    }

    function New-QmtManager {
        if (Test-Path -LiteralPath $manager -PathType Leaf) { return }
        Write-Host 'Creating the independent manager with 64-bit Python ...'
        foreach ($name in @('py.exe', 'python.exe')) {
            $runtime = Get-Command $name -CommandType Application -ErrorAction SilentlyContinue
            if (-not $runtime) { continue }
            $flags = @()
            if ($name -eq 'py.exe') { $flags = @('-3') }
            & $runtime.Source @flags -I -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) and sys.maxsize > 2**32 else 1)'
            if ($LASTEXITCODE -ne 0) { continue }
            Invoke-QmtSetupCommand $runtime.Source ($flags + @('-I', '-m', 'venv', (Join-Path $root 'manager')))
            return
        }
        throw 'Install 64-bit Python 3.9 or later with venv and pip first.'
    }

    function Install-QmtRelease([string[]] $installerArgs) {
        $temp = Join-Path ([IO.Path]::GetTempPath()) ('qmt-rpyc-' + [guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $temp | Out-Null
        $savedPipConfig = $env:PIP_CONFIG_FILE
        try {
            $package = Get-QmtServerWheel $temp
            New-QmtManager
            & $manager -I -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) and sys.maxsize > 2**32 and sys.prefix != sys.base_prefix else 1)'
            if ($LASTEXITCODE -ne 0) { throw 'The manager requires a 64-bit Python 3.9+ virtual environment.' }
            $env:PIP_CONFIG_FILE = 'nul'
            $pip = @('-I', '-m', 'pip', '--isolated', '--require-virtualenv', '--disable-pip-version-check', '--no-input')
            Write-Host "Installing qmt-rpyc $($package.Version) and manager dependencies from PyPI ..."
            Invoke-QmtSetupCommand $manager ($pip + @('--timeout', "$downloadTimeoutSeconds", '--retries', '1', 'install',
                '--force-reinstall', '--only-binary=:all:', '--index-url', 'https://pypi.org/simple',
                ($package.Path + '[server]')))
            Invoke-QmtSetupCommand $manager ($pip + @('check'))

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
