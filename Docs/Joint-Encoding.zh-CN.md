# StaxRip devx 多版本联合编码

## 批量添加

1. 使用与主程序前三段版本匹配的完整 x64 运行环境。联合编码脚本已嵌入 StaxRip.exe，运行时调用 Apps 内的 Python、VapourSynth 和编码器。保留原模板需要的插件、字体、QAAC 组件和封装工具。
2. 在模板目录选择以 `_All` 或 `_Grp` 结尾的模板，再按原来的批量方式添加文件。标记不区分大小写。两个标记作用相同。
3. 例如 `Vap_All.srip` 会匹配同目录的 `VapQ1_SD.srip`、`VapQ2_HD.srip` 等。沿用原来的前缀匹配规则，支持 .srip 和 .sripHide，排除其他入口模板。请将无关的同前缀模板放在其他目录。
4. 每个源文件单独生成一个组。Jobs 里同组显示相同的 [Joint xxxxxx]。任务名称、顺序和勾选状态仍可独立管理。即使按模板重新排序，队列也会在遇到第一个勾选的组员时收集同组全部已勾选任务。
5. 单个模板照常添加为普通任务。旧队列保持原状。选中同一源文件的多个任务后使用右键菜单 Group for Joint Encoding 或 Ctrl+G。选中要移出的任务后使用 Ungroup 或 Ctrl+Shift+G。仅剩一个勾选任务时按普通任务执行。

## 模板读取方式

推荐直接选择 VapourSynth 的 Source → AutoSource。也可以把 Source 滤镜换成以下一行。

```python
clip = AutoSource(r"%source_file%")
```

若要优先使用 FFmpeg 顺序解码，可改为下列写法。两种入口均支持 `$FILE` 和 `%source_file%`。

```python
clip = DirectSource(r"$FILE")
```

这两个函数由 StaxRip 在生成脚本时展开。仅把这行放在 Source 滤镜里。默认回退索引为源文件完整路径加 `.ffindex`，例如 `D:\Videos\A.mpg.ffindex`。可以显式指定 `clip = AutoSource(r"$FILE", cachefile=r"$FILE.custom.ffindex")`。直接读取时不使用该参数。

- 单档选相应版本模板即可，使用 x264 或 NVEnc 的多档任务仍可用 `_All` 或 `_Grp`。批量入口读取各子模板的设置，请在每个实际输出模板里选择相同的 Source。
- 打包的 Auto- 和 Direct- 模板由原始模板另存而来。导入其中一套的所有文件到同一模板目录即可。两套保留同样的目标文件命名，不要对同一个源同时提交两套。
- 兼容旧的 `_Direct` 入口与 Jobs → Group for Direct Source。它们可让原 FFMS2 模板请求顺序解码。原模板不加标记时继续使用原滤镜，切换回去可用于重试。
- AutoSource 对固定帧率 MOV / MP4 / M4V 优先用 LibavSMASHSource 读取容器样本表。DirectSource 优先用 FFmpeg 顺序解码。两个入口对可识别的固定帧率 MPG、MKV、AVI、MXF、WebM 可用顺序解码。
- 顺序路径需要单视频轨、可靠的帧数和帧率、支持的平面 YUV 格式（4:2:0、4:2:2 或 4:4:4，8/10/12 位）。保留源位深，再按模板处理为逐行 4:2:0 8/10 位。MPG 目前针对 1080 25p/50i 方形像素的 MPEG-2 PS，利用首帧时间码与末尾最多 8 MiB 的视频包检查末组图像。
- TS、M2TS、已识别的 VFR、参数不可靠、裁剪区间、自动裁边和压缩测试等不使用顺序解码。预检不通过时可回退 FFMS2。随机定位的预览也可能建立索引。实际解码发生帧数不符、解码错误或超出缓存的跳转时停止任务，避免截尾或补帧。此时可用普通 FFMS2 模板重试。
- 每轮视频只解码一次，两遍编码仍需读两次。音频提取独立于视频索引。源内单轨 16 位 PCM 在适用时可随第一轮提取为共享临时 WAV，第二轮转音频、封装单遍版本。模板或容器预先分离音频时可能另读源文件。

### 查看日志

在每个任务的 `Actual video source` 段查看 `Reader:`。FFmpeg sequential 表示无视频索引的顺序解码，LibavSMASHSource 表示使用容器样本表，FFMS2 表示索引路径。回退时查看 `Fallback reason` 和 `Index`。标有 `fallback script only` 的脚本只供回退及预览使用。顺序解码的进程日志每轮还会记录 `Direct Source verified ... frames`。源位深、送给编码器的位深和最终编码档次分别查看 Source depth、encoder input、Output Info。

## 模板与位深

- ProRes MOV 可选用 LibavSMASHSource。原模板明确指定 FFMS2 时仍使用 FFMS2。普通模式的 MPG 继续用 FFMS2，建议各模板的 cachefile 都指向 %source_file%.ffindex。
- MediaInfo 未提供源位深时，读入后从源帧服务器补全。原来缺位深的 ProRes 在 x264 默认 8 位交付时仍转换为 8 位。显式转换设置优先。NVEnc 的输出位深仍由编码器设置决定，可从日志 Input Info 与 Output Info 分别核对输入、输出。
- 任务间请使用不同成品路径和视频中间文件路径，推荐沿用分档临时目录。多个任务共用临时目录时保留临时文件，避免清理其他任务仍需使用的文件。

## 处理与故障排查

- 适用于单源 VapourSynth 项目，支持标准 FFMS2 和 LibavSMASHSource 脚本，以及 x264 单遍、两遍和 NVEnc 脚本输入。脚本的输出应是逐行 4:2:0 8 位或 10 位，时长一致，帧率相同或相差一倍。每档保留各自的滤镜、字幕、音频和封装配置。
- 各档使用独立临时目录时，第一轮共享视频帧，同时按队列顺序处理各档音频。第二轮只运行需要第二遍的编码器，此时已完成视频和音频的单遍任务可先封装、校验并移出队列。例如 SD、HD 运行 x264 第二遍时，BD、XD 依次封装。若音频处理较慢，封装会等待音频完成。
- 组内有任务共用临时目录时，视频仍可联合编码，音频和封装留到视频全部完成后逐个处理。视频共享不代表整份文件只发生两次物理读取。
- 可在各档日志中查找 Joint audio during video encoding。各任务的 Job Complete 从同一组的开始时间起算，比较总耗时请看最后一档完成时间，不能把各档耗时相加。
- 日志 Shared video input 表示实际使用了联合编码。输入参数不一致、脚本不支持、分块、部分裁剪和自定义命令等情况可能按普通任务运行。查看 Serial fallback 或 Using serial encoding，或检查是否只有普通 Video encoding 日志。
- 开始时会取消本次组员的勾选。联合编码失败或中止时，未成功完成的任务会保留在队列中，检查日志后重新勾选即可。已成功封装的任务按照原有机制移出队列。可以解组后单独重试。停止当前视频编码会影响整组。中止时可能留下 joint- 前缀的临时文件。
- 每个编码器的控制台输出写在视频中间文件旁的 .pass1.log 或 .pass2.log。任务清理临时目录时这些文件也可能被清理。不要在多个 StaxRip 实例中同时启动同一队列。
