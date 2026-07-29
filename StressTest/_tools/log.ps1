$Global:StressRoot = 'C:\Users\wasim\Downloads\ClaudeComputer\StressTest'
$Global:StressLog  = Join-Path $Global:StressRoot 'activity_log.txt'

function Write-Act {
    param([string]$Message)
    $line = "[{0}] {1}" -f (Get-Date).ToString('yyyy-MM-dd HH:mm:ss'), $Message
    Add-Content -Path $Global:StressLog -Value $line -Encoding utf8
    Write-Output $line
}
