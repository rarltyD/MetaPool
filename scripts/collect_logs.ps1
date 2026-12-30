<#
MetaPool: collect what is needed to see how this PC's analyses ran, into one zip. Nothing is changed.
Run it in PowerShell as the user who runs MetaPool (no administrator rights needed), or double-click
tools\Collect-MetaPool-logs.cmd in a MetaPool folder (it is part of the release):

  powershell -NoProfile -ExecutionPolicy Bypass -File <this folder>\collect_logs.ps1

-MetaPool <folder>: the MetaPool folder (this script's own, when it is in a release's scripts\; else found by
itself while the MetaPool window is open).
-Since 20261210: the first day of the jobs and of the Windows events to collect (without it: 30 days back).
-NoLinux: Windows only. -To <folder>: where the zip is copied (without it: next to this script).
The zip is written next to this script (else to C:\Users\Public). Each step is shown with its time as it starts.
Linux's part comes back as one file, linux\linux.tar.gz: copied to the Windows drive one by one, the logs of many
analyses would take hours.
#>
param([string]$MetaPool = "", [string]$Since = "", [string]$To = "", [switch]$NoLinux)
$ErrorActionPreference = "Continue"
$ProgressPreference = "SilentlyContinue"  # Windows PowerShell's progress bar slows Compress-Archive a lot
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$out = Join-Path $env:PUBLIC "metapool-logs-$stamp"
New-Item -ItemType Directory -Force -Path $out | Out-Null
$env:WSL_UTF8 = "1"
$started = Get-Date
if (-not $Since) { $Since = (Get-Date).Date.AddDays(-30).ToString("yyyyMMdd") }
try { $from = [datetime]::ParseExact($Since, "yyyyMMdd", [Globalization.CultureInfo]::InvariantCulture) }
catch { $from = (Get-Date).Date.AddDays(-30); $Since = $from.ToString("yyyyMMdd") }

# The MetaPool folder, and the name its Linux has there (a disk may be attached under another one)
if (-not $MetaPool) {   # the script of a release folder lies in its scripts\
    $parent = Split-Path -Parent $here
    if ((Split-Path -Leaf $here) -eq "scripts" -and (Test-Path -LiteralPath (Join-Path $parent "runtime\python\python.exe"))) {
        $MetaPool = $parent
    }
}
if (-not $MetaPool) {
    $process = Get-Process -Name pythonw, python -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -and $_.Path -match '\\runtime\\python\\pythonw?\.exe$' } | Select-Object -First 1
    if ($process) { $MetaPool = Split-Path (Split-Path (Split-Path $process.Path -Parent) -Parent) -Parent }
}
$distribution = "MetaPool-Ubuntu-24.04"
if ($MetaPool) {
    try {
        $config = Get-Content -LiteralPath (Join-Path $MetaPool "wsl-worker.json") -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json
        if ($config.distribution) { $distribution = [string]$config.distribution }
    } catch { }
}

function Step([string]$text) {  # shown, and kept in timings.txt with its time
    $line = "{0:HH:mm:ss} {1}" -f (Get-Date), $text
    Write-Host $line
    $line | Out-File -FilePath (Join-Path $out "timings.txt") -Append -Encoding utf8
}

function Save([string]$name, [scriptblock]$block) {
    $path = Join-Path $out $name
    try { & $block 2>&1 | Out-String -Width 400 | Out-File -FilePath $path -Encoding utf8 }
    catch { "ERROR: $($_.Exception.Message)" | Out-File -FilePath $path -Append -Encoding utf8 }
}

Step "Collecting into $out"
Step "Windows, its disks"
Save "windows.txt" {
    Get-CimInstance Win32_OperatingSystem |
        Select-Object Caption, Version, BuildNumber, LastBootUpTime, TotalVisibleMemorySize, FreePhysicalMemory | Format-List
    Get-CimInstance Win32_Processor | Select-Object Name, NumberOfCores, NumberOfLogicalProcessors | Format-List
    Get-PhysicalDisk | Select-Object FriendlyName, MediaType, BusType, Size, HealthStatus | Format-Table -AutoSize
    Get-Volume | Where-Object DriveLetter |
        Select-Object DriveLetter, FileSystemLabel, FileSystem, DriveType, Size, SizeRemaining | Format-Table -AutoSize
}

# The Linux disk's file as Windows registers it: its size, attributes (sparse, compressed) and owner
Step "the Linux disk's file"
$entries = @(Get-ChildItem -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss" -ErrorAction SilentlyContinue |
    ForEach-Object { Get-ItemProperty -LiteralPath $_.PSPath })
$entry = $entries | Where-Object { $_.DistributionName -eq $distribution } | Select-Object -First 1
Save "linux-disk.txt" {
    $entries | Select-Object DistributionName, BasePath, VhdFileName, Version, State, Flags | Format-List
    if ($entry) {
        $base = [string]$entry.BasePath -replace '^\\\\\?\\', ''
        $file = if ($entry.VhdFileName) { [string]$entry.VhdFileName } else { "ext4.vhdx" }
        $vhdx = Join-Path $base $file
        $item = Get-Item -LiteralPath $vhdx -Force
        "file: $vhdx"
        "bytes: $($item.Length)"
        "attributes: $($item.Attributes)"
        "changed: $($item.LastWriteTime)"
        $acl = Get-Acl -LiteralPath $vhdx
        "owner: $($acl.Owner)"
        $acl.Access | Select-Object IdentityReference, FileSystemRights, AccessControlType, IsInherited | Format-Table -AutoSize
    } else {
        "$distribution is not registered for this Windows user"
    }
}

# Why the PC stopped, if it did: power, crashes, restarts for updates, disk and hardware errors since -Since
Step "Windows events since $($from.ToString('dd.MM.yyyy'))"
Save "events.txt" {
    "== System log since $($from.ToString('dd.MM.yyyy HH:mm'))"
    Get-WinEvent -FilterHashtable @{ LogName = "System"; StartTime = $from } -ErrorAction SilentlyContinue |
        Where-Object { $_.Id -in 41, 6005, 6006, 6008, 6009, 1074, 1076, 12, 13, 109, 1001 -or
                       $_.ProviderName -match "WHEA|Kernel-Power|BugCheck|WindowsUpdateClient|disk|Ntfs|volmgr|stor" } |
        Sort-Object TimeCreated | Format-List TimeCreated, Id, ProviderName, LevelDisplayName, Message
    "== Unexpected stops and restarts, last 30 days"
    Get-WinEvent -FilterHashtable @{ LogName = "System"; Id = 41, 6008, 1074; StartTime = (Get-Date).AddDays(-30) } `
        -ErrorAction SilentlyContinue | Sort-Object TimeCreated | Format-List TimeCreated, Id, ProviderName, Message
    "== Windows Update since $($from.ToString('dd.MM.yyyy HH:mm'))"
    Get-WinEvent -FilterHashtable @{ LogName = "Microsoft-Windows-WindowsUpdateClient/Operational"; StartTime = $from } `
        -ErrorAction SilentlyContinue | Sort-Object TimeCreated | Format-List TimeCreated, Id, Message
}

# The window's side: the analyses in turns (work\turns), what compacting the Linux disk said (work\compact),
# the Linux connections (wsl-workers), the run logs
Step "the MetaPool window's files"
if ($MetaPool -and (Test-Path -LiteralPath $MetaPool)) {
    $window = Join-Path $out "window"
    New-Item -ItemType Directory -Force -Path $window | Out-Null
    "MetaPool folder: $MetaPool" | Out-File -FilePath (Join-Path $window "folder.txt") -Encoding utf8
    foreach ($sub in @("work\compact", "wsl-workers")) {
        $source = Join-Path $MetaPool $sub
        if (Test-Path -LiteralPath $source) {
            Copy-Item -LiteralPath $source -Destination (Join-Path $window ($sub -replace '\\', '-')) -Recurse -Force
        }
    }
    # a list of turns is written again as each of them ends
    $queues = @(Get-ChildItem -LiteralPath (Join-Path $MetaPool "work\turns") -Filter *.json -ErrorAction SilentlyContinue |
        Where-Object { $_.LastWriteTime -ge $from })
    if ($queues) {
        New-Item -ItemType Directory -Force -Path (Join-Path $window "work-turns") | Out-Null
        $queues | Copy-Item -Destination (Join-Path $window "work-turns") -Force
    }
    Save "window\work.txt" {
        Get-ChildItem -LiteralPath (Join-Path $MetaPool "work") -Force -ErrorAction SilentlyContinue |
            Select-Object Name, Length, LastWriteTime | Format-Table -AutoSize
    }
    foreach ($queue in $queues) {
        try { $data = Get-Content -LiteralPath $queue.FullName -Raw -Encoding UTF8 | ConvertFrom-Json } catch { continue }
        if ($data.output -and (Test-Path -LiteralPath $data.output)) {
            Save ("window\results-" + $queue.BaseName + ".txt") {
                Get-ChildItem -LiteralPath $data.output -Recurse -Depth 2 -Force -ErrorAction SilentlyContinue |
                    Select-Object FullName, Length, LastWriteTime | Format-Table -AutoSize
            }
            Get-ChildItem -LiteralPath $data.output -Recurse -Depth 3 -Filter "run_log.txt" -ErrorAction SilentlyContinue |
                Where-Object { $_.LastWriteTime -ge $from } |
                ForEach-Object {
                    Copy-Item -LiteralPath $_.FullName -Force `
                        -Destination (Join-Path $window ("run_log-" + $_.Directory.Name + ".txt"))
                }
        }
    }
} else {
    "The MetaPool folder was not found: open the MetaPool window, or give -MetaPool <folder>." |
        Out-File -FilePath (Join-Path $out "window-not-found.txt") -Encoding utf8
}

if (-not $NoLinux) {
    Step "WSL"
    Save "wsl.txt" {
        "== wsl --version"
        wsl.exe --version
        "== wsl --list --verbose"
        wsl.exe --list --verbose
        "== .wslconfig"
        Get-Content -LiteralPath (Join-Path $env:USERPROFILE ".wslconfig") -ErrorAction SilentlyContinue |
            Where-Object { $_ -notmatch '^\s*#' }       # the settings, not the user's own remarks
    }
    # Linux reads the script from this folder on C: (always seen from Linux), with Linux line ends
    $script = Join-Path $out "collect_logs.sh"
    $text = [IO.File]::ReadAllText((Join-Path $here "collect_logs.sh")) -replace "`r`n", "`n"
    [IO.File]::WriteAllText($script, $text, (New-Object Text.UTF8Encoding $false))
    $linux = "/mnt/" + $out.Substring(0, 1).ToLower() + ($out.Substring(2) -replace '\\', '/')
    Step "Linux: the jobs since $Since, each shown as it is read"
    $log = Join-Path $out "linux-run.txt"
    try {
        & wsl.exe -d $distribution -u metapool --exec bash "$linux/collect_logs.sh" "$linux/linux" $Since 2>&1 |
            ForEach-Object { $line = [string]$_; Write-Host "    $line"; $line } |
            Out-File -FilePath $log -Encoding utf8
    } catch { "ERROR: $($_.Exception.Message)" | Out-File -FilePath $log -Append -Encoding utf8 }
}

Step ("zip (so far {0:N1} min)" -f ((Get-Date) - $started).TotalMinutes)
$zip = "$out.zip"
Compress-Archive -Path (Join-Path $out "*") -DestinationPath $zip -Force
$shown = $zip
$beside = if ($To -and (Test-Path -LiteralPath $To -PathType Container)) { $To } else { $here }
try {
    Copy-Item -LiteralPath $zip -Destination (Join-Path $beside (Split-Path $zip -Leaf)) -Force -ErrorAction Stop
    $shown = Join-Path $beside (Split-Path $zip -Leaf)
} catch { }
Write-Host ""
Write-Host ("Done in {0:N1} min: {1}" -f ((Get-Date) - $started).TotalMinutes, $shown)
Write-Host "Bring this zip back. The folder $out and its zip can be deleted afterwards."
