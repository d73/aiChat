# Local Windows controls for this checkout's aiChat process.
param(
    [Parameter(Mandatory, Position=0)][ValidateSet('stop', 'start', 'restart')][string]$Action,
    [string]$RulesFile,
    [int]$GracefulPid,
    [string]$ReadyDirectory,
    [switch]$Interactive,
    [switch]$InteractiveIfConsole
)
$ErrorActionPreference = 'Stop'
$openTab = $Action -eq 'start' -and ($Interactive -or
    ($InteractiveIfConsole -and -not [Console]::IsInputRedirected -and -not [Console]::IsOutputRedirected))
if ($PSBoundParameters.ContainsKey('RulesFile')) {
    if ($Action -eq 'stop' -or $RulesFile -notmatch '^(?:[a-zA-Z]:[\\/]|[\\/]{2}[^\\/])' -or
        $RulesFile.IndexOfAny([IO.Path]::GetInvalidPathChars()) -ne -1) {
        throw '-RulesFile requires an absolute file path and a start or restart action.'
    }
}
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
. "$PSScriptRoot\server_ctl_lib.ps1"
$venvPy = Join-Path $root '.venv\Scripts\python.exe'
$py = if (Test-Path -LiteralPath $venvPy) { $venvPy } else { 'python' }
$runPath = Join-Path $root 'scripts/run.py'

function Get-LaunchConfig {
    $base = if ($env:AICHAT_DATA_DIR) { $env:AICHAT_DATA_DIR } else { Join-Path $root 'data' }
    $base = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($base)
    if ((Split-Path $base -Leaf) -eq 'data') { $base = Split-Path $base -Parent }
    $fallbackDir = Join-Path $base 'logs'
    $fallbackLog = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath(
        (Join-Path $fallbackDir 'server-startup.stderr.log'))
    $cursor = Get-StartupLogCursor $fallbackLog
    $ErrorActionPreference = 'Continue'
    $probe = & $py $runPath --print-launch-config --startup-error-log $fallbackLog 2>&1
    if ($LASTEXITCODE -ne 0) {
        $details = Read-StartupLog $fallbackLog $cursor
        throw "Could not read server configuration. Details: $details`nError log: $fallbackLog"
    }
    $probe | Select-Object -Last 1 | ConvertFrom-Json
}

function Get-Owners([int]$Port) {
    $table = & "$env:SystemRoot\System32\netstat.exe" -ano
    if ($LASTEXITCODE -ne 0) { throw 'Could not read the TCP listener table.' }
    # A TCP listener's foreign endpoint is the unspecified address and port 0.
    # Match both address families without using the localized state name.
    $pattern = "^\s*TCP\s+\S+:${Port}\s+(?:0\.0\.0\.0:0|\[::\]:0)\s+\S+\s+(\d+)\s*$"
    $owners = [Collections.Generic.HashSet[int]]::new()
    foreach ($line in $table) {
        if ($line -match $pattern) { $null = $owners.Add([int]$Matches[1]) }
    }
    $owners
}

function Get-Chain([int]$ProcId, [int]$ExpectedAncestor = 0) {
    $chain = @()
    $current = $ProcId
    for ($i = 0; $i -lt 4 -and $current; $i++) {
        $process = Get-CimInstance Win32_Process -Filter "ProcessId=$current" -ErrorAction SilentlyContinue
        if (-not $process) { break }
        $chain += $process
        if ($current -eq $ExpectedAncestor -or
            (-not $ExpectedAncestor -and (Test-OwnsServer $process $root))) { break }
        $current = $process.ParentProcessId
    }
    return $chain
}

function Get-CheckoutListener([int]$Port, [int[]]$Owners, [int]$ExpectedAncestor = 0) {
    if (-not $PSBoundParameters.ContainsKey('Owners')) { $Owners = @(Get-Owners $Port) }
    if ($owners.Count -eq 0) { return }
    if ($owners.Count -ne 1) {
        $failure = [InvalidOperationException]::new("Web port $Port has multiple listener owners.")
        $failure.Data['PortResult'] = 'port_in_use'
        throw $failure
    }
    $chain = @(Get-Chain $owners[0] $ExpectedAncestor)
    if (($ExpectedAncestor -and $ExpectedAncestor -notin $chain.ProcessId) -or
        -not (Test-ChainOwnsServer $chain $root)) {
        $failure = [InvalidOperationException]::new(
            "Web port $Port is held by PID $($owners[0]), which is not verified as this checkout's run.py.")
        $failure.Data['PortResult'] = 'port_in_use'
        throw $failure
    }
    $chain[0]
}

function Confirm-ManagedHost($Launch) {
    return (-not $Launch.locked_by -and $Launch.host -in @('127.0.0.1', 'localhost', '0.0.0.0'))
}

function Confirm-Ready([int]$Port) {
    Add-Type -AssemblyName System.Net.Http
    $handler = [System.Net.Http.HttpClientHandler]::new()
    $handler.UseProxy = $false
    $handler.AllowAutoRedirect = $false
    $client = [System.Net.Http.HttpClient]::new($handler)
    $client.Timeout = [TimeSpan]::FromSeconds(1)
    $request = [System.Net.Http.HttpRequestMessage]::new(
        [System.Net.Http.HttpMethod]::Get, "http://127.0.0.1:${Port}/api/ready")
    $request.Headers.Host = "127.0.0.1:$Port"
    try {
        $response = $client.SendAsync($request).GetAwaiter().GetResult()
        try {
            if ([int]$response.StatusCode -ne 200) { return $false }
            $ready = $response.Content.ReadAsStringAsync().GetAwaiter().GetResult() | ConvertFrom-Json
            return ($ready.service -ceq 'aichat' -and $ready.ready -eq $true)
        } finally { $response.Dispose() }
    } catch {
        return $false
    } finally {
        $request.Dispose()
        $client.Dispose()
    }
}

function Get-StartupStatus([int]$Port, [switch]$Reserve) {
    Add-Type -AssemblyName System.Net.Http
    $handler = [System.Net.Http.HttpClientHandler]::new()
    $handler.UseProxy = $false
    $handler.AllowAutoRedirect = $false
    $client = [System.Net.Http.HttpClient]::new($handler)
    $client.Timeout = [TimeSpan]::FromMilliseconds(600)
    try {
        $request = [System.Net.Http.HttpRequestMessage]::new(
            [System.Net.Http.HttpMethod]::Get, "http://127.0.0.1:${Port}/startup/status")
        if ($Reserve) { $request.Headers.Add('X-AiChat-Startup-Reserve', '1') }
        try { $response = $client.SendAsync($request).GetAwaiter().GetResult() }
        finally { $request.Dispose() }
        try {
            if ([int]$response.StatusCode -ne 200) { return }
            $status = $response.Content.ReadAsStringAsync().GetAwaiter().GetResult() | ConvertFrom-Json
            if ($status.service -ceq 'aichat' -and $status.generation -cmatch '^[a-f0-9]{48}$' -and
                $status.state -cin @('starting', 'ready', 'failed')) { $status }
        } finally { $response.Dispose() }
    } catch {
        return
    } finally { $client.Dispose() }
}

function Open-VerifiedStartupTab([int]$Port, $Snapshot, $Status) {
    if (-not $Snapshot -or -not $Status -or $Status.pid -ne $Snapshot.ProcessId) { return $false }
    if ($Status.tab -eq $true) { return $true }
    # The checkout lock remains held from this reservation through the first browser acknowledgment.
    $current = Get-CheckoutListener $Port
    if (-not $current -or $current.ProcessId -ne $Snapshot.ProcessId -or
        $current.CreationDate -ne $Snapshot.CreationDate) { return $false }
    $lease = Get-StartupStatus $Port -Reserve
    if (-not $lease -or $lease.pid -ne $Snapshot.ProcessId -or $lease.generation -cne $Status.generation) {
        return $false
    }
    if ($lease.tab -eq $true) { return $true }
    if ($lease.reservation -cnotmatch '^[a-f0-9]{48}$') { return $false }
    Start-Process -FilePath "http://127.0.0.1:${Port}/startup#$($lease.reservation)"
    return $true
}

function Wait-StartupTab([int]$Port, $Snapshot, $Status) {
    if (-not $Status -or $Status.tab -eq $true) { return }
    $deadline = [DateTime]::UtcNow.AddSeconds(5)
    while ([DateTime]::UtcNow -lt $deadline) {
        $page = Get-StartupStatus $Port
        if (-not $page -or $page.pid -ne $Snapshot.ProcessId -or $page.generation -cne $Status.generation) { return }
        if ($page.tab -eq $true) { return }
        Start-Sleep -Milliseconds 100
    }
}

function Confirm-McpOwner([int]$Port, [int]$ProcessId) {
    $owners = @(Get-Owners $Port)
    return ($owners.Count -eq 1 -and $owners[0] -eq $ProcessId)
}

function Confirm-ManagedMarker($Launch, [int]$WebPort, [int]$ProcessId) {
    $path = Join-Path $Launch.logs_dir 'web-port-runtime.json'
    try {
        $marker = Get-Content -LiteralPath $path -Raw -ErrorAction Stop | ConvertFrom-Json
    } catch {
        return $false
    }
    return ($marker.pid -eq $ProcessId -and $marker.port -eq $WebPort -and
        $marker.mcp_port -eq $Launch.mcp_port -and $marker.host -ceq $Launch.host)
}

function Get-ManagedListener($Launch) {
    $runtime = $Launch.runtime
    if (-not $runtime -or $runtime.port -ne $Launch.port -or
        $runtime.mcp_port -ne $Launch.mcp_port -or $runtime.host -cne $Launch.host) {
        throw 'The launch source changed or has no managed runtime record. Start the server with the local controller before applying a port change.'
    }
    $server = Get-CheckoutListener $runtime.port
    if (-not $server -or $server.ProcessId -ne $runtime.pid -or
        -not (Confirm-McpOwner $runtime.mcp_port $server.ProcessId)) {
        throw 'Could not verify the web and MCP listeners of the recorded process.'
    }
    $server
}

function Stop-VerifiedServer([int]$Port, $Server) {
    $current = Get-CheckoutListener $Port
    if (-not $current) { return }
    if ($current.ProcessId -ne $Server.ProcessId -or $current.CreationDate -ne $Server.CreationDate) {
        throw 'The server process changed during the operation. No process was stopped.'
    }
    Stop-ProcessSnapshot $current
}

function Stop-ProcessSnapshot($Server) {
    $serverPid = [int]$Server.ProcessId
    $current = Get-CimInstance Win32_Process -Filter "ProcessId=$serverPid" -ErrorAction Stop
    if (-not $current -or $current.CreationDate -ne $Server.CreationDate) { return }
    Write-Host "Stopping aiChat (PID $serverPid)..."
    & taskkill /PID $serverPid /T /F | Out-Null
    $deadline = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $deadline) {
        $process = Get-CimInstance Win32_Process -Filter "ProcessId=$serverPid" -ErrorAction SilentlyContinue
        if (-not $process -or $process.CreationDate -ne $Server.CreationDate) { return }
        Start-Sleep -Milliseconds 250
    }
    throw "Server PID $serverPid did not exit within 30 seconds."
}

function Wait-RestartNotice($Server) {
    # Only the external controller needs a handoff. Settings restarts announce
    # from the parent after the child confirms readiness.
    $folder = Join-Path $root 'logs'
    $marker = Join-Path $folder "restart-notice-$($Server.ProcessId)"
    $null = [IO.Directory]::CreateDirectory($folder)
    [IO.File]::Open($marker, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write).Dispose()
    $clock = [Diagnostics.Stopwatch]::StartNew()
    try {
        # Bound the wait when replacing an older or unresponsive service.
        do {
            Start-Sleep -Milliseconds 50
        } while ($clock.ElapsedMilliseconds -lt 5000 -or
            ($clock.ElapsedMilliseconds -lt 7000 -and [IO.File]::Exists($marker)))
    } finally {
        [IO.File]::Delete($marker)
    }
}

function Stop-Server($Launch, [switch]$Restarting) {
    # The recorded listener can differ from config if the file was edited while running.
    if ($Launch.runtime -and (@(Get-Owners $Launch.runtime.port) -contains $Launch.runtime.pid)) {
        $server = Get-CheckoutListener $Launch.runtime.port
        if ($server) {
            if ($Restarting) { Wait-RestartNotice $server }
            $null = Stop-VerifiedServer $Launch.runtime.port $server
            return @{ old_port = $Launch.runtime.port; old_pid = $server.ProcessId }
        }
        return
    }
    $server = Get-CheckoutListener $Launch.port
    if ($server) {
        if ($Restarting) { Wait-RestartNotice $server }
        $null = Stop-VerifiedServer $Launch.port $server
        return @{ old_port = $Launch.port; old_pid = $server.ProcessId }
    }
}

function Initialize-Venv {
    if (-not (Test-Path -LiteralPath $venvPy)) {
        Write-Host 'Creating virtual environment...'
        & python -m venv .venv
        if ($LASTEXITCODE -ne 0) { throw 'Virtual environment creation failed.' }
    }
    $ErrorActionPreference = 'Continue'
    & $venvPy -c "import fastapi, uvicorn, mcp, regex" *> $null
    if ($LASTEXITCODE -ne 0) {
        Write-Host 'Installing dependencies from tools/requirements.txt...'
        & $venvPy -m pip install -r tools/requirements.txt
        if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
    }
}

function Stop-LaunchedProcess($Process, [int]$WebPort, $Listener) {
    try {
        if ($Listener) { $null = Stop-VerifiedServer $WebPort $Listener }
    } finally {
        if (-not $Process.HasExited) {
            & taskkill /PID $Process.Id /T /F | Out-Null
            if (-not $Process.WaitForExit(5000)) { throw 'The attempted server did not exit.' }
        }
    }
}

function Start-Server($Launch, [int]$Candidate = 0, $Predecessor = $null, [switch]$ShowStartup) {
    $managed = Confirm-ManagedHost $Launch
    $port = if ($Candidate) { $Candidate } else { [int]$Launch.port }
    if (-not $ShowStartup -and @(Get-Owners $port).Count) {
        $failure = [InvalidOperationException]::new("Web port $port is already in use.")
        $failure.Data['PortResult'] = 'port_in_use'
        throw $failure
    }
    # Interactive starts with an existing interpreter check dependencies
    # after the early listener binds, while the launcher verifies that listener.
    if (-not $ShowStartup -or -not (Test-Path -LiteralPath $venvPy)) { Initialize-Venv }
    $stderrPath = Join-Path $Launch.logs_dir 'server-startup.stderr.log'
    $cursor = Get-StartupLogCursor $stderrPath
    $arguments = '"' + $runPath + '" --capture-server-output split --startup-error-log "' + $stderrPath + '"'
    if ($managed) { $arguments += ' --managed-windows-port' }
    if ($ShowStartup) { $arguments += ' --interactive-start' }
    if ($Candidate) {
        $arguments += " --web-port-candidate $Candidate --web-port-attempt $($Predecessor.id)"
    }
    if ($Predecessor) {
        $arguments += " --restart-from-pid $($Predecessor.old_pid) --restart-from-port $($Predecessor.old_port)"
    }
    if ($RulesFile) {
        # Start-Process accepts a Windows command line. Quote the path as one
        # argument and double trailing backslashes before the closing quote.
        $arguments += ' --rules-file "' + ($RulesFile -replace '(\\+)$', '$1$1') + '"'
    }
    $process = Start-Process -FilePath $venvPy -ArgumentList $arguments -WorkingDirectory $root -WindowStyle Hidden -PassThru
    $listener = $null
    $browserStarted = $false
    $startupStatus = $null
    try {
        $deadline = (Get-Date).AddSeconds(30)
        while ((Get-Date) -lt $deadline) {
            if ($process.HasExited) {
                throw "Server exited during startup (code $($process.ExitCode)). $(Read-StartupLog $stderrPath $cursor)"
            }
            $owners = @(Get-Owners $port)
            if ($owners.Count) {
                try {
                    $listener = Get-CheckoutListener $port -Owners $owners -ExpectedAncestor $process.Id
                } catch {
                    $_.Exception.Data['PortResult'] = 'port_in_use'
                    throw
                }
                if ($ShowStartup) {
                    $status = Get-StartupStatus $port
                    if ($status -and $listener -and $status.pid -eq $listener.ProcessId) {
                        if (-not $browserStarted) {
                            $browserStarted = Open-VerifiedStartupTab $port $listener $status
                            if ($browserStarted) { $startupStatus = $status }
                        }
                        if ($status.state -eq 'ready' -and $browserStarted -and
                            (Confirm-McpOwner $Launch.mcp_port $listener.ProcessId) -and (Confirm-Ready $port)) {
                            $confirmed = Get-CheckoutListener $port
                            if ($confirmed -and $confirmed.ProcessId -eq $listener.ProcessId -and
                                $confirmed.CreationDate -eq $listener.CreationDate) {
                                Wait-StartupTab $port $listener $startupStatus
                                Write-Host "aiChat ready on port $port."
                                return $listener
                            }
                        }
                    }
                } elseif ($listener -and (-not $managed -or (
                    (Confirm-ManagedMarker $Launch $port $listener.ProcessId) -and
                    (Confirm-McpOwner $Launch.mcp_port $listener.ProcessId) -and (Confirm-Ready $port)
                ))) {
                    $confirmed = Get-CheckoutListener $port
                    if ($confirmed.ProcessId -eq $listener.ProcessId -and $confirmed.CreationDate -eq $listener.CreationDate -and
                        (-not $managed -or (Confirm-McpOwner $Launch.mcp_port $listener.ProcessId))) {
                        $state = if ($managed) { 'ready' } else { 'listening' }
                        Write-Host "aiChat $state (PID $($listener.ProcessId)) on port $port."
                        return $listener
                    }
                }
            }
            if ($ShowStartup) { Start-Sleep -Milliseconds 60 }
            else { Start-Sleep -Milliseconds 250 }
        }
        throw "aiChat did not become ready on port $port in 30 seconds. See $stderrPath."
    } catch {
        Stop-LaunchedProcess $process $port $listener
        throw
    }
}

function Invoke-PortState([string[]]$Arguments) {
    $ErrorActionPreference = 'Continue'
    $result = & $venvPy -m aichat.common.web_ports @Arguments 2>&1
    if ($LASTEXITCODE -ne 0) { throw "Could not save the restart state: $result" }
    $result
}

function Confirm-RestartConfig($Launch, $Attempt) {
    if (-not (Confirm-ManagedHost $Launch) -or $Launch.port -ne $Attempt.old_port -or
        $Launch.mcp_port -ne $Attempt.mcp_port -or $Launch.scope -cne $Attempt.scope) {
        throw 'The launch configuration no longer matches the port attempt. Restore the previous launch options and retry.'
    }
}

function Stop-ClaimedCandidate($Attempt) {
    if (-not $Attempt.candidate_pid) { return }
    $candidate = Get-CimInstance Win32_Process -Filter "ProcessId=$($Attempt.candidate_pid)" -ErrorAction Stop
    if (-not $candidate) { return }
    # A pre-bind candidate has no socket to identify it. Match the PID it claimed
    # before startup, the absolute checkout script, and the unique attempt argument.
    $tokens = @(Split-CommandLine $candidate.CommandLine)
    $idIndex = [array]::IndexOf($tokens, '--web-port-attempt')
    $portIndex = [array]::IndexOf($tokens, '--web-port-candidate')
    if (-not (Test-OwnsServer $candidate $root) -or $idIndex -lt 0 -or $portIndex -lt 0 -or
        $tokens[$idIndex + 1] -cne $Attempt.id -or $tokens[$portIndex + 1] -cne "$($Attempt.new_port)") {
        return
    }
    Stop-ProcessSnapshot $candidate
}

function Restore-Attempt($Launch, $Attempt, [string]$Result) {
    $Launch = Get-LaunchConfig
    Confirm-RestartConfig $Launch $Attempt
    # Close the claim gate before inspecting the candidate. A subprocess that
    # has not claimed the attempt yet will exit before touching either listener.
    $Attempt = Invoke-PortState @('recover', $Attempt.id) | ConvertFrom-Json
    $null = Stop-ClaimedCandidate $Attempt
    $old = Get-CheckoutListener $Attempt.old_port
    if ($old) {
        $old = Get-ManagedListener $Launch
        if (-not (Confirm-Ready $Attempt.old_port)) { throw 'The previous listener is not ready. Retry the local restart.' }
        if ($RulesFile) {
            # A surviving listener cannot have applied this invocation's file.
            $null = Stop-VerifiedServer $Attempt.old_port $old
        }
    }
    if (-not $old -or $RulesFile) {
        $null = Start-Server $Launch -Predecessor $Attempt
    }
    $null = Invoke-PortState @('finish', "$($Attempt.new_port)", $Result)
    Write-Host "The port change was cleared. aiChat is ready on the previous port $($Attempt.old_port)."
}

function Wait-GracefulExit {
    # Publishing ready authorizes the requesting server to shut down.
    $parent = Get-Process -Id $GracefulPid -ErrorAction Stop
    $null = $parent.Handle
    $marker = Join-Path $ReadyDirectory 'preparing'
    [IO.File]::WriteAllText($marker, 'ready')
    [IO.File]::Move($marker, (Join-Path $ReadyDirectory 'ready'))
    if (-not $parent.WaitForExit(60000)) { throw 'Server did not exit.' }
}

function Restart-Server($Launch) {
    if ($Launch.port_state.attempt) {
        Restore-Attempt $Launch $Launch.port_state.attempt 'startup_failed'
        return
    }
    if ($GracefulPid) {
        # A child controller must survive the parent. Never taskkill its tree.
        $old = Get-ManagedListener $Launch
        if ($old.ProcessId -ne $GracefulPid) { throw 'The requesting server changed.' }
    }
    if (-not $Launch.port_state.pending_web_port) {
        $predecessor = if ($GracefulPid) {
            Wait-GracefulExit
            @{ old_port = $Launch.port; old_pid = $GracefulPid }
        } else { Stop-Server $Launch -Restarting }
        $null = Start-Server $Launch -Predecessor $predecessor
        return
    }
    if (-not (Confirm-ManagedHost $Launch)) {
        throw 'The current launch overrides the web port. Undo the pending change or restore the original launch options.'
    }
    if (-not $GracefulPid) { $old = Get-ManagedListener $Launch }
    $attempt = Invoke-PortState @('begin', "$($Launch.port)", "$($old.ProcessId)", "$($Launch.mcp_port)", $Launch.scope) |
        ConvertFrom-Json
    try {
        if (@(Get-Owners $attempt.new_port).Count) {
            $result = 'port_in_use'
            throw "Port $($attempt.new_port) became occupied after it was staged."
        }
        # Persist the attempt before handoff. If signaling fails, recovery
        # verifies and keeps the original listener instead of replacing it.
        if ($GracefulPid) { Wait-GracefulExit }
        else {
            Wait-RestartNotice $old
            $null = Stop-VerifiedServer $attempt.old_port $old
        }
        $null = Start-Server $Launch -Candidate $attempt.new_port -Predecessor $attempt
        $null = Invoke-PortState @('finish', "$($attempt.new_port)", 'ready')
    } catch {
        $reason = $_
        if (-not $result) { $result = $_.Exception.Data['PortResult'] }
        if ($result -ne 'port_in_use') { $result = 'startup_failed' }
        try {
            Restore-Attempt $Launch $attempt $result
        } catch {
            throw "Could not apply port $($attempt.new_port). $reason Recovery also failed. $_"
        }
        throw "Could not apply port $($attempt.new_port). $reason"
    }
}

function Start-InteractiveServer($Launch) {
    if ($Launch.host -cnotin @('127.0.0.1', 'localhost', '0.0.0.0')) {
        throw 'Interactive startup requires an IPv4 loopback configuration.'
    }
    $listener = Get-CheckoutListener $Launch.port
    if (-not $listener) {
        $null = Start-Server $Launch -ShowStartup
        return
    }
    $status = Get-StartupStatus $Launch.port
    if (-not $status -or $status.pid -ne $listener.ProcessId -or $status.state -ne 'ready' -or
        -not (Confirm-McpOwner $Launch.mcp_port $listener.ProcessId) -or -not (Confirm-Ready $Launch.port)) {
        throw 'The existing aiChat listener is not ready for interactive startup.'
    }
    if ($status.reconnecting) {
        # A reload and a close both disconnect the socket. Resolve the short
        # grace period under the checkout lock before deciding whether to open.
        $generation = $status.generation
        $deadline = [DateTime]::UtcNow.AddSeconds(4)
        while ($status.reconnecting -and [DateTime]::UtcNow -lt $deadline) {
            Start-Sleep -Milliseconds 100
            $status = Get-StartupStatus $Launch.port
            if (-not $status -or $status.pid -ne $listener.ProcessId -or $status.generation -cne $generation) {
                throw 'The aiChat listener changed during browser reconnect.'
            }
        }
        if ($status.reconnecting) { throw 'The browser tab did not finish reconnecting.' }
    }
    if (-not (Open-VerifiedStartupTab $Launch.port $listener $status)) {
        throw 'The aiChat listener changed before launch.'
    }
    Wait-StartupTab $Launch.port $listener $status
    Write-Host "Reusing aiChat on port $($Launch.port)."
}

# Hold a checkout-wide lock across the whole process and config transaction.
try {
    $null = [IO.Directory]::CreateDirectory((Join-Path $root 'logs'))
    $controlLock = [IO.File]::Open((Join-Path $root 'logs/server-control.lock'),
        [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
} catch {
    if ($openTab) {
        Write-Host 'An aiChat start or control operation is already in progress.'
        exit 0
    }
    Write-Error 'Could not acquire the server-control lock. Another operation may be running.'
    exit 1
}
try {
    $launch = Get-LaunchConfig
    if ($GracefulPid -and ($Action -ne 'restart' -or $launch.port_state.attempt -or
        -not (Confirm-ManagedHost $launch) -or -not $ReadyDirectory)) {
        throw 'Graceful restart requires a stable managed launch.'
    }
    switch ($Action) {
        'stop' { $null = Stop-Server $launch }
        'start' {
            if ($launch.port_state.attempt) {
                Restore-Attempt $launch $launch.port_state.attempt 'startup_failed'
                if ($openTab) { Start-InteractiveServer (Get-LaunchConfig) }
            } elseif ($openTab) {
                Start-InteractiveServer $launch
            } else {
                $null = Start-Server $launch
            }
        }
        'restart' { Restart-Server $launch }
    }
} catch {
    if (-not $openTab) { throw }
    $diagnostic = if ($_.Exception.Data['PortResult'] -eq 'port_in_use') {
        'Another service is using the configured port.'
    } else {
        'The local aiChat server could not be started.'
    }
    [Console]::Error.WriteLine($diagnostic)
    exit 1
} finally {
    $controlLock.Dispose()
}
