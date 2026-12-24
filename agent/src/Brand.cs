using System;
using System.Linq;
using System.Reflection;

namespace Helpdesk.Agent
{
    /// <summary>
    /// Who this build is, set at build time from agent/profiles/&lt;name&gt;.env
    /// (installer/build.sh). Changing any of these for PCs that already run a
    /// profile installs a second agent beside the first, so a profile never changes.
    /// </summary>
    internal static class Brand
    {
        private static readonly Assembly Self = Assembly.GetExecutingAssembly();

        /// <summary>Exe name without .exe, e.g. HelpdeskAgent.</summary>
        public static readonly string ExeName = Self.GetName().Name;

        /// <summary>Shown in the log and Programs and Features, e.g. "Helpdesk Agent".</summary>
        public static readonly string Product =
            Self.GetCustomAttribute<AssemblyProductAttribute>()?.Product ?? "Helpdesk Agent";

        public static readonly string ServiceName = Meta("AgentService", "HelpdeskAgent");

        /// <summary>Folder under SOFTWARE and ProgramData, e.g. "Helpdesk".</summary>
        public static readonly string OrgDir = Meta("AgentOrgDir", "Helpdesk");

        /// <summary>HKLM\SOFTWARE\&lt;OrgDir&gt;\HelpdeskAgent: settings from GPO.</summary>
        public static readonly string RegistryKey = @"SOFTWARE\" + OrgDir + @"\HelpdeskAgent";

        private static string Meta(string key, string fallback)
        {
            var value = Self.GetCustomAttributes<AssemblyMetadataAttribute>()
                .FirstOrDefault(a => a.Key == key)?.Value;
            return string.IsNullOrWhiteSpace(value) ? fallback : value;
        }
    }
}
