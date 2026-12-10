using System;
using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Net;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Win32.SafeHandles;

namespace Eir.Desktop
{
    internal sealed class EirBackend : IDisposable
    {
        private const uint GenericRead = 0x80000000;
        private const uint GenericWrite = 0x40000000;
        private const uint NormalFileAttributes = 0x80;
        private const uint StartUseStandardHandles = 0x100;
        private const uint CreateSuspended = 0x00000004;
        private const uint CreateNoWindow = 0x08000000;
        private const uint JobKillOnClose = 0x00002000;
        private const int JobExtendedLimitInformation = 9;
        private const uint WaitTimeout = 258;

        private static readonly Regex BoundPort = new Regex(
            @"^Starting uvicorn server on 127\.0\.0\.1:([0-9]+)\r?$",
            RegexOptions.Multiline | RegexOptions.CultureInvariant);

        private readonly string projectRoot;
        private readonly object sync = new object();
        private IntPtr job;
        private IntPtr process;
        private bool disposed;

        public EirBackend(string projectRoot)
        {
            this.projectRoot = Path.GetFullPath(projectRoot);
            LogPath = Path.Combine(this.projectRoot, "logs", "desktop", string.Format(
                CultureInfo.InvariantCulture, "eir-{0:yyyyMMdd-HHmmss}-{1:N}.log",
                DateTime.UtcNow, Guid.NewGuid()));
        }

        public string LogPath { get; private set; }

        public async Task<Uri> StartAsync(CancellationToken cancellationToken)
        {
            cancellationToken.ThrowIfCancellationRequested();
            lock (sync)
            {
                if (disposed)
                    throw new ObjectDisposedException("EirBackend");
                if (process != IntPtr.Zero)
                    throw new InvalidOperationException("The Eir backend has already been started.");

                string python = Path.Combine(projectRoot, "venv", "Scripts", "python.exe");
                RequireFile(python, "Set up Eir's Python virtual environment in this checkout.");
                RequireFile(Path.Combine(projectRoot, "app.py"), "Choose an Eir checkout that contains app.py.");

                try
                {
                    Directory.CreateDirectory(Path.GetDirectoryName(LogPath));
                    Launch(python);
                }
                catch (Win32Exception ex)
                {
                    throw StartupFailure("Could not launch Streamlit: " + ex.Message, ex);
                }
                catch (IOException ex)
                {
                    throw StartupFailure("Could not create the desktop backend log: " + ex.Message, ex);
                }
                catch (UnauthorizedAccessException ex)
                {
                    throw StartupFailure("Could not create the desktop backend log: " + ex.Message, ex);
                }
            }

            try
            {
                var elapsed = Stopwatch.StartNew();
                Uri appUri = null;
                while (elapsed.Elapsed < TimeSpan.FromSeconds(45))
                {
                    cancellationToken.ThrowIfCancellationRequested();
                    CheckProcess();
                    if (appUri == null)
                        appUri = ReadBoundAddress();
                    if (appUri != null && await IsHealthyAsync(appUri, cancellationToken).ConfigureAwait(false))
                    {
                        cancellationToken.ThrowIfCancellationRequested();
                        CheckProcess();
                        return appUri;
                    }

                    await Task.Delay(250, cancellationToken).ConfigureAwait(false);
                }

                throw StartupFailure("Streamlit did not become healthy within 45 seconds.");
            }
            catch
            {
                Dispose();
                throw;
            }
        }

        private static void RequireFile(string path, string action)
        {
            if (!File.Exists(path))
                throw new FileNotFoundException(action + " Missing file: " + path, path);
        }

        private InvalidOperationException StartupFailure(string message, Exception cause = null)
        {
            return new InvalidOperationException(message + Environment.NewLine + "Log: " + LogPath, cause);
        }

        private void Launch(string python)
        {
            var security = new SecurityAttributes
            {
                Length = Marshal.SizeOf(typeof(SecurityAttributes)),
                InheritHandle = 1
            };
            using (SafeFileHandle output = CreateFile(LogPath, GenericWrite, FileShare.Read,
                ref security, FileMode.CreateNew, NormalFileAttributes, IntPtr.Zero))
            {
                if (output.IsInvalid)
                    throw new Win32Exception();

                using (SafeFileHandle input = CreateFile("NUL", GenericRead, FileShare.ReadWrite,
                    ref security, FileMode.Open, NormalFileAttributes, IntPtr.Zero))
                {
                    if (input.IsInvalid)
                        throw new Win32Exception();
                    LaunchInJob(python, input, output);
                }
            }
        }

        private void LaunchInJob(string python, SafeFileHandle input, SafeFileHandle output)
        {
            IntPtr newJob = CreateJobObject(IntPtr.Zero, null);
            if (newJob == IntPtr.Zero)
                throw new Win32Exception();

            var child = new ProcessInformation();
            try
            {
                var limits = new JobLimits();
                limits.Basic.LimitFlags = JobKillOnClose;
                if (!SetInformationJobObject(newJob, JobExtendedLimitInformation, ref limits,
                        (uint)Marshal.SizeOf(typeof(JobLimits))))
                    throw new Win32Exception();

                var startup = new StartupInfo
                {
                    Size = Marshal.SizeOf(typeof(StartupInfo)),
                    Flags = StartUseStandardHandles,
                    StandardInput = input.DangerousGetHandle(),
                    StandardOutput = output.DangerousGetHandle(),
                    StandardError = output.DangerousGetHandle()
                };
                var commandLine = new StringBuilder("\"" + python + "\" -u -m streamlit run app.py" +
                    " --server.address=127.0.0.1 --server.port=0 --server.headless=true" +
                    " --global.developmentMode=false --browser.serverAddress=127.0.0.1" +
                    " --logger.level=debug --logger.messageFormat=%(message)s --logger.hideWelcomeMessage=true");
                if (!CreateProcess(python, commandLine, IntPtr.Zero, IntPtr.Zero, true,
                        CreateSuspended | CreateNoWindow, IntPtr.Zero, projectRoot, ref startup, out child))
                    throw new Win32Exception();

                // Assign before resuming so even the venv redirector's children stay in the job.
                if (!AssignProcessToJobObject(newJob, child.Process) || ResumeThread(child.Thread) == uint.MaxValue)
                    throw new Win32Exception();

                job = newJob;
                process = child.Process;
                newJob = IntPtr.Zero;
                child.Process = IntPtr.Zero;
            }
            finally
            {
                if (child.Process != IntPtr.Zero)
                {
                    TerminateProcess(child.Process, 1);
                    CloseHandle(child.Process);
                }
                if (child.Thread != IntPtr.Zero)
                    CloseHandle(child.Thread);
                if (newJob != IntPtr.Zero)
                    CloseHandle(newJob);
            }
        }

        private Uri ReadBoundAddress()
        {
            // Use the socket binding diagnostic. browser.serverPort can override the advertised URL.
            using (var stream = new FileStream(LogPath, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))
            using (var reader = new StreamReader(stream, Encoding.UTF8))
            {
                var buffer = new char[64 * 1024];
                int count = reader.ReadBlock(buffer, 0, buffer.Length);
                Match match = BoundPort.Match(new string(buffer, 0, count));
                int port;
                if (match.Success && int.TryParse(match.Groups[1].Value, out port) && port > 0 && port <= 65535)
                    return new Uri("http://127.0.0.1:" + port.ToString(CultureInfo.InvariantCulture) + "/");
                return null;
            }
        }

        private static async Task<bool> IsHealthyAsync(Uri appUri, CancellationToken cancellationToken)
        {
            var request = (HttpWebRequest)WebRequest.Create(new Uri(appUri, "_stcore/health"));
            request.Proxy = null;
            request.AllowAutoRedirect = false;
            using (var timeout = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken))
            {
                timeout.CancelAfter(TimeSpan.FromSeconds(2));
                using (timeout.Token.Register(request.Abort))
                {
                    try
                    {
                        using (var response = (HttpWebResponse)await request.GetResponseAsync().ConfigureAwait(false))
                            return response.StatusCode == HttpStatusCode.OK;
                    }
                    catch (WebException ex)
                    {
                        if (ex.Response != null)
                            ex.Response.Close();
                        cancellationToken.ThrowIfCancellationRequested();
                        return false;
                    }
                }
            }
        }

        private void CheckProcess()
        {
            lock (sync)
            {
                if (disposed)
                    throw new ObjectDisposedException("EirBackend");
                uint waitResult = WaitForSingleObject(process, 0);
                if (waitResult == 0)
                {
                    uint exitCode;
                    if (GetExitCodeProcess(process, out exitCode))
                        throw StartupFailure("Streamlit exited during startup with code " + exitCode + ".");
                    throw StartupFailure("Streamlit exited during startup.");
                }
                if (waitResult != WaitTimeout)
                    throw StartupFailure("Could not check whether Streamlit is still running.", new Win32Exception());
            }
        }

        public void Dispose()
        {
            lock (sync)
            {
                if (disposed)
                    return;
                disposed = true;
                if (job != IntPtr.Zero)
                    CloseHandle(job);
                if (process != IntPtr.Zero)
                    CloseHandle(process);
            }
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct SecurityAttributes
        {
            public int Length;
            public IntPtr SecurityDescriptor;
            public int InheritHandle;
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct StartupInfo
        {
            public int Size;
            public IntPtr Reserved;
            public IntPtr Desktop;
            public IntPtr Title;
            public uint X, Y, XSize, YSize, XChars, YChars, FillAttribute;
            public uint Flags;
            public ushort ShowWindow, ReservedSize;
            public IntPtr ReservedPointer;
            public IntPtr StandardInput, StandardOutput, StandardError;
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct ProcessInformation
        {
            public IntPtr Process, Thread;
            public uint ProcessId, ThreadId;
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct BasicJobLimits
        {
            public long PerProcessUserTimeLimit, PerJobUserTimeLimit;
            public uint LimitFlags;
            public UIntPtr MinimumWorkingSetSize, MaximumWorkingSetSize;
            public uint ActiveProcessLimit;
            public UIntPtr Affinity;
            public uint PriorityClass, SchedulingClass;
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct JobLimits
        {
            public BasicJobLimits Basic;
            public ulong ReadOperations, WriteOperations, OtherOperations;
            public ulong ReadBytes, WriteBytes, OtherBytes;
            public UIntPtr ProcessMemoryLimit, JobMemoryLimit, PeakProcessMemoryUsed, PeakJobMemoryUsed;
        }

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern SafeFileHandle CreateFile(string name, uint access, FileShare share,
            ref SecurityAttributes security, FileMode disposition, uint attributes, IntPtr template);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern IntPtr CreateJobObject(IntPtr security, string name);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool SetInformationJobObject(IntPtr job, int informationClass,
            ref JobLimits information, uint length);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
        private static extern bool CreateProcess(string application, StringBuilder commandLine,
            IntPtr processSecurity, IntPtr threadSecurity, bool inheritHandles, uint creationFlags,
            IntPtr environment, string directory, ref StartupInfo startup, out ProcessInformation process);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern uint ResumeThread(IntPtr thread);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern uint WaitForSingleObject(IntPtr handle, uint milliseconds);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool GetExitCodeProcess(IntPtr process, out uint exitCode);

        [DllImport("kernel32.dll")]
        private static extern bool TerminateProcess(IntPtr process, uint exitCode);

        [DllImport("kernel32.dll")]
        private static extern bool CloseHandle(IntPtr handle);
    }
}
