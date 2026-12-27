param(
    [switch]$Open,
    [ValidateSet("cockpit", "orbit", "widget")]
    [string]$Target = "orbit",
    [switch]$Lan,
    [switch]$ReadOnlyLan,
    [switch]$Demo,
    [ValidateRange(1, 65535)]
    [int]$Port = 8765
)

$ErrorActionPreference = "Stop"
$env:PYTHONUTF8 = "1"
$Root = Split-Path -Parent $PSScriptRoot

function Resolve-TriBodyPython {
    $Candidates = @(
        $env:TRIBODY_PYTHON
        (Join-Path $env:USERPROFILE "miniconda3\python.exe")
        "py"
        "python"
        "python3"
    )
    foreach ($Candidate in $Candidates) {
        if (-not $Candidate) { continue }
        $Commands = Get-Command -Name $Candidate -CommandType Application -All -ErrorAction SilentlyContinue
        foreach ($Command in $Commands) {
            $Exe = $Command.Source
            if ($Exe -match '[\\/]WindowsApps[\\/]') { continue }
            $Prefix = @()
            if ($Command.Name -eq "py.exe") { $Prefix = @("-3") }
            try {
                # Resolve py.exe to its interpreter so cleanup owns the actual Python process.
                $Resolved = & $Exe @Prefix -c "import sys; print(sys.executable if sys.version_info >= (3,10) else '')" 2>$null
                if ($LASTEXITCODE -eq 0 -and $Resolved -and $Resolved -notmatch '[\\/]WindowsApps[\\/]' -and
                    (Test-Path -LiteralPath $Resolved -PathType Leaf)) {
                    return $Resolved
                }
            } catch { continue }
        }
    }
    throw "Python 3.10+ required. Set TRIBODY_PYTHON to a working python.exe."
}

$Python = Resolve-TriBodyPython
$BaseUrl = "http://127.0.0.1:$Port"
$Page = @{ cockpit = "/"; orbit = "/orbit"; widget = "/widget" }[$Target]
$ServerArgs = @("-m", "tribody", "serve", "--port", "$Port")
if ($Lan) { $ServerArgs += "--lan" }
else { $ServerArgs += @("--host", "127.0.0.1") }
if ($ReadOnlyLan) { $ServerArgs += "--read-only-lan" }
if ($Demo) { $ServerArgs += "--demo" }
$BridgeArgs = @("scripts\swarm_bridge.py", "--watch", "--api-url", $BaseUrl)
if ($env:TRIBODY_HOME) {
    $BridgeArgs += @("--data-dir", ('"{0}"' -f $env:TRIBODY_HOME.Replace('\', '/')))
}

# An old server on the same port must never receive this workspace's telemetry.
$Probe = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $Port)
try {
    $Probe.ExclusiveAddressUse = $true
    $Probe.Start()
} catch {
    throw "Cannot start TriBody on port $Port. Close the previous instance or specify -Port."
} finally {
    $Probe.Stop()
}

$Server = $null
$Bridge = $null
try {
    $Server = Start-Process -FilePath $Python -ArgumentList $ServerArgs -WorkingDirectory $Root -WindowStyle Hidden -PassThru
    $Ready = $false
    for ($Attempt = 0; $Attempt -lt 60; $Attempt++) {
        if ($Server.HasExited) { throw "TriBody exited during startup. Check port $Port." }
        try {
            $Health = Invoke-RestMethod -Uri "$BaseUrl/api/health" -TimeoutSec 1
            if ($Health.ok) { $Ready = $true; break }
        } catch { }
        Start-Sleep -Milliseconds 250
    }
    if (-not $Ready) { throw "TriBody health check timed out on $BaseUrl." }
    $Bridge = Start-Process -FilePath $Python -ArgumentList $BridgeArgs -WorkingDirectory $Root -WindowStyle Hidden -PassThru
    Write-Host "Cockpit $BaseUrl/    Orbit $BaseUrl/orbit    Widget $BaseUrl/widget"
    Write-Host "Server PID $($Server.Id)    Bridge PID $($Bridge.Id)    Press Ctrl+C to stop both."
    if ($Demo) { Write-Host "Demo view uses synthetic data. The bridge continues recording live tasks separately." }
    if ($Open) { Start-Process -FilePath "$BaseUrl$Page" }
    while (-not $Server.HasExited -and -not $Bridge.HasExited) {
        Start-Sleep -Milliseconds 500
    }
    if ($Bridge.HasExited) { throw "Swarm bridge exited with code $($Bridge.ExitCode)." }
    if ($Server.ExitCode -ne 0) { throw "TriBody exited with code $($Server.ExitCode)." }
} finally {
    foreach ($Child in @($Bridge, $Server)) {
        if ($null -ne $Child) {
            if (-not $Child.HasExited) {
                Stop-Process -InputObject $Child -Force -ErrorAction SilentlyContinue
                [void]$Child.WaitForExit(5000)
            }
            $Child.Dispose()
        }
    }
}
