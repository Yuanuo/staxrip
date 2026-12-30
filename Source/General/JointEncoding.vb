Imports System.Text.RegularExpressions
Imports System.Web.Script.Serialization

' Keep the global StaxRip project on the UI thread. Only the VS graph and
' encoder command lines cross the process boundary.
Public Class JointEncoding
    <ThreadStatic> Friend Shared Probe As DirectInput

    Friend Shared Sub LogReader(input As DirectInput)
        Dim filter = p.Script.GetFilter("Source")
        Dim mode = SourceRoute.Mode(filter?.Script)
        Dim script = If(p.Script.IsVapourSynth, SourceRoute.Resolve(filter?.Script), "")
        Log.WriteHeader("Actual video source")
        Log.WriteLine("Requested: " & If(mode = "", filter?.Name, mode))
        If input IsNot Nothing Then
            Log.WriteLine($"Reader: FFmpeg sequential | no video index | {input.pixel} | {input.frames} frames | {input.num}/{input.den} fps | SAR {input.sarX}:{input.sarY}")
            If input.wave IsNot Nothing Then Log.WriteLine("Audio: PCM extracted during first video pass")
        ElseIf script.Contains("core.lsmas.LibavSMASHSource(") Then
            Log.WriteLine("Reader: LibavSMASHSource | container sample table | no external video index")
        ElseIf script.Contains("core.ffms2.Source(") Then
            Log.WriteLine("Reader: FFMS2 | indexed" & If(mode = "", "", " | fallback"))
            If mode <> "" Then
                Dim reason = If(p.Script.NativeFailurePath = p.SourceFile, "LibavSMASHSource failed to open the source",
                    If(p.SourceFile.Ext.EqualsAny("ts", "mts", "m2ts"), "transport stream",
                    If(p.SourceFrameRateMode = "VFR", "variable frame rate", "unsupported input, filter settings or worker preflight")))
                Log.WriteLine("Fallback reason: " & reason)
            End If
            Dim cache = Regex.Match(Macro.Expand(script), "cachefile\s*=\s*r?[""']([^""']+)")
            If cache.Success Then Log.WriteLine("Index: " & cache.Groups(1).Value)
        Else
            Log.WriteLine("Reader: " & filter?.Name)
        End If
        Log.WriteLine($"Source depth: {p.SourceScript.Info.BitDepth} bit | encoder input: {p.Script.Info.BitDepth} bit")
    End Sub

    Public Shared Function IsDirect(name As String) As Boolean
        Return name IsNot Nothing AndAlso name.EndsWith("_direct", StringComparison.OrdinalIgnoreCase)
    End Function

    Public Shared Function IsFamily(name As String) As Boolean
        Return name IsNot Nothing AndAlso (name.EndsWith("_all", StringComparison.OrdinalIgnoreCase) OrElse
               name.EndsWith("_grp", StringComparison.OrdinalIgnoreCase) OrElse IsDirect(name))
    End Function

    Public Shared Function SameSource(entries As Job(), Optional checkSupport As Boolean = False) As Boolean
        Dim source As String = Nothing
        For Each entry In entries
            If Not File.Exists(entry.Path) Then Return False
            Dim proj = SafeSerialization.Deserialize(New Project, entry.Path)
            If checkSupport AndAlso (Not proj.Script.IsVapourSynth OrElse TypeOf proj.VideoEncoder.Muxer Is NullMuxer OrElse
                Not (TypeOf proj.VideoEncoder Is NVEnc OrElse TypeOf proj.VideoEncoder Is x264Enc)) Then Return False
            If proj.SourceFiles Is Nothing OrElse proj.SourceFiles.Count <> 1 Then Return False
            Dim path = IO.Path.GetFullPath(proj.SourceFiles(0))
            If source IsNot Nothing AndAlso Not String.Equals(source, path, StringComparison.OrdinalIgnoreCase) Then Return False
            source = path
        Next
        Return entries.Length > 1
    End Function

    Public Shared Function Members(active As Job()) As Job()
        Dim id = active(0).JointId
        If Not String.IsNullOrEmpty(id) Then
            Dim group = active.Where(Function(j) j.JointId = id).ToArray()
            If group.Length > 1 AndAlso SameSource(group, True) Then Return group
        End If
        Return {active(0)}
    End Function

    Private Class PreparedJob
        Public Entry As Job
        Public Project As Project
        Public ProjectPath As String
        Public Output As String
        Public ReadOnly StageId As String = Guid.NewGuid().ToString("N")
        Public Target As String
        Public Plan As Object
        Public TwoPass As Boolean
        Public SharedFolder As Boolean
        Public AudioDone As Boolean
        Public Handled As Boolean
        Public Input As DirectInput
    End Class

    Friend Shared Function ResolveQueueDepth(setting As Integer, ramBytes As ULong) As Integer
        If setting >= 1 AndAlso setting <= 32 Then Return setting
        Dim gib = Math.Round(ramBytes / 1073741824.0)
        Return If(gib <= 16, 4, If(gib <= 32, 8, 16))
    End Function

    Private Shared Function Capture(item As PreparedJob, direct As DirectInput, depth As Integer, autoDepth As Boolean) As Object
        Dim enc = p.VideoEncoder
        If Not p.Script.IsVapourSynth OrElse Not g.CanEncodeVideo() OrElse enc.CanChunkEncode() OrElse
           TypeOf enc.Muxer Is NullMuxer OrElse p.Ranges.Count > 0 Then Return Nothing
        Dim script = File.ReadAllText(p.Script.Path)
        If Not Regex.IsMatch(script, "core\.(ffms2\.Source|lsmas\.LibavSMASHSource)\(") Then Return Nothing

        Dim commands As New List(Of String)
        If TypeOf enc Is x264Enc Then
            Dim x = DirectCast(enc, x264Enc).Params
            If x.Mode.Value = x264RateMode.ThreePass OrElse x.Seek.Value <> 0 OrElse x.Frames.Value <> 0 Then Return Nothing
            For pass = 1 To If(x.Mode.Value = x264RateMode.TwoPass, 2, 1)
                commands.Add(x.GetArgs(pass, 0, 0, Nothing, p.Script, enc.OutputPath, True, True, True))
            Next
        ElseIf TypeOf enc Is NVEnc Then
            Dim nv = DirectCast(enc, NVEnc).Params
            If nv.Decoder.ValueText <> "avs" OrElse Not String.IsNullOrEmpty(nv.DolbyVisionRpu.Value) Then Return Nothing
            commands.Add(nv.BuildCommandLine(True, True, True))
        Else
            Return Nothing
        End If
        If commands.Any(Function(cmd) cmd.Contains("|")) Then Return Nothing
        item.TwoPass = commands.Count = 2
        Dim info = p.Script.Info
        Return New With {.direct = direct, .script = script, .path = p.Script.Path, .commands = commands, .output = enc.OutputPath,
                         .queueDepth = depth, .queueAuto = autoDepth,
                         .stageId = item.StageId, .encoder = If(TypeOf enc Is NVEnc, "NVEncC", "x264"),
                         .frames = info.FrameCount, .width = info.Width, .height = info.Height,
                         .num = info.FrameRateNum, .den = info.FrameRateDen}
    End Function

    Public Shared Sub Run(group As Job())
        Dim jobs = JobManager.GetJobs()
        For Each entry In group
            jobs.Single(Function(j) j.Path = entry.Path AndAlso j.Active AndAlso j.JointId = entry.JointId).Active = False
        Next
        JobManager.SaveJobs(jobs)

        Dim started = DateTime.Now
        Dim prepared As New List(Of PreparedJob)
        Dim targets As New HashSet(Of String)(StringComparer.OrdinalIgnoreCase)
        Dim joint = File.Exists(Package.Python.Path)
        Dim setting = s.JointQueueDepth
        Dim autoDepth = setting < 1 OrElse setting > 32
        Dim depth = ResolveQueueDepth(setting, If(autoDepth, My.Computer.Info.TotalPhysicalMemory, 0UL))
        Dim direct As DirectInput = Nothing
        Try
            If joint Then direct = DirectInput.Create(group)
            For Each entry In group
                Try
                    Probe = direct
                    If Not g.MainForm.OpenProject(entry.Path, False) OrElse Not g.PrepareJob(entry.Path) Then Throw New AbortException
                Finally
                    Probe = Nothing
                End Try
                If Not targets.Add(Path.GetFullPath(p.TargetFile)) OrElse Not targets.Add(Path.GetFullPath(p.VideoEncoder.OutputPath)) Then
                    Throw New ErrorAbortException("Joint encoding", "Output paths overlap. Ungroup these jobs or change their targets.")
                End If
                Dim item As New PreparedJob With {.Entry = entry, .Project = p, .ProjectPath = g.ProjectPath,
                                                  .Output = p.VideoEncoder.OutputPath, .Target = p.TargetFile,
                                                  .Input = direct}
                item.Plan = Capture(item, direct, depth, autoDepth)
                prepared.Add(item)
                If item.Plan Is Nothing Then
                    joint = False
                ElseIf Not p.VideoEncoder.BeforeEncoding() Then
                    Throw New AbortException
                End If
            Next

            For Each item In prepared
                item.SharedFolder = prepared.Any(Function(other) other IsNot item AndAlso
                    String.Equals(other.Project.TempDir, item.Project.TempDir, StringComparison.OrdinalIgnoreCase))
            Next
            If joint Then joint = Encode(prepared, started, direct)

            For Each item In prepared
                If Not item.Handled Then Finish(item, joint, started)
            Next
        Catch ex As SkipException
            ProcController.Aborted = False
        Catch ex As ErrorAbortException
            Log.Save()
            g.RaiseAppEvent(ApplicationEvent.AfterJobFailed)
            g.ShowException(ex, Nothing, Nothing, s.ErrorMessageTimeout)
            ProcController.Aborted = False
        Finally
            If File.Exists(direct?.wave) Then File.Delete(direct.wave)
        End Try
    End Sub

    Private Shared Sub Restore(item As PreparedJob)
        If Not g.MainForm.OpenProject(item.Project, item.ProjectPath, False) OrElse
            item.Target <> p.TargetFile OrElse item.Output <> p.VideoEncoder.OutputPath Then
            Throw New ErrorAbortException("Joint encoding", "Project changed during preparation: " & item.Entry.Name)
        End If
    End Sub

    Private Shared Sub Finish(item As PreparedJob, joint As Boolean, started As DateTime)
        Restore(item)
        If Not joint AndAlso item.Input IsNot Nothing Then
            ' Re-query the real source on serial fallback, never reuse probe metadata.
            p.Script.LastCode = Nothing
            p.Script.Synchronize()
            If p.Script.Error <> "" Then Throw New ErrorAbortException("Source filter", p.Script.Error)
        End If
        Log.WriteHeader(If(String.IsNullOrEmpty(item.Entry.JointId), "Single encoding", "Joint encoding " & item.Entry.JointId))
        Log.WriteLine(If(joint, "Video worker", "Using serial encoding for incompatible jobs"))
        If item.Input IsNot Nothing Then LogReader(If(joint, item.Input, Nothing))
        If item.Entry.DirectSource AndAlso item.Input Is Nothing Then Log.WriteLine("Sequential reader unavailable, using template source")
        If joint Then
            For Each pass In {1, 2}
                Dim passLog = item.Output & $".pass{pass}.log"
                If File.Exists(passLog) AndAlso File.GetLastWriteTime(passLog) >= started Then
                    Log.WriteLine(File.ReadLines(passLog).Where(
                        Function(line) line.StartsWith("encoded ") OrElse line.StartsWith("encode time ") OrElse
                            line.StartsWith("Input Info") OrElse line.StartsWith("Output Info") OrElse
                            line.StartsWith("GPU ") OrElse line.StartsWith("NVENC / CUDA") OrElse
                            line.StartsWith("Feed pass ") OrElse line.Contains(" --")).Join(BR))
                End If
            Next
        End If
        g.ProcessJob(item.Entry.Path, prepared:=True, videoDone:=joint, started:=started,
                     allowCleanup:=Not item.SharedFolder, audioDone:=item.AudioDone)
        item.Handled = True
    End Sub

    ' Run project-dependent operations on the calling thread. The reader thread
    ' only signals pass boundaries. Exit 42 before pass 1 leaves audio untouched.
    Private Shared Sub Pipeline(proc As Proc, items As List(Of PreparedJob), started As DateTime, wave As String)
        Dim stage As Integer
        AddHandler proc.OutputDataReceived,
            Sub(line)
                If line = "JOINT_PASS=1" Then Threading.Interlocked.Exchange(stage, 1)
                If line = "JOINT_PASS=2" Then Threading.Interlocked.Exchange(stage, 2)
            End Sub
        proc.WhileRunning =
            Sub()
                While Threading.Volatile.Read(stage) < If(wave Is Nothing, 1, 2)
                    If proc.Process.WaitForExit(200) Then Return
                End While
                For Each item In items
                    If proc.Process.HasExited Then Return
                    Restore(item)
                    If wave IsNot Nothing Then DirectInput.BindAudio(wave)
                    Log.WriteHeader("Joint audio during video encoding")
                    g.ProcessJointAudio()
                    item.AudioDone = True
                Next
                If Not items.Any(Function(i) i.TwoPass) OrElse items.All(Function(i) i.TwoPass) Then Return
                While Threading.Volatile.Read(stage) < 2
                    If proc.Process.WaitForExit(200) Then Return
                End While
                For Each item In items
                    If proc.Process.HasExited Then Return
                    If Not item.TwoPass Then Finish(item, True, started)
                Next
            End Sub
    End Sub

    Private Shared Function Encode(items As List(Of PreparedJob), started As DateTime, direct As DirectInput) As Boolean
        ' Keep the worker, plan and process log with a job that finishes last.
        Dim separate = Not items.Any(Function(i) i.SharedFolder)
        Dim owner = If(separate, If(items.FirstOrDefault(Function(i) i.TwoPass), items.Last()), items.Last())
        Dim prefix = Path.Combine(owner.Project.TempDir, "joint-" & Guid.NewGuid().ToString("N"))
        Dim worker = prefix & ".py"
        Dim plan = prefix & ".json"
        If direct IsNot Nothing Then
            For Each item In items
                If item.Project.AudioTracks.Any(Function(t) DirectInput.UsesPCM(t.AudioProfile, direct.source)) Then
                    direct.wave = prefix & ".wav"
                End If
            Next
        End If
        Try
            Using stream = GetType(JointEncoding).Assembly.GetManifestResourceStream("StaxRip.JointEncoder.py")
                Using dest = File.Create(worker)
                    stream.CopyTo(dest)
                End Using
            End Using
            File.WriteAllText(plan, New JavaScriptSerializer().Serialize(items.Select(Function(i) i.Plan).ToArray()))
            Using proc As New Proc
                proc.Project = owner.Project
                If separate Then Pipeline(proc, items, started, direct?.wave)
                proc.Header = If(direct Is Nothing, "Joint video encoding", "Direct Source encoding") & " (" & items.Count & " outputs)"
                proc.File = Package.Python.Path
                proc.Arguments = "-I -B -u " & worker.Escape & " " & plan.Escape
                proc.IntegerPercentOutput = True
                proc.HasEncoderChildren = True
                proc.Priority = s.EncoderProcessPriority
                proc.AllowedExitCodes = {0, 42}
                proc.Start()
                If proc.ExitCode = 0 AndAlso direct?.wave IsNot Nothing Then
                    For Each item In items
                        If item.AudioDone Then Continue For
                        Restore(item)
                        DirectInput.BindAudio(direct.wave)
                        If separate Then
                            g.ProcessJointAudio()
                            item.AudioDone = True
                        End If
                    Next
                End If
                Return proc.ExitCode = 0
            End Using
        Finally
            ' A forced stop bypasses Python's finally block. Only remove this run's
            ' unpublished files, never a branch already completed in pass one.
            For Each item In items
                CleanupStagedOutput(item.Output, item.StageId)
            Next
            File.Delete(worker)
            File.Delete(plan)
        End Try
    End Function

    Private Shared Sub CleanupStagedOutput(output As String, stageId As String)
        Dim staged = Path.Combine(Path.GetDirectoryName(output), "joint-" & stageId & Path.GetExtension(output))
        For attempt = 1 To 20
            Try
                If File.Exists(staged) Then File.Delete(staged)
                Return
            Catch ex As IOException When attempt < 20
                Threading.Thread.Sleep(100)
            Catch ex As Exception When TypeOf ex Is IOException OrElse TypeOf ex Is UnauthorizedAccessException
                Log.WriteLine("Could not remove incomplete video: " & staged & BR & ex.Message)
                Return
            End Try
        Next
    End Sub
End Class

' Template syntax is lowered before plugin discovery, including the SourceScript used for probing.
Friend Class SourceRoute
    ' A single job has no sequential Python reader. Prefer the MOV sample table for DirectSource too.
    Public Shared Property SingleJob As Boolean

    Public Shared Function PreferNative(request As String) As Boolean
        Return request = "AutoSource" OrElse (SingleJob AndAlso request = "DirectSource")
    End Function

    Private Const CallPattern As String = "(?m)^[ \t]*clip\s*=\s*(AutoSource|DirectSource)\s*\("

    Public Shared Function Mode(script As String) As String
        Return Regex.Match(If(script, ""), CallPattern).Groups(1).Value
    End Function

    Public Shared Function Resolve(script As String) As String
        Dim request = Mode(script)
        If request = "" Then Return If(script, "")
        Dim native = PreferNative(request) AndAlso Not String.IsNullOrEmpty(p.SourceFile) AndAlso
                     p.Script.NativeFailurePath <> p.SourceFile AndAlso p.SourceFile.Ext.EqualsAny("mov", "mp4", "m4v") AndAlso
                     File.Exists(Package.LSmashWorks.Path) AndAlso MediaInfo.GetVideo(p.SourceFile, "FrameRate_Mode") <> "VFR"
        Const args As String = "[ \t]*[rR]?[""'](?:%source_file%|\$FILE)[""'][ \t]*(?:,[ \t]*cachefile[ \t]*=[ \t]*(?<cache>[rR]?""[^""\r\n]*""|[rR]?'[^'\r\n]*')[ \t]*)?\)"
        Return Regex.Replace(script, CallPattern & args,
            Function(m)
                If native Then
                    Dim line = "clip = core.lsmas.LibavSMASHSource(r""%source_file%"")"
                    ' Some MOV files lack a pasp atom. FFMS reports square pixels while L-SMASH returns 0:1.
                    If MediaInfo.GetVideo(p.SourceFile, "PixelAspectRatio") = "1.000" Then
                        line &= BR & "clip = clip.std.SetFrameProps(_SARNum=1, _SARDen=1)"
                    End If
                    Return line
                End If
                Dim cache = If(m.Groups("cache").Success, m.Groups("cache").Value.Replace("$FILE", "%source_file%"), "r""%source_file%.ffindex""")
                Return "clip = core.ffms2.Source(r""%source_file%"", cachefile=" & cache & ")"
            End Function)
    End Function
End Class

Friend Class DirectInput
    Public source, ffmpeg, wave As String
    Public width, height, frames, field As Integer
    Public num, den As Integer
    Public pixel As String = "yuv420p"
    Public vsFormat As String = "YUV420P8"
    Public sarX As Integer = 1
    Public sarY As Integer = 1
    Public props As New Dictionary(Of String, Integer)

    Private Shared Function ProbeVideo(path As String, fields As String) As Dictionary(Of String, String)
        Dim info As New Dictionary(Of String, String)
        Dim output = ProcessHelp.GetConsoleOutput(Package.ffprobe.Path, $"-v error -select_streams v:0 -show_entries stream={fields} -of default=nw=1 {path.Escape}")
        For Each line In output.Split({Convert.ToChar(13), Convert.ToChar(10)}, StringSplitOptions.RemoveEmptyEntries)
            Dim pair = line.Split("="c)
            If pair.Length = 2 Then info(pair(0)) = pair(1)
        Next
        If fields.Split(","c).Any(Function(k) Not info.ContainsKey(k)) Then Return Nothing
        Return info
    End Function

    Private Shared Function ProbeContainer(path As String) As DirectInput
        If Not path.Ext.EqualsAny("mov", "mp4", "m4v", "mkv", "avi", "mxf", "webm") OrElse
           Not File.Exists(Package.ffprobe.Path) OrElse MediaInfo.GetVideo(path, "Rotation").ToDouble <> 0 Then Return Nothing
        Const fields = "width,height,pix_fmt,sample_aspect_ratio,nb_frames,r_frame_rate,avg_frame_rate,field_order,color_space,color_range,color_transfer,color_primaries,chroma_location"
        Dim info = ProbeVideo(path, fields)
        If info Is Nothing Then Return Nothing
        Dim fmt = Regex.Match(info("pix_fmt"), "^yuv(420|422|444)p(10le|12le)?$")
        If Not fmt.Success OrElse info("r_frame_rate") <> info("avg_frame_rate") Then Return Nothing
        Dim fps = info("avg_frame_rate").Split("/"c)
        If fps.Length <> 2 OrElse fps(0).ToInt <= 0 OrElse fps(1).ToInt <= 0 Then Return Nothing
        Dim count = info("nb_frames").ToInt
        If count = 0 Then count = MediaInfo.GetVideo(path, "FrameCount").ToInt
        If count <= 0 Then Return Nothing
        Dim bits = If(fmt.Groups(2).Success, fmt.Groups(2).Value.Substring(0, 2), "8")
        Dim result As New DirectInput With {.source = path, .ffmpeg = Package.ffmpeg.Path, .frames = count,
            .num = fps(0).ToInt, .den = fps(1).ToInt, .pixel = info("pix_fmt"),
            .width = info("width").ToInt, .height = info("height").ToInt,
            .vsFormat = "YUV" & fmt.Groups(1).Value & "P" & bits}
        If result.width <= 0 OrElse result.height <= 0 Then Return Nothing
        Dim sar = info("sample_aspect_ratio").Split(":"c)
        If sar.Length = 2 AndAlso sar(0).ToInt > 0 AndAlso sar(1).ToInt > 0 Then
            result.sarX = sar(0).ToInt
            result.sarY = sar(1).ToInt
        End If
        Select Case info("field_order")
            Case "tt", "tb"
                result.field = 2
            Case "bb", "bt"
                result.field = 1
            Case "unknown"
                If MediaInfo.GetVideo(path, "ScanType") = "Interlaced" Then Return Nothing
        End Select
        Dim names = {"color_space", "color_primaries", "color_transfer", "chroma_location", "color_range"}
        Dim keys = {"_Matrix", "_Primaries", "_Transfer", "_ChromaLocation", "_Range"}
        Dim values = {"gbr bt709 unknown reserved fcc bt470bg smpte170m smpte240m ycgco bt2020nc bt2020c",
                      "reserved bt709 unknown reserved bt470m bt470bg smpte170m smpte240m film bt2020 smpte428 smpte431 smpte432",
                      "reserved bt709 unknown reserved gamma22 gamma28 smpte170m smpte240m linear log log_sqrt iec61966-2-4 bt1361e iec61966-2-1 bt2020-10 bt2020-12 smpte2084 smpte428 arib-std-b67",
                      "left center topleft top bottomleft bottom", "tv pc"}
        For i = 0 To keys.Length - 1
            Dim value = info(names(i))
            Dim index = Array.IndexOf(values(i).Split(" "c), value)
            If index >= 0 Then
                result.props(keys(i)) = index
            ElseIf Not value.EqualsAny("unknown", "unspecified") Then
                Return Nothing
            End If
        Next
        Return result
    End Function

    Public Shared Function Create(entries As Job()) As DirectInput
        Dim path As String = Nothing
        For Each entry In entries
            Dim proj = SafeSerialization.Deserialize(New Project, entry.Path)
            path = proj.SourceFiles(0)
            If Not Eligible(proj, path, entry.DirectSource) Then Return Nothing
        Next
        Return Inspect(path)
    End Function

    Public Shared Function Eligible(proj As Project, path As String, legacy As Boolean) As Boolean
        If Not proj.Script.IsVapourSynth OrElse proj.Ranges.Count > 0 OrElse
            proj.AutoCropMode <> AutoCropMode.Disabled OrElse proj.AutoCompCheck Then Return False
        Dim code = proj.Script.GetFilter("Source")?.Script
        Dim mode = SourceRoute.Mode(code)
        If mode = "AutoSource" AndAlso path.Ext.EqualsAny("mov", "mp4", "m4v") AndAlso File.Exists(Package.LSmashWorks.Path) Then Return False
        Return mode <> "" OrElse (legacy AndAlso If(code, "").Contains("core.ffms2.Source("))
    End Function

    Public Shared Function Inspect(path As String) As DirectInput
        If Not File.Exists(Package.ffmpeg.Path) Then Return Nothing
        If Not File.Exists(path) OrElse MediaInfo.GetVideo(path, "FrameRate_Mode") = "VFR" OrElse MediaInfo.GetVideoCount(path) <> 1 Then Return Nothing
        If Not path.Ext.EqualsAny("mpg", "mpeg") Then Return ProbeContainer(path)
        If MediaInfo.GetVideoCount(path) <> 1 OrElse MediaInfo.GetGeneral(path, "Format") <> "MPEG-PS" OrElse
           MediaInfo.GetVideo(path, "Format") <> "MPEG Video" OrElse MediaInfo.GetVideo(path, "Format_Version") <> "Version 2" OrElse
           MediaInfo.GetVideo(path, "ChromaSubsampling") <> "4:2:0" OrElse MediaInfo.GetVideo(path, "BitDepth") <> "8" Then Return Nothing
        Dim result As New DirectInput With {.source = path, .ffmpeg = Package.ffmpeg.Path,
            .width = MediaInfo.GetVideo(path, "Width").ToInt, .height = MediaInfo.GetVideo(path, "Height").ToInt,
            .frames = MediaInfo.GetVideo(path, "FrameCount").ToInt}
        If result.frames <= 0 OrElse Not File.Exists(Package.ffprobe.Path) Then Return Nothing
        Dim info = ProbeVideo(path, "width,height,pix_fmt,sample_aspect_ratio,r_frame_rate,avg_frame_rate")
        If info Is Nothing OrElse Not result.CheckMpgGeometry(info) Then Return Nothing
        If Not result.CheckMpgRate(info("r_frame_rate"), info("avg_frame_rate"),
                                   MediaInfo.GetVideo(path, "FrameRate").ToDouble) Then Return Nothing
        If MediaInfo.GetVideo(path, "ScanType") <> "Progressive" Then
            Select Case MediaInfo.GetVideo(path, "ScanOrder")
                Case "TFF"
                    result.field = 2
                Case "BFF"
                    result.field = 1
                Case Else
                    Return Nothing
            End Select
        End If
        If Not result.CheckTail(MediaInfo.GetVideo(path, "TimeCode_FirstFrame")) Then Return Nothing
        Return result
    End Function

    ' The raw pipe has no frame headers. Both readers must agree on the plane sizes.
    Private Function CheckMpgGeometry(info As Dictionary(Of String, String)) As Boolean
        If width <= 0 OrElse height <= 0 OrElse width Mod 2 <> 0 OrElse height Mod 2 <> 0 OrElse
           info("width").ToInt <> width OrElse info("height").ToInt <> height OrElse
           info("pix_fmt") <> "yuv420p" Then Return False

        ' Preserve the exact sample aspect ratio, including anamorphic sources.
        Dim sar = info("sample_aspect_ratio").Split(":"c)
        Dim x, y As Integer
        If sar.Length <> 2 OrElse Not Integer.TryParse(sar(0), x) OrElse Not Integer.TryParse(sar(1), y) OrElse
           x <= 0 OrElse y <= 0 Then Return False
        sarX = x
        sarY = y
        Return True
    End Function

    Private Function CheckMpgRate(rate As String, average As String, reported As Double) As Boolean
        ' Some MPEG-PS streams have no average. Never infer a rate from duration.
        If average <> "0/0" AndAlso average <> rate Then Return False
        Dim parts = rate.Split("/"c)
        Dim n, d As Integer
        If parts.Length <> 2 OrElse Not Integer.TryParse(parts(0), n) OrElse Not Integer.TryParse(parts(1), d) OrElse
           n <= 0 OrElse d <= 0 Then Return False
        ' MediaInfo reports three decimals. Keep the exact rational for the reader.
        If Not (Math.Abs(n / d - reported) <= 0.000501) Then Return False
        num = n
        den = d
        Return True
    End Function

    Private Function TimeCodeFrame(h As Integer, m As Integer, s As Integer, f As Integer, drop As Boolean) As Integer
        ' MPEG GOP timecodes use a six-bit frame number and nominal integer seconds.
        Dim nominal = Math.Round(num / den)
        If nominal < 1 OrElse nominal > 64 OrElse h >= 24 OrElse m >= 60 OrElse s >= 60 OrElse f >= nominal Then Return -1
        Dim minutes = h * 60 + m
        Dim index = (minutes * 60 + s) * CInt(nominal) + f
        If drop Then
            If (nominal <> 30 AndAlso nominal <> 60) OrElse CLng(num) * 1001 <> CLng(nominal) * 1000 * den Then Return -1
            Dim skipped = CInt(nominal) \ 15
            If minutes Mod 10 <> 0 AndAlso s = 0 AndAlso f < skipped Then Return -1
            index -= skipped * (minutes - minutes \ 10)
        End If
        Return index
    End Function

    ' MediaInfo can overcount an incomplete final GOP. Check the time code and
    ' picture headers near EOF. The decoder independently verifies the result.
    Private Function CheckTail(timeCode As String) As Boolean
        If Not Regex.IsMatch(If(timeCode, ""), "^[0-9]{2}:[0-9]{2}:[0-9]{2}[:;][0-9]{2}$") Then Return False
        Dim start = timeCode.Split(":"c, ";"c)
        Dim drop = timeCode.Contains(";")
        Dim first = TimeCodeFrame(start(0).ToInt, start(1).ToInt, start(2).ToInt, start(3).ToInt, drop)
        If first < 0 Then Return False
        Using file = IO.File.OpenRead(source)
            Dim size = CInt(Math.Min(file.Length, 8 * 1024 * 1024))
            file.Position = file.Length - size
            Dim packets = New BinaryReader(file).ReadBytes(size)
            Dim b(size - 1) As Byte
            Dim used = 0
            ' Reassemble only video PES payloads. PCM can contain start-code
            ' patterns, and a real picture header can span packet boundaries.
            Dim i = 0
            While i <= packets.Length - 9
                If packets(i) = 0 AndAlso packets(i + 1) = 0 AndAlso packets(i + 2) = 1 AndAlso
                   packets(i + 3) >= &HE0 AndAlso packets(i + 3) <= &HEF Then
                    Dim finish = i + 6 + CInt(packets(i + 4)) * 256 + packets(i + 5)
                    Dim payload = VideoPayload(packets, i + 6, finish)
                    If payload >= 0 AndAlso finish > payload Then
                        Buffer.BlockCopy(packets, payload, b, used, finish - payload)
                        used += finish - payload
                        i = finish
                        Continue While
                    End If
                End If
                i += 1
            End While
            Dim last = -1, count = 0
            For i = 0 To used - 8
                If b(i) <> 0 OrElse b(i + 1) <> 0 OrElse b(i + 2) <> 1 Then Continue For
                If b(i + 3) = &HB8 Then
                    Dim tc = (CInt(b(i + 4)) << 24) Or (CInt(b(i + 5)) << 16) Or (CInt(b(i + 6)) << 8) Or b(i + 7)
                    If (tc < 0) <> drop OrElse (tc And &H80000) = 0 Then Return False
                    last = TimeCodeFrame((tc >> 26) And 31, (tc >> 20) And 63, (tc >> 13) And 63, (tc >> 7) And 63, drop)
                    If last < 0 Then Return False
                    count = 0
                ElseIf b(i + 3) = 0 Then
                    Dim kind = (b(i + 5) >> 3) And 7
                    If kind >= 1 AndAlso kind <= 3 Then count += 1
                End If
            Next
            If last < first OrElse count = 0 OrElse Math.Abs(last - first + count - frames) > 2 Then Return False
            frames = last - first + count
            Return True
        End Using
    End Function

    Private Shared Function VideoPayload(data As Byte(), pos As Integer, finish As Integer) As Integer
        If finish > data.Length OrElse pos >= finish Then Return -1
        If (data(pos) And &HC0) = &H80 Then
            If pos + 3 > finish Then Return -1
            Return pos + 3 + data(pos + 2)
        End If
        ' MPEG-2 video can also be muxed with MPEG-1 PES headers.
        While pos < finish AndAlso data(pos) = &HFF
            pos += 1
        End While
        If pos < finish AndAlso (data(pos) And &HC0) = &H40 Then pos += 2
        If pos >= finish Then Return -1
        Select Case data(pos)
            Case &HF
                Return pos + 1
            Case &H20 To &H2F
                Return pos + 5
            Case &H30 To &H3F
                Return pos + 10
        End Select
        Return -1
    End Function

    Public Function ProbeScript(code As String) As String
        Const pattern = "(?m)^clip\s*=\s*core\.ffms2\.Source\([^\r\n]+"
        If Regex.Matches(code, pattern).Count <> 1 Then Return Nothing
        Return Regex.Replace(code, pattern, $"clip = core.std.BlankClip(width={width}, height={height}, length={frames}, format=vs.{vsFormat}, fpsnum={num}, fpsden={den}).std.SetFrameProps(_FieldBased={field}, _SARNum={sarX}, _SARDen={sarY})")
    End Function

    Public Shared Function UsesPCM(ap As AudioProfile, path As String) As Boolean
        Return TypeOf ap Is GUIAudioProfile AndAlso ap.File = path AndAlso ap.HasStream AndAlso
            ap.Stream.Ext = "wav" AndAlso ap.Stream.BitDepth = 16 AndAlso ap.Stream.FormatString.ToLowerInvariant() = "pcm" AndAlso
            MediaInfo.GetAudioCount(path) = 1
    End Function

    Public Shared Sub BindAudio(path As String)
        If Not File.Exists(path) Then Throw New ErrorAbortException("Direct Source", "Missing PCM output")
        For Each track In p.AudioTracks
            If UsesPCM(track.AudioProfile, p.SourceFile) Then track.AudioProfile.File = path
        Next
    End Sub
End Class
