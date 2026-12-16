using System;
using System.Diagnostics;
using System.IO;
using System.ServiceProcess;
using System.Threading;

internal sealed class GatewayService : ServiceBase
{
    private readonly string executable;
    private readonly string workingDirectory;
    private readonly string stopEvent;
    private readonly string[] arguments;
    private Process gateway;
    private volatile bool stopping;

    private GatewayService(string[] args)
    {
        ServiceName = args[0];
        executable = args[1];
        workingDirectory = args[2];
        stopEvent = args[3];
        arguments = new string[args.Length - 4];
        Array.Copy(args, 4, arguments, 0, arguments.Length);
        CanShutdown = true;
        AutoLog = false;
    }

    protected override void OnStart(string[] args)
    {
        gateway = new Process();
        gateway.StartInfo = new ProcessStartInfo(executable)
        {
            Arguments = String.Join(" ", Array.ConvertAll(arguments, Quote)),
            WorkingDirectory = workingDirectory,
            UseShellExecute = false,
            CreateNoWindow = true
        };
        gateway.Exited += (sender, eventArgs) =>
        {
            if (!stopping)
            {
                ExitCode = gateway.ExitCode != 0 ? gateway.ExitCode : 1;
                ThreadPool.QueueUserWorkItem(_ => Stop());
            }
        };
        gateway.EnableRaisingEvents = true;
        gateway.Start();
    }

    protected override void OnStop()
    {
        stopping = true;
        if (gateway == null || gateway.HasExited) return;
        RequestAdditionalTime(35000);
        for (int attempt = 0; attempt < 30 && !gateway.HasExited; attempt++)
        {
            EventWaitHandle exit;
            if (EventWaitHandle.TryOpenExisting(stopEvent, out exit))
            {
                using (exit) exit.Set();
                break;
            }
            Thread.Sleep(150);
        }
        if (gateway.WaitForExit(25000)) return;

        // Stop only this service's own child tree if its graceful shutdown gets stuck.
        var kill = new ProcessStartInfo(Path.Combine(Environment.SystemDirectory, "taskkill.exe"),
            "/PID " + gateway.Id + " /T /F") { UseShellExecute = false, CreateNoWindow = true };
        using (var cleanup = Process.Start(kill)) cleanup.WaitForExit(4000);
    }

    protected override void OnShutdown() { OnStop(); }

    private static string Quote(string value)
    {
        // These arguments are CLI switches, SIDs, and normalized absolute paths.
        if (value.Contains("\"")) throw new ArgumentException("Unexpected quote in argument");
        return "\"" + value + new string('\\', value.Length - value.TrimEnd('\\').Length) + "\"";
    }

    private static int Main(string[] args)
    {
        if (args.Length < 7) return 2;
        ServiceBase.Run(new GatewayService(args));
        return 0;
    }
}
