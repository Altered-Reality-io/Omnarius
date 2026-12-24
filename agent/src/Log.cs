using System;
using System.IO;

namespace Helpdesk.Agent
{
    /// <summary>Tiny rolling log in %ProgramData%\<OrgDir>\HelpdeskAgent (1 MB, one backup).</summary>
    internal static class Log
    {
        private const long MaxBytes = 1024 * 1024;
        private static readonly object Lock = new object();

        public static bool Console { get; set; }

        public static string Directory =>
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.CommonApplicationData), Brand.OrgDir, "HelpdeskAgent");

        public static void Info(string message) => Write("INFO ", message);
        public static void Warn(string message) => Write("WARN ", message);
        public static void Error(string message, Exception ex = null) =>
            Write("ERROR", ex == null ? message : message + ": " + ex.GetType().Name + ": " + ex.Message);

        private static void Write(string level, string message)
        {
            var line = DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss") + " " + level + " " + message;
            if (Console)
            {
                System.Console.Error.WriteLine(line);
                return;
            }
            lock (Lock)
            {
                try
                {
                    System.IO.Directory.CreateDirectory(Directory);
                    var path = Path.Combine(Directory, "agent.log");
                    var info = new FileInfo(path);
                    if (info.Exists && info.Length > MaxBytes)
                    {
                        var old = path + ".1";
                        if (File.Exists(old)) File.Delete(old);
                        File.Move(path, old);
                    }
                    File.AppendAllText(path, line + Environment.NewLine);
                }
                catch
                {
                    // Logging must never take the agent down.
                }
            }
        }
    }
}
