using System;
using System.Collections.Generic;
using System.Linq;
using System.Management;

namespace Helpdesk.Agent
{
    /// <summary>Local WMI queries. (Microsoft deprecated wmic.exe and remote
    /// DCOM scanning; the local WMI service itself is alive and well.)</summary>
    internal static class Wmi
    {
        public static List<ManagementBaseObject> Query(string wql, string scope = @"root\cimv2")
        {
            var results = new List<ManagementBaseObject>();
            using (var searcher = new ManagementObjectSearcher(new ManagementScope(scope), new ObjectQuery(wql)))
            using (var found = searcher.Get())
            {
                foreach (var item in found) results.Add(item);
            }
            return results;
        }

        public static ManagementBaseObject First(string wql, string scope = @"root\cimv2") =>
            Query(wql, scope).FirstOrDefault();

        public static string Str(ManagementBaseObject o, string name)
        {
            try
            {
                var value = o?[name];
                if (value == null) return null;
                var text = value is string[] parts ? string.Join(", ", parts) : value.ToString();
                text = text.Trim();
                return text.Length == 0 ? null : text;
            }
            catch (ManagementException)
            {
                return null;
            }
        }

        public static long? Long(ManagementBaseObject o, string name)
        {
            var text = Str(o, name);
            return long.TryParse(text, out var n) ? n : (long?)null;
        }

        public static bool? Bool(ManagementBaseObject o, string name)
        {
            var text = Str(o, name);
            return bool.TryParse(text, out var b) ? b : (bool?)null;
        }

        public static string[] Strings(ManagementBaseObject o, string name)
        {
            try
            {
                return o?[name] as string[] ?? new string[0];
            }
            catch (ManagementException)
            {
                return new string[0];
            }
        }

        /// <summary>CIM_DATETIME ("20261030070102.500000-240") to ISO 8601 with offset.</summary>
        public static string Date(ManagementBaseObject o, string name)
        {
            var text = Str(o, name);
            if (text == null) return null;
            try
            {
                return Iso(ManagementDateTimeConverter.ToDateTime(text));
            }
            catch (ArgumentOutOfRangeException)
            {
                return null;
            }
        }

        public static string Iso(DateTime local) => new DateTimeOffset(local).ToString("yyyy-MM-ddTHH:mm:sszzz");

        /// <summary>WmiMonitorID stores strings as ushort arrays of characters.</summary>
        public static string Chars(ManagementBaseObject o, string name)
        {
            try
            {
                if (!(o?[name] is ushort[] codes)) return null;
                var text = new string(codes.TakeWhile(c => c != 0).Select(c => (char)c).ToArray()).Trim();
                return text.Length == 0 ? null : text;
            }
            catch (ManagementException)
            {
                return null;
            }
        }
    }
}
