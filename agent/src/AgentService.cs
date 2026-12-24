using System;
using System.Collections.Generic;
using System.ServiceProcess;
using System.Threading;

namespace Helpdesk.Agent
{
    /// <summary>
    /// The service loop: enroll once, check in every few minutes, send a full
    /// inventory report once a day (or when a tech clicks "Scan now").
    /// Everything the agent does is outbound HTTPS to ServerUrl; it opens no
    /// ports, runs no commands and never updates itself.
    /// </summary>
    internal sealed class AgentService : ServiceBase
    {
        public static readonly string Name = Brand.ServiceName;

        private readonly ManualResetEvent _stop = new ManualResetEvent(false);
        private Thread _worker;

        private int _checkinSeconds = 300;
        private int _reportMinutes = 1440;
        private DateTime _nextEnrollUtc = DateTime.MinValue;
        private int _enrollFailures;

        // A report that failed to upload is kept and sent again later, with a growing wait,
        // instead of collecting everything again at every check-in while the server is down.
        private Dictionary<string, object> _pending;
        private DateTime _pendingCollectedUtc;
        private DateTime _nextReportUtc = DateTime.MinValue;
        private int _reportFailures;
        private static readonly TimeSpan PendingMaxAge = TimeSpan.FromHours(6);

        public AgentService()
        {
            ServiceName = Name;
            CanStop = true;
            CanShutdown = true;
        }

        protected override void OnStart(string[] args)
        {
            _worker = new Thread(Run) { IsBackground = true, Name = "agent" };
            _worker.Start();
        }

        protected override void OnStop() => Shutdown();

        protected override void OnShutdown() => Shutdown();

        private void Shutdown()
        {
            _stop.Set();
            _worker?.Join(TimeSpan.FromSeconds(20));
        }

        private void Run()
        {
            Log.Info(Brand.Product + " " + Program.Version + " starting");
            Config.LockDown();
            // Spread the morning boot rush a little.
            if (_stop.WaitOne(TimeSpan.FromSeconds(new Random().Next(5, 90)))) return;
            do
            {
                try
                {
                    Cycle();
                }
                catch (Exception ex)
                {
                    Log.Error("cycle failed", ex);
                }
            }
            while (!_stop.WaitOne(TimeSpan.FromSeconds(_checkinSeconds)));
            Log.Info("stopping");
        }

        /// <summary>One pass: also what --run-once does from the command line.</summary>
        public void Cycle()
        {
            if (string.IsNullOrEmpty(Config.ServerUrl))
            {
                Log.Warn("ServerUrl is not set in HKLM\\" + Brand.RegistryKey + "; nothing to do");
                return;
            }
            if (!Uri.TryCreate(Config.ServerUrl, UriKind.Absolute, out var server) || server.Scheme != Uri.UriSchemeHttps)
            {
                Log.Warn("ServerUrl in HKLM\\" + Brand.RegistryKey + " must be an https:// address; nothing sent");
                return;
            }

            var token = Config.Token;
            if (token == null)
            {
                if (DateTime.UtcNow < _nextEnrollUtc) return;
                token = Enroll();
                if (token == null) return;
                Report(token); // so a tech sees real data when approving
                return;
            }

            Dictionary<string, object> state;
            try
            {
                state = ApiClient.Post("checkin", new Dictionary<string, object> { ["agent_version"] = Program.Version }, token);
            }
            catch (ApiException ex) when (ex.Status == 401)
            {
                Log.Warn("server no longer accepts this agent's token (revoked or replaced); enrolling again");
                Config.Token = null;
                return;
            }
            ApplySchedule(state);
            var reportNow = state.TryGetValue("report_now", out var flag) && flag is bool b && b;
            var due = reportNow || Config.LastReportVersion != Program.Version ||
                      DateTime.UtcNow - Config.LastReportUtc >= TimeSpan.FromMinutes(_reportMinutes);
            if (due && DateTime.UtcNow >= _nextReportUtc)
            {
                Report(token);
            }
        }

        private string Enroll()
        {
            try
            {
                var request = Collector.Identity();
                request["enrollment_key"] = Config.EnrollmentKey;
                request["agent_version"] = Program.Version;
                var response = ApiClient.Post("enroll", request);
                var token = response.TryGetValue("token", out var t) ? t as string : null;
                if (string.IsNullOrEmpty(token)) throw new ApiException(0, "no token in enrollment reply");
                Config.Token = token;
                ApplySchedule(response);
                _enrollFailures = 0;
                Log.Info("enrolled; status " + (response.TryGetValue("status", out var s) ? s : "?"));
                return token;
            }
            catch (Exception ex)
            {
                // 15 min, 30, 1 h ... capped at 6 h, so a rejected or misconfigured PC stays quiet.
                _enrollFailures++;
                var wait = TimeSpan.FromMinutes(Math.Min(360, 15 * Math.Pow(2, Math.Min(_enrollFailures - 1, 5))));
                _nextEnrollUtc = DateTime.UtcNow + wait;
                Log.Error("enrollment failed, next try in " + wait.TotalMinutes + " min", ex);
                return null;
            }
        }

        private void Report(string token)
        {
            var started = DateTime.UtcNow;
            if (_pending == null || started - _pendingCollectedUtc > PendingMaxAge)
            {
                _pending = new Collector().Collect();
                _pendingCollectedUtc = started;
            }
            try
            {
                var response = ApiClient.Post("report", _pending, token);
                Config.LastReportUtc = DateTime.UtcNow;
                Config.LastReportVersion = Program.Version;
                _pending = null;
                _reportFailures = 0;
                _nextReportUtc = DateTime.MinValue;
                Log.Info("report sent in " + (int)(DateTime.UtcNow - started).TotalSeconds + "s; status " +
                         (response.TryGetValue("status", out var s) ? s : "?"));
            }
            catch (ApiException ex) when (ex.Status == 401)
            {
                Log.Warn("report refused: token no longer valid");
                Config.Token = null;
                _pending = null;
            }
            catch (Exception ex)
            {
                // 5 min, 10, 20 ... capped at 4 h. The same report is sent again until it is 6 h old.
                _reportFailures++;
                var wait = TimeSpan.FromMinutes(Math.Min(240, 5 * Math.Pow(2, Math.Min(_reportFailures - 1, 6))));
                _nextReportUtc = DateTime.UtcNow + wait;
                Log.Error("report upload failed, next try in " + wait.TotalMinutes + " min", ex);
            }
        }

        private void ApplySchedule(Dictionary<string, object> response)
        {
            VaultKey.Update(response);
            if (response.TryGetValue("checkin_seconds", out var c) && c is int seconds && seconds >= 60) _checkinSeconds = seconds;
            if (response.TryGetValue("report_minutes", out var r) && r is int minutes && minutes >= 15) _reportMinutes = minutes;
        }
    }
}
