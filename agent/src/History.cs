using System;
using System.Collections.Generic;
using System.Diagnostics.Eventing.Reader;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text.RegularExpressions;
using System.Threading;

namespace Helpdesk.Agent
{
    /// <summary>
    /// "Updates and restarts" for the device page: what Windows Update installed (or
    /// failed to) and when the PC started, shut down, crashed, slept and woke, over the
    /// last <see cref="Days"/> days. Structured fields only, never event message text;
    /// read-only, nothing here changes the PC. Times are sent in UTC.
    /// </summary>
    internal static class History
    {
        public const int Days = 30;
        private const int MaxUpdates = 60;
        private const int MaxHistoryRead = 1000;  // Store apps and Defender can log hundreds a month
        private const int MaxEvents = 80;
        private const int MaxSleepWake = 20;
        private const int MaxEventsRead = 3000;
        private static readonly TimeSpan Budget = TimeSpan.FromSeconds(20);

        private static readonly Regex Kb = new Regex(@"KB\d{6,8}", RegexOptions.IgnoreCase);

        // --- Windows Update history (the Update Agent's own record) ---------

        private static readonly TimeSpan UpdatesBudget = TimeSpan.FromSeconds(30);
        private static Thread _updatesThread;

        /// <summary>
        /// Null when the Windows Update Agent isn't there at all. The Update Agent is another
        /// service and its calls have no timeout of their own; a stuck one (mid-install, damaged
        /// datastore) must not hold up the whole report. So it runs on its own thread with a
        /// deadline. A call that never returns is left behind, not killed, and later reports
        /// skip this section until it finishes, so stuck threads can't pile up.
        /// </summary>
        public static List<object> Updates()
        {
            if (_updatesThread != null && _updatesThread.IsAlive)
                throw new TimeoutException("Windows Update is still busy with the history request from an earlier report");
            List<object> result = null;
            Exception error = null;
            var thread = new Thread(() =>
            {
                try { result = ReadUpdates(); }
                catch (Exception ex) { error = ex; }
            }) { IsBackground = true, Name = "update-history" };
            thread.SetApartmentState(ApartmentState.MTA);
            _updatesThread = thread;
            thread.Start();
            if (!thread.Join(UpdatesBudget))
                throw new TimeoutException("Windows Update did not answer within " + (int)UpdatesBudget.TotalSeconds + " s");
            if (error is TargetInvocationException wrapped && wrapped.InnerException != null) error = wrapped.InnerException;
            if (error != null) throw error;
            return result;
        }

        private static List<object> ReadUpdates()
        {
            var type = Type.GetTypeFromProgID("Microsoft.Update.Session", false);
            if (type == null) return null;
            object session = null, searcher = null, history = null;
            var since = DateTime.UtcNow.AddDays(-Days);
            var found = new List<Dictionary<string, object>>();
            try
            {
                session = Activator.CreateInstance(type);
                searcher = Call(session, "CreateUpdateSearcher");
                var total = Convert.ToInt32(Call(searcher, "GetTotalHistoryCount"), CultureInfo.InvariantCulture);
                if (total <= 0) return new List<object>();
                history = Call(searcher, "QueryHistory", 0, Math.Min(total, MaxHistoryRead));
                var count = Convert.ToInt32(Get(history, "Count"), CultureInfo.InvariantCulture);
                for (var i = 0; i < count; i++)
                {
                    object entry = null;
                    try
                    {
                        entry = Get(history, "Item", i);
                        var title = Clip(Get(entry, "Title") as string, 250);
                        if (title == null) continue;
                        // IUpdateHistoryEntry.Date is UTC.
                        var at = DateTime.SpecifyKind(Convert.ToDateTime(Get(entry, "Date"), CultureInfo.InvariantCulture), DateTimeKind.Utc);
                        if (at < since) continue;
                        var hresult = Convert.ToInt32(Get(entry, "HResult"), CultureInfo.InvariantCulture);
                        var row = new Dictionary<string, object>
                        {
                            ["at"] = Utc(at),
                            ["title"] = title,
                            ["kb"] = Kb.Match(title).Success ? Kb.Match(title).Value.ToUpperInvariant() : null,
                            ["operation"] = Convert.ToInt32(Get(entry, "Operation"), CultureInfo.InvariantCulture) == 2 ? "uninstall" : "install",
                            ["result"] = Result(Convert.ToInt32(Get(entry, "ResultCode"), CultureInfo.InvariantCulture)),
                        };
                        // Only failure codes: success codes such as 0x00240005 (reboot required) aren't errors.
                        if (hresult < 0) row["hresult"] = "0x" + unchecked((uint)hresult).ToString("X8", CultureInfo.InvariantCulture);
                        found.Add(row);
                    }
                    finally
                    {
                        Release(entry);
                    }
                }
            }
            finally
            {
                Release(history);
                Release(searcher);
                Release(session);
            }

            // Defender's definitions update several times a day; keep only the newest. Store apps
            // log the same title over and over; keep the newest of each with a count.
            var rows = new List<object>();
            var keptDefinitions = false;
            var seen = new Dictionary<string, Dictionary<string, object>>();
            foreach (var row in found.OrderByDescending(r => (string)r["at"], StringComparer.Ordinal))
            {
                var key = row["title"] + "|" + row["operation"] + "|" + row["result"];
                if (seen.TryGetValue(key, out var first))
                {
                    first["count"] = (int)first["count"] + 1;
                    continue;
                }
                row["count"] = 1;
                seen[key] = row;
                var title = (string)row["title"];
                if (title.IndexOf("KB2267602", StringComparison.OrdinalIgnoreCase) >= 0 ||
                    title.IndexOf("Security Intelligence Update", StringComparison.OrdinalIgnoreCase) >= 0 ||
                    title.IndexOf("Definition Update", StringComparison.OrdinalIgnoreCase) >= 0)
                {
                    // Keep every failure, and the newest success.
                    if ((string)row["result"] == "succeeded")
                    {
                        if (keptDefinitions) continue;
                        keptDefinitions = true;
                    }
                }
                if (rows.Count < MaxUpdates) rows.Add(row);  // keep going: later repeats still count
            }
            return rows;
        }

        private static string Result(int code)
        {
            switch (code)
            {
                case 1: return "in progress";
                case 2: return "succeeded";
                case 3: return "succeeded with errors";
                case 4: return "failed";
                case 5: return "aborted";
                default: return "not started";
            }
        }

        private static object Call(object target, string method, params object[] args) =>
            target.GetType().InvokeMember(method, BindingFlags.InvokeMethod, null, target, args, CultureInfo.InvariantCulture);

        private static object Get(object target, string property, params object[] index) =>
            target.GetType().InvokeMember(property, BindingFlags.GetProperty, null, target, index, CultureInfo.InvariantCulture);

        private static void Release(object com)
        {
            if (com != null && Marshal.IsComObject(com)) Marshal.ReleaseComObject(com);
        }

        // --- Starts, shutdowns, crashes, sleep and wake (System log) ---------

        public static List<object> PowerEvents()
        {
            var since = DateTime.UtcNow.AddDays(-Days).ToString("yyyy-MM-ddTHH:mm:ss.000Z", CultureInfo.InvariantCulture);
            // Provider and id together in the query, so busy providers that reuse ids 1 and 1001
            // (Kernel-General time changes, drivers) are skipped by Windows, not read and dropped here.
            var precise = "*[System[TimeCreated[@SystemTime>='" + since + "'] and (" +
                          "(Provider[@Name='EventLog'] and (EventID=6005 or EventID=6006 or EventID=6008)) or " +
                          "(Provider[@Name='Microsoft-Windows-Kernel-Power'] and (EventID=41 or EventID=42)) or " +
                          "(Provider[@Name='Microsoft-Windows-Power-Troubleshooter'] and EventID=1) or " +
                          "(Provider[@Name='Microsoft-Windows-WER-SystemErrorReporting'] and EventID=1001) or " +
                          "(Provider[@Name='User32'] and EventID=1074))]]";
            // Fallback if an older Windows refuses that query: ids only, provider checked in Describe().
            var simple = "*[System[(EventID=1 or EventID=41 or EventID=42 or EventID=1001 or EventID=1074 or " +
                         "EventID=6005 or EventID=6006 or EventID=6008) and TimeCreated[@SystemTime>='" + since + "']]]";
            EventLogReader opened;
            try
            {
                opened = new EventLogReader(new EventLogQuery("System", PathType.LogName, precise) { ReverseDirection = true });
            }
            catch (EventLogException)
            {
                opened = new EventLogReader(new EventLogQuery("System", PathType.LogName, simple) { ReverseDirection = true });
            }
            var rows = new List<object>();
            var sleepWake = 0;
            var read = 0;
            var started = DateTime.UtcNow;
            using (var reader = opened)
            {
                while (rows.Count < MaxEvents && read < MaxEventsRead && DateTime.UtcNow - started < Budget)
                {
                    using (var record = reader.ReadEvent(TimeSpan.FromSeconds(5)))
                    {
                        if (record == null) break;
                        read++;
                        var row = Describe(record);
                        if (row == null) continue;
                        var kind = (string)row["kind"];
                        if (kind == "sleep" || kind == "wake")
                        {
                            if (sleepWake >= MaxSleepWake) continue;
                            sleepWake++;
                        }
                        rows.Add(row);
                    }
                }
            }
            return rows;
        }

        private static Dictionary<string, object> Describe(EventRecord record)
        {
            if (!record.TimeCreated.HasValue) return null;
            string kind, detail = null;
            var provider = record.ProviderName ?? "";
            switch (provider + "/" + record.Id)
            {
                case "EventLog/6005":
                    kind = "start";
                    break;
                case "EventLog/6006":
                    kind = "shutdown";
                    break;
                case "EventLog/6008":
                    kind = "unexpected";
                    var when = string.Join(" ", new[] { Prop(record, 1), Prop(record, 0) }.Where(s => s != null));
                    detail = "The shutdown before this start was unexpected" + (when.Length > 0 ? " (" + when + ")" : "");
                    break;
                case "Microsoft-Windows-Kernel-Power/41":
                    kind = "unexpected";
                    detail = "Restarted without shutting down cleanly (crash, hang or power loss)";
                    if (long.TryParse(Prop(record, 0), NumberStyles.Integer, CultureInfo.InvariantCulture, out var stop) && stop != 0)
                    {
                        detail += "; stop code 0x" + stop.ToString("X", CultureInfo.InvariantCulture);
                    }
                    break;
                case "Microsoft-Windows-Kernel-Power/42":
                    kind = "sleep";
                    break;
                case "Microsoft-Windows-Power-Troubleshooter/1":
                    kind = "wake";
                    break;
                case "Microsoft-Windows-WER-SystemErrorReporting/1001":
                    kind = "crash";
                    detail = Prop(record, 0) != null ? "Stop code " + Prop(record, 0) : null;
                    break;
                case "User32/1074":
                    // 0 process "C:\...\x.exe (PC)", 2 reason, 4 type ("restart", "power off"), 5 comment, 6 user
                    kind = "restart";
                    var process = Prop(record, 0);
                    if (process != null)
                    {
                        // "C:\Program Files (x86)\x.exe (PC-1)": the computer name is the last "(...)".
                        var paren = process.EndsWith(")", StringComparison.Ordinal) ? process.LastIndexOf(" (", StringComparison.Ordinal) : -1;
                        if (paren > 0) process = process.Substring(0, paren);
                        try { process = Path.GetFileName(process); } catch (ArgumentException) { }
                    }
                    var parts = new List<string>();
                    var type = Prop(record, 4);
                    if (type != null) parts.Add(char.ToUpperInvariant(type[0]) + type.Substring(1));
                    if (Prop(record, 6) != null) parts.Add("by " + Prop(record, 6));
                    if (!string.IsNullOrEmpty(process)) parts.Add("via " + process);
                    detail = string.Join(" ", parts);
                    if (Prop(record, 2) != null) detail += ": " + Prop(record, 2);
                    if (Prop(record, 5) != null) detail += " (" + Prop(record, 5) + ")";
                    break;
                default:
                    return null;
            }
            var row = new Dictionary<string, object>
            {
                ["at"] = Utc(record.TimeCreated.Value.ToUniversalTime()),
                ["kind"] = kind,
            };
            if (!string.IsNullOrEmpty(detail)) row["detail"] = Clip(detail, 250);
            return row;
        }

        private static string Prop(EventRecord record, int index)
        {
            try
            {
                var props = record.Properties;
                if (props == null || index >= props.Count) return null;
                // Localised dates carry invisible direction marks; drop control and format characters.
                var text = new string((Convert.ToString(props[index].Value, CultureInfo.InvariantCulture) ?? "")
                    .Where(c => !char.IsControl(c) && CharUnicodeInfo.GetUnicodeCategory(c) != UnicodeCategory.Format).ToArray());
                return Clip(text, 200);
            }
            catch (EventLogException)
            {
                return null;
            }
        }

        private static string Utc(DateTime utc) =>
            DateTime.SpecifyKind(utc, DateTimeKind.Utc).ToString("yyyy-MM-ddTHH:mm:ssZ", CultureInfo.InvariantCulture);

        private static string Clip(string text, int max)
        {
            if (string.IsNullOrWhiteSpace(text)) return null;
            text = text.Trim();
            return text.Length <= max ? text : text.Substring(0, max);
        }
    }
}
