Imports System.Text.RegularExpressions
Imports System.Web.Script.Serialization

' Keep the global StaxRip project on the UI thread. Only the VS graph and
' encoder command lines cross the process boundary.
Public Class JointEncoding
    Public Shared Function IsFamily(name As String) As Boolean
        Return name IsNot Nothing AndAlso (name.EndsWith("_all", StringComparison.OrdinalIgnoreCase) OrElse
               name.EndsWith("_grp", StringComparison.OrdinalIgnoreCase))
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
        Public Target As String
        Public Plan As Object
        Public TwoPass As Boolean
        Public SharedFolder As Boolean
        Public AudioDone As Boolean
        Public Handled As Boolean
    End Class

    Private Shared Function Capture(item As PreparedJob) As Object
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
        Return New With {.script = script, .path = p.Script.Path, .commands = commands, .output = enc.OutputPath,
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
        Try
            For Each entry In group
                If Not g.MainForm.OpenProject(entry.Path, False) OrElse Not g.PrepareJob(entry.Path) Then Throw New AbortException
                If Not targets.Add(Path.GetFullPath(p.TargetFile)) OrElse Not targets.Add(Path.GetFullPath(p.VideoEncoder.OutputPath)) Then
                    Throw New ErrorAbortException("Joint encoding", "Output paths overlap. Ungroup these jobs or change their targets.")
                End If
                Dim item As New PreparedJob With {.Entry = entry, .Project = p, .ProjectPath = g.ProjectPath,
                                                  .Output = p.VideoEncoder.OutputPath, .Target = p.TargetFile}
                item.Plan = Capture(item)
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
            If joint Then joint = Encode(prepared, started)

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
        Log.WriteHeader("Joint encoding " & item.Entry.JointId)
        Log.WriteLine(If(joint, "Shared video input", "Using serial encoding for incompatible jobs"))
        If joint Then
            For Each pass In {1, 2}
                Dim passLog = item.Output & $".pass{pass}.log"
                If File.Exists(passLog) AndAlso File.GetLastWriteTime(passLog) >= started Then
                    Log.WriteLine(File.ReadLines(passLog).Where(Function(line) line.StartsWith("encoded ") OrElse line.StartsWith("Input Info") OrElse line.StartsWith("Output Info") OrElse line.Contains(" --")).Join(BR))
                End If
            Next
        End If
        g.ProcessJob(item.Entry.Path, prepared:=True, videoDone:=joint, started:=started,
                     allowCleanup:=Not item.SharedFolder, audioDone:=item.AudioDone)
        item.Handled = True
    End Sub

    ' Run project-dependent operations on the calling thread. The reader thread
    ' only signals pass boundaries. Exit 42 before pass 1 leaves audio untouched.
    Private Shared Sub Pipeline(proc As Proc, items As List(Of PreparedJob), started As DateTime)
        Dim stage As Integer
        AddHandler proc.OutputDataReceived,
            Sub(line)
                If line = "JOINT_PASS=1" Then Threading.Interlocked.Exchange(stage, 1)
                If line = "JOINT_PASS=2" Then Threading.Interlocked.Exchange(stage, 2)
            End Sub
        proc.WhileRunning =
            Sub()
                While Threading.Volatile.Read(stage) < 1
                    If proc.Process.WaitForExit(200) Then Return
                End While
                For Each item In items
                    If proc.Process.HasExited Then Return
                    Restore(item)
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

    Private Shared Function Encode(items As List(Of PreparedJob), started As DateTime) As Boolean
        ' Keep the worker, plan and process log with a job that finishes last.
        Dim owner = If(items.FirstOrDefault(Function(i) i.TwoPass), items.Last())
        Dim prefix = Path.Combine(owner.Project.TempDir, "joint-" & Guid.NewGuid().ToString("N"))
        Dim worker = prefix & ".py"
        Dim plan = prefix & ".json"
        Try
            Using stream = GetType(JointEncoding).Assembly.GetManifestResourceStream("StaxRip.JointEncoder.py")
                Using dest = File.Create(worker)
                    stream.CopyTo(dest)
                End Using
            End Using
            File.WriteAllText(plan, New JavaScriptSerializer().Serialize(items.Select(Function(i) i.Plan).ToArray()))
            Using proc As New Proc
                proc.Project = owner.Project
                If Not items.Any(Function(i) i.SharedFolder) Then Pipeline(proc, items, started)
                proc.Header = "Joint video encoding (" & items.Count & " outputs)"
                proc.File = Package.Python.Path
                proc.Arguments = "-I -B -u " & worker.Escape & " " & plan.Escape
                proc.IntegerPercentOutput = True
                proc.HasEncoderChildren = True
                proc.Priority = s.EncoderProcessPriority
                proc.AllowedExitCodes = {0, 42}
                proc.Start()
                Return proc.ExitCode = 0
            End Using
        Finally
            File.Delete(worker)
            File.Delete(plan)
        End Try
    End Function
End Class
