# Captures the full virtual screen to StressTest\Screenshots with a timestamped name.
param([string]$Label = 'milestone')

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

$root = 'C:\Users\wasim\Downloads\ClaudeComputer\StressTest'
$dir  = Join-Path $root 'Screenshots'
if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Force -Path $dir | Out-Null }

$safe  = ($Label -replace '[^A-Za-z0-9_-]', '_')
$stamp = (Get-Date).ToString('yyyyMMdd_HHmmss')
$path  = Join-Path $dir ("{0}__{1}.png" -f $stamp, $safe)

# Never clobber: if the same second collides, add a counter suffix.
$n = 1
while (Test-Path $path) {
    $path = Join-Path $dir ("{0}__{1}_{2}.png" -f $stamp, $safe, $n)
    $n++
}

$vs  = [System.Windows.Forms.SystemInformation]::VirtualScreen
$bmp = New-Object System.Drawing.Bitmap($vs.Width, $vs.Height)
$g   = [System.Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen($vs.Left, $vs.Top, 0, 0, $bmp.Size)
$bmp.Save($path, [System.Drawing.Imaging.ImageFormat]::Png)
$g.Dispose()
$bmp.Dispose()

$line = "[{0}] SCREENSHOT saved: {1}" -f (Get-Date).ToString('yyyy-MM-dd HH:mm:ss'), $path
Add-Content -Path (Join-Path $root 'activity_log.txt') -Value $line -Encoding utf8
Write-Output $path
