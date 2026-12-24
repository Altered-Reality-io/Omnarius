using System;
using System.Reflection;
using System.ServiceProcess;

namespace Helpdesk.Agent
{
    internal static class Program
    {
        public static string Version =>
            Assembly.GetExecutingAssembly().GetName().Version.ToString(3);

        /// <summary>
        /// No arguments: run as the Windows service (the MSI installs it).
        ///   --dump      collect inventory and print the JSON; sends nothing
        ///   --run-once  one enroll/check-in/report pass in the console
        /// </summary>
        private static int Main(string[] args)
        {
            var mode = args.Length > 0 ? args[0].ToLowerInvariant() : "";
            if (mode == "")
            {
                ServiceBase.Run(new AgentService());
                return 0;
            }

            Log.Console = true;
            if (!IsElevated())
            {
                // TPM, BitLocker and drive reliability counters come back empty
                // (not as errors) without admin rights. The service runs as SYSTEM.
                Log.Warn("not running as Administrator: TPM, BitLocker and drive health will be missing");
            }
            try
            {
                switch (mode)
                {
                    case "--dump":
                        Console.WriteLine(ApiClient.ToJson(new Collector().Collect()));
                        return 0;
                    case "--run-once":
                        new AgentService().Cycle();
                        return 0;
                    default:
                        Console.Error.WriteLine("usage: " + Brand.ExeName + ".exe [--dump | --run-once]");
                        return 2;
                }
            }
            catch (Exception ex)
            {
                // One clean line, as in the service's log, not a .NET stack dump.
                Log.Error("run failed", ex);
                return 1;
            }
        }

        private static bool IsElevated()
        {
            using (var identity = System.Security.Principal.WindowsIdentity.GetCurrent())
            {
                return new System.Security.Principal.WindowsPrincipal(identity)
                    .IsInRole(System.Security.Principal.WindowsBuiltInRole.Administrator);
            }
        }
    }
}
