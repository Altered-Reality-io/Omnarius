using System;
using System.Linq;
using System.Security.AccessControl;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using Microsoft.Win32;

namespace Helpdesk.Agent
{
    /// <summary>
    /// Settings live in HKLM\SOFTWARE\<OrgDir>\HelpdeskAgent (Brand.RegistryKey), written by the MSI
    /// (SERVERURL / ENROLLMENTKEY properties) or by a GPO registry preference:
    ///   ServerUrl           https://helpdesk.example.com
    ///   EnrollmentKey       shared key that gets a PC into the approval queue
    ///   CertSha256          optional: pin the server certificate (SHA-256 hex);
    ///                       for self-signed/internal certs only
    ///   CollectBitLockerKeys 0 to never send recovery passwords (default: send them,
    ///                        encrypted on the PC, once the server has a vault key)
    /// The per-PC token and bookkeeping live in the State subkey. Both keys are
    /// locked to SYSTEM and Administrators, and the token is DPAPI-encrypted.
    /// </summary>
    internal static class Config
    {
        private static readonly string KeyPath = Brand.RegistryKey;
        private static readonly string StatePath = KeyPath + @"\State";

        public static string ServerUrl => (Read(KeyPath, "ServerUrl") ?? "").Trim().TrimEnd('/');
        public static string EnrollmentKey => (Read(KeyPath, "EnrollmentKey") ?? "").Trim();
        public static string CertSha256 => (Read(KeyPath, "CertSha256") ?? "").Replace(":", "").Replace(" ", "").Trim().ToUpperInvariant();
        public static bool CollectBitLockerKeys => (Read(KeyPath, "CollectBitLockerKeys") ?? "1").Trim() != "0";

        public static string Token
        {
            get
            {
                var stored = Read(StatePath, "Token");
                if (string.IsNullOrEmpty(stored)) return null;
                try
                {
                    var plain = ProtectedData.Unprotect(Convert.FromBase64String(stored), Entropy, DataProtectionScope.LocalMachine);
                    return Encoding.UTF8.GetString(plain);
                }
                catch (Exception ex)
                {
                    Log.Warn("stored token unreadable, will enroll again: " + ex.Message);
                    return null;
                }
            }
            set
            {
                if (string.IsNullOrEmpty(value))
                {
                    Delete(StatePath, "Token");
                    return;
                }
                var sealedBytes = ProtectedData.Protect(Encoding.UTF8.GetBytes(value), Entropy, DataProtectionScope.LocalMachine);
                Write(StatePath, "Token", Convert.ToBase64String(sealedBytes));
            }
        }

        public static DateTime LastReportUtc
        {
            get
            {
                var text = Read(StatePath, "LastReportUtc");
                return DateTime.TryParse(text, null, System.Globalization.DateTimeStyles.RoundtripKind, out var when)
                    ? when : DateTime.MinValue;
            }
            set => Write(StatePath, "LastReportUtc", value.ToString("o"));
        }

        /// <summary>Version that sent the last report; a different one (an upgrade) reports at once.</summary>
        public static string LastReportVersion
        {
            get => Read(StatePath, "LastReportVersion");
            set => Write(StatePath, "LastReportVersion", value);
        }

        // Tied to the profile's product name (never changes), so a saved token survives upgrades.
        // Earlier builds used a fixed literal; profiles made for them keep the product name that gives it.
        private static readonly byte[] Entropy = Encoding.UTF8.GetBytes(Brand.Product + " token");

        /// <summary>
        /// Keep ordinary users out of both keys (the enrollment key and token). The permissions
        /// are only rewritten when they differ, not at every start.
        /// </summary>
        public static void LockDown()
        {
            foreach (var path in new[] { KeyPath, StatePath })
            {
                try
                {
                    using (var key = Hklm.CreateSubKey(path))
                    {
                        if (IsLockedDown(key)) continue;
                        var security = new RegistrySecurity();
                        security.SetAccessRuleProtection(true, false);
                        foreach (var sid in LockedSids)
                        {
                            security.AddAccessRule(new RegistryAccessRule(
                                sid, RegistryRights.FullControl,
                                InheritanceFlags.ContainerInherit, PropagationFlags.None, AccessControlType.Allow));
                        }
                        key.SetAccessControl(security);
                        Log.Info("restricted " + path + " to SYSTEM and Administrators");
                    }
                }
                catch (Exception ex)
                {
                    Log.Warn("could not restrict " + path + ": " + ex.Message);
                }
            }
        }

        private static readonly SecurityIdentifier[] LockedSids =
        {
            new SecurityIdentifier(WellKnownSidType.LocalSystemSid, null),
            new SecurityIdentifier(WellKnownSidType.BuiltinAdministratorsSid, null),
        };

        /// <summary>
        /// True when the key has no inherited permissions and exactly SYSTEM and Administrators with
        /// full control. Compares the entries, not the SDDL text, which Windows decorates when it stores it.
        /// </summary>
        private static bool IsLockedDown(RegistryKey key)
        {
            var current = key.GetAccessControl(AccessControlSections.Access);
            if (!current.AreAccessRulesProtected) return false;
            var rules = current.GetAccessRules(true, true, typeof(SecurityIdentifier)).Cast<RegistryAccessRule>().ToList();
            return rules.Count == LockedSids.Length && LockedSids.All(sid => rules.Any(r =>
                r.IdentityReference.Equals(sid) && r.AccessControlType == AccessControlType.Allow && !r.IsInherited &&
                (r.RegistryRights & RegistryRights.FullControl) == RegistryRights.FullControl &&
                r.InheritanceFlags == InheritanceFlags.ContainerInherit));
        }

        private static RegistryKey Hklm => RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, RegistryView.Registry64);

        private static string Read(string path, string name)
        {
            using (var key = Hklm.OpenSubKey(path))
            {
                return key?.GetValue(name)?.ToString();
            }
        }

        private static void Write(string path, string name, string value)
        {
            using (var key = Hklm.CreateSubKey(path))
            {
                key.SetValue(name, value, RegistryValueKind.String);
            }
        }

        private static void Delete(string path, string name)
        {
            using (var key = Hklm.OpenSubKey(path, true))
            {
                key?.DeleteValue(name, false);
            }
        }
    }
}
