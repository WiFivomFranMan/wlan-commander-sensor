# AI Your Pi: is this laptop ready? Looks only. Changes nothing, sends nothing about you.
# If Windows refuses to run it:  powershell -ExecutionPolicy Bypass -File check-laptop.ps1
$ok = 0; $bad = 0
function Yes($t) { Write-Host "  OK    $t"; $script:ok++ }
function No($t)  { Write-Host "  TO DO $t"; $script:bad++ }
function Has($n) { [bool](Get-Command $n -ErrorAction SilentlyContinue) }
Write-Host "AI Your Pi: laptop check"
if (Has git) { Yes "git" } else { No "git is missing: winget install Git.Git" }
if ((Has ssh) -and (Has scp)) { Yes "ssh and scp" } else { No "ssh is missing: Settings, Optional features, OpenSSH Client" }
$ai = @("claude", "codex", "agy") | Where-Object { Has $_ }
if ($ai) { Yes "AI on this laptop: $($ai -join ' ')" }
elseif (Has gemini) { No "only the old gemini command: free Google accounts need Antigravity CLI (agy) since June 2026" }
else { No "no AI found. Install one: Claude Code, Codex or Antigravity CLI (Gemini)" }
$free = [math]::Floor((Get-PSDrive -Name $env:SystemDrive[0]).Free / 1GB)
if ($free -ge 10) { Yes "$free GB free" } else { No "only $free GB free, 10 needed" }
$build = [Environment]::OSVersion.Version.Build
if ($build -ge 22000) { Yes "Windows 11" } else { No "PCAPAI needs Windows 11" }
$need = [version]"27.1"      # the version of the class
$p = if ($env:PCAPAI) { $env:PCAPAI } else { Join-Path $env:ProgramFiles "PCAPAI Desktop\pcapai.exe" }
if ($env:PROCESSOR_ARCHITECTURE -eq "ARM64") { No "Windows on ARM: PCAPAI has no version for it, work with a neighbour on day 2" }
elseif (-not (Test-Path $p)) { No "PCAPAI is not installed" }
else {
    $v = "$(& $p --version | Select-Object -First 1)"
    if ($v -match "\d+\.\d+" -and [version]$Matches[0] -ge $need) { Yes "PCAPAI: $v" } else { No "PCAPAI is too old for the class: $v. It needs $need or newer" }
    if (-not (Has pcapai)) { No "this window doesn't know the word pcapai: open a new PowerShell window and check again. Still so? Run the PCAPAI installer again and tick 'PATH'" }
}
Write-Host ""
Write-Host "$ok fine, $bad to do."
Write-Host "One thing no script can see: start your AI and ask it one question. An answer means you are signed in."
if ($bad -gt 0) {
    Write-Host "Installed it just now? Open a new PowerShell window and check again."
    exit 1
}
