# Run after Build-VB.ps1. Exercise the compiled geometry check without starting the GUI.
$ErrorActionPreference = 'Stop'
$assembly = [Reflection.Assembly]::LoadFrom((Resolve-Path "$PSScriptRoot/../Source/bin/VBOnly/StaxRip.exe"))
$type = $assembly.GetType('StaxRip.DirectInput', $true)
$check = $type.GetMethod('CheckMpgGeometry', [Reflection.BindingFlags]'NonPublic,Instance')

function Test-MpgGeometry($width, $height, $sar, $expected, $probeWidth = $width, $format = 'yuv420p') {
    $inputSpec = [Activator]::CreateInstance($type)
    $inputSpec.width = $width
    $inputSpec.height = $height
    $info = [Collections.Generic.Dictionary[string,string]]::new()
    $info['width'] = "$probeWidth"
    $info['height'] = "$height"
    $info['pix_fmt'] = $format
    $info['sample_aspect_ratio'] = $sar
    $accepted = $check.Invoke($inputSpec, @($info))
    if ($accepted -ne $expected -or ($accepted -and "$($inputSpec.sarX):$($inputSpec.sarY)" -ne $sar)) {
        throw "Unexpected result for ${width}x$height, SAR $sar, probe width $probeWidth, $format"
    }
}

Test-MpgGeometry 1920 1080 '1:1' $true
Test-MpgGeometry 720 576 '16:15' $true
Test-MpgGeometry 720 576 '64:45' $true
Test-MpgGeometry 704 576 '12:11' $true
Test-MpgGeometry 962 542 '1:1' $true
Test-MpgGeometry 540 960 '1:1' $true
Test-MpgGeometry 0 576 '1:1' $false
Test-MpgGeometry 721 576 '1:1' $false
Test-MpgGeometry 720 575 '1:1' $false
Test-MpgGeometry 720 576 '1:1' $false 704
Test-MpgGeometry 720 576 '1:1' $false 720 'yuv422p'
foreach ($sar in 'N/A', '0:1', '1:0', '-1:1', '1:2:3', '99999999999:1') {
    Test-MpgGeometry 720 576 $sar $false
}
Write-Output 'MPG geometry tests passed'

$rateCheck = $type.GetMethod('CheckMpgRate', [Reflection.BindingFlags]'NonPublic,Instance')
$timeCheck = $type.GetMethod('TimeCodeFrame', [Reflection.BindingFlags]'NonPublic,Instance')
function Test-MpgRate([string]$rate, [double]$reported, [bool]$expected, [string]$average = $rate) {
    $spec = [Activator]::CreateInstance($type)
    $accepted = $rateCheck.Invoke($spec, @($rate, $average, $reported))
    if ($accepted -ne $expected -or ($accepted -and "$($spec.num)/$($spec.den)" -ne $rate)) {
        throw "Unexpected rate result for $rate, $average, $reported"
    }
}

Test-MpgRate '24000/1001' 23.976 $true
Test-MpgRate '25/1' 25 $true '0/0'
Test-MpgRate '30000/1001' 29.970 $true
Test-MpgRate '60000/1001' 59.940 $true
Test-MpgRate '30/1' 29.97 $false
Test-MpgRate '30/1' 30 $false '24000/1001'
Test-MpgRate '0/0' 25 $false
Test-MpgRate 'N/A' 25 $false

function Test-MpgTime([int]$num, [int]$den, [int]$minute, [int]$frame, [bool]$drop, [int]$expected) {
    $spec = [Activator]::CreateInstance($type)
    $spec.num = $num
    $spec.den = $den
    $index = $timeCheck.Invoke($spec, @(0, $minute, 0, $frame, $drop))
    if ($index -ne $expected) { throw "Timecode for $num/$den returned $index, expected $expected" }
}

Test-MpgTime 24000 1001 1 0 $false 1440
Test-MpgTime 30000 1001 1 0 $false 1800
Test-MpgTime 30000 1001 1 0 $true -1
Test-MpgTime 30000 1001 1 2 $true 1800
Test-MpgTime 30000 1001 10 0 $true 17982
Test-MpgTime 60000 1001 1 4 $true 3600
Test-MpgTime 60000 1001 10 0 $true 35964
Test-MpgTime 25 1 1 0 $true -1
Test-MpgTime 25 1 0 25 $false -1
Write-Output 'MPG rate and timecode tests passed'
