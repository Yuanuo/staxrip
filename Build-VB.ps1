$ErrorActionPreference='Stop'
$src = Join-Path $PSScriptRoot 'Source'
$compiler = "$src\packages\microsoft.net.compilers.toolset.4.14.0\tasks\net472"
$refs = "$src\packages\microsoft.netframework.referenceassemblies.net48.1.0.3\build"
New-Item -ItemType Directory -Force -Path "$src\obj" | Out-Null
& "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\MSBuild.exe" "$src\StaxRip.vbproj" /nologo /tv:4.0 /v:minimal /clp:Summary /fl "/flp:logfile=$src\obj\VBOnly-build.log;verbosity=normal" `
    /t:Rebuild /p:Configuration=Release /p:Platform=x64 `
    "/p:VbcToolPath=$compiler" "/p:TargetFrameworkRootPath=$refs\" "/p:FrameworkPathOverride=$refs\.NETFramework\v4.8" `
    /p:BaseIntermediateOutputPath=obj\VBOnly\ /p:OutputPath=bin\VBOnly\
exit $LASTEXITCODE
