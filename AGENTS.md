# StaxRip 本地开发

## 默认编译方式

日常开发只修改 VB.NET 主程序。修改主程序或合并上游代码后，默认在仓库根目录执行以下命令验证编译，除非用户另有要求。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Build-VB.ps1
```

- 该脚本仅重建 `Source\StaxRip.vbproj`，配置为 Release x64，目标为 .NET Framework 4.8。不要用 `Source\Build.ps1` 或整个解决方案代替日常编译。
- 检查退出码、`Source\obj\VBOnly-build.log` 末尾的错误和警告数量，以及 `Source\bin\VBOnly\StaxRip.exe` 的版本。保留原有 `Source\bin\StaxRip.exe` 和用户设置。
- 编译成功仅验证构建。报告时区分编译、读帧测试和实际转码。部署时使用与上游版本匹配的官方完整运行环境，`VBOnly` 目录本身不含完整运行环境。

## devx 版本号

主程序前三段沿用上游版本。每次编译由 Source\StaxRip.vbproj 的 GenerateStaxRipVersion 按本机日期 yyyyMMdd 取后五位作为第四段，例如 20261228 对应 2.52.6.61228。不要沿用固定值 333，也不要在 AssemblyInfo.vb 重复声明版本。合并上游时同步 StaxRipBaseVersion。

产品版本和窗口标题始终保留后五位。若超过 VB 编译器允许的 65534，程序集和文件的数字版本第四段改用 MMdd，数字字段会省略前导零。

## 缺少依赖时

复用 Windows 自带的 `Framework64\v4.0.30319\MSBuild.exe`。无需为日常 VB 编译安装 Visual Studio IDE、C++ 工具链或 Windows SDK。

`Source\packages` 不受 Git 跟踪。若缺失，从 NuGet 恢复 `Source\packages.config` 中的依赖，并按 `Build-VB.ps1` 中的版本和目录解压以下两个 NuGet 包到 `Source\packages`。脚本当前使用 `Microsoft.Net.Compilers.Toolset` 4.14.0 和 `Microsoft.NETFramework.ReferenceAssemblies.net48` 1.0.3。检查编译器目录中的 `vbc.exe` 和引用目录中的 `mscorlib.dll`。

## FrameServer.dll

日常复用已有 x64 DLL。同步上游时检查 FrameServer 源码、VB 调用接口和 VapourSynth 目录变化。需要更新时，从 [StaxRip 官方发布页](https://github.com/staxrip/staxrip/releases) 选取与上游基础版本匹配的 x64 包，优先复用已校验的本地包。忽略 devx 自定义的第四段版本号。

核对官方 SHA-256，备份已有 DLL，再将包内根目录的 `FrameServer.dll` 放到 `Source\bin` 和 `Source\bin\VBOnly`，核对两份文件的哈希。使用匹配的官方运行环境测试 AviSynth 和 VapourSynth 连续打开、读取首尾帧及释放。不要将二进制文件、发布包或本机设置提交到 Git。
