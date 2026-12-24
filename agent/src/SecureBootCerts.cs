using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Linq;
using System.Runtime.InteropServices;
using System.Security.Cryptography.X509Certificates;
using Microsoft.Win32;

namespace Helpdesk.Agent
{
    /// <summary>
    /// Reads the Secure Boot key databases straight from UEFI variables:
    ///   KEK (who may update db/dbx), db (what may boot), dbx (revoked).
    /// Each is a list of EFI_SIGNATURE_LISTs; X.509 entries are parsed so the
    /// server can tell whether the 2023 Microsoft CAs have replaced the 2011 ones.
    /// Needs SeSystemEnvironmentPrivilege (SYSTEM / Administrators). Read-only.
    /// </summary>
    internal static class SecureBootCerts
    {
        private const string GlobalVariable = "{8BE4DF61-93CA-11D2-AA0D-00E098032B8C}";
        private const string ImageSecurityDatabase = "{D719B2CB-3D3A-4596-A3BC-DAD00E67656F}";
        private static readonly Guid CertX509 = new Guid("A5C059A1-94E4-4AA7-87B5-AB155C2BF072");
        private static readonly Guid CertSha256 = new Guid("C1C41626-504C-4092-ACA9-41F936934328");

        public static Dictionary<string, object> Read()
        {
            var result = new Dictionary<string, object>();
            byte[] dbx;
            // Windows needs this privilege even to read UEFI variables; it is switched off again afterwards.
            using (new EnabledPrivilege("SeSystemEnvironmentPrivilege"))
            {
                result["kek"] = Certificates(Variable("KEK", GlobalVariable));
                result["db"] = Certificates(Variable("db", ImageSecurityDatabase));
                dbx = Variable("dbx", ImageSecurityDatabase);
            }
            if (dbx != null)
            {
                var entries = SignatureLists(dbx).ToList();
                result["dbx_hashes"] = entries.Count(e => e.Item1 == CertSha256);
                result["dbx_certs"] = entries.Where(e => e.Item1 == CertX509).Select(e => Describe(e.Item2)).ToList();
            }
            result["servicing"] = Servicing();
            return result;
        }

        private static List<Dictionary<string, object>> Certificates(byte[] data) =>
            data == null ? null : SignatureLists(data).Where(e => e.Item1 == CertX509).Select(e => Describe(e.Item2)).ToList();

        private static Dictionary<string, object> Describe(byte[] der)
        {
            try
            {
                var cert = new X509Certificate2(der);
                return new Dictionary<string, object>
                {
                    ["subject"] = cert.GetNameInfo(X509NameType.SimpleName, false),
                    ["issuer"] = cert.GetNameInfo(X509NameType.SimpleName, true),
                    ["not_after"] = cert.NotAfter.ToUniversalTime().ToString("yyyy-MM-dd"),
                    ["thumbprint"] = cert.Thumbprint,
                };
            }
            catch (Exception e)
            {
                return new Dictionary<string, object> { ["error"] = e.Message };
            }
        }

        /// <summary>(SignatureType, SignatureData) for every entry, skipping the 16-byte owner GUID.</summary>
        private static IEnumerable<Tuple<Guid, byte[]>> SignatureLists(byte[] data)
        {
            var offset = 0;
            while (offset + 28 <= data.Length)
            {
                var type = new Guid(Slice(data, offset, 16));
                var listSize = BitConverter.ToInt32(data, offset + 16);
                var headerSize = BitConverter.ToInt32(data, offset + 20);
                var signatureSize = BitConverter.ToInt32(data, offset + 24);
                if (listSize < 28 || offset + listSize > data.Length || signatureSize <= 16) yield break;
                for (var at = offset + 28 + headerSize; at + signatureSize <= offset + listSize; at += signatureSize)
                {
                    yield return Tuple.Create(type, Slice(data, at + 16, signatureSize - 16));
                }
                offset += listSize;
            }
        }

        private static byte[] Slice(byte[] data, int offset, int count)
        {
            var part = new byte[count];
            Buffer.BlockCopy(data, offset, part, 0, count);
            return part;
        }

        /// <summary>Everything Windows keeps about its own certificate rollout, as-is.</summary>
        private static Dictionary<string, object> Servicing()
        {
            var values = new Dictionary<string, object>();
            foreach (var path in new[] { @"SYSTEM\CurrentControlSet\Control\SecureBoot", @"SYSTEM\CurrentControlSet\Control\SecureBoot\Servicing" })
            {
                using (var key = Registry.LocalMachine.OpenSubKey(path))
                {
                    if (key == null) continue;
                    foreach (var name in key.GetValueNames())
                    {
                        var value = key.GetValue(name);
                        if (value is int || value is long || value is string) values[name] = value;
                    }
                }
            }
            return values;
        }

        private static byte[] Variable(string name, string guid)
        {
            var size = 64 * 1024;
            while (true)
            {
                var buffer = new byte[size];
                var length = GetFirmwareEnvironmentVariableEx(name, guid, buffer, (uint)size, out _);
                if (length > 0)
                {
                    Array.Resize(ref buffer, (int)length);
                    return buffer;
                }
                var error = Marshal.GetLastWin32Error();
                if (error == 122 && size < 4 * 1024 * 1024) { size *= 4; continue; } // ERROR_INSUFFICIENT_BUFFER
                if (error == 203) return null; // ERROR_ENVVAR_NOT_FOUND: no such variable (BIOS or Secure Boot not set up)
                throw new Win32Exception(error, "read UEFI variable " + name);
            }
        }

        /// <summary>Enables a privilege on this process's token and puts it back as it was on Dispose.</summary>
        private sealed class EnabledPrivilege : IDisposable
        {
            private IntPtr _token;
            private TokenPrivileges _previous;
            private bool _changed;

            public EnabledPrivilege(string privilege)
            {
                const uint AdjustPrivileges = 0x20, Query = 0x8;
                const int ErrorNotAllAssigned = 1300;
                if (!OpenProcessToken(GetCurrentProcess(), AdjustPrivileges | Query, out _token)) return;
                var tp = new TokenPrivileges { Count = 1, Attributes = 2 }; // SE_PRIVILEGE_ENABLED
                if (!LookupPrivilegeValue(null, privilege, out tp.Luid)) return;
                var size = Marshal.SizeOf(typeof(TokenPrivileges));
                if (!AdjustTokenPrivileges(_token, false, ref tp, size, out _previous, out _)) return;
                if (Marshal.GetLastWin32Error() == ErrorNotAllAssigned) Log.Warn(privilege + " not held; UEFI reads will fail");
                _changed = _previous.Count > 0; // zero: it was already enabled, nothing to undo
            }

            public void Dispose()
            {
                if (_token == IntPtr.Zero) return;
                if (_changed) RestoreTokenPrivileges(_token, false, ref _previous, 0, IntPtr.Zero, IntPtr.Zero);
                CloseHandle(_token);
                _token = IntPtr.Zero;
            }
        }

        [StructLayout(LayoutKind.Sequential, Pack = 4)]
        private struct TokenPrivileges
        {
            public int Count;
            public long Luid;
            public int Attributes;
        }

        [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
        private static extern uint GetFirmwareEnvironmentVariableEx(string name, string guid, byte[] buffer, uint size, out uint attributes);

        [DllImport("kernel32.dll")]
        private static extern IntPtr GetCurrentProcess();

        [DllImport("kernel32.dll")]
        private static extern bool CloseHandle(IntPtr handle);

        [DllImport("advapi32.dll", SetLastError = true)]
        private static extern bool OpenProcessToken(IntPtr process, uint access, out IntPtr token);

        [DllImport("advapi32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
        private static extern bool LookupPrivilegeValue(string system, string name, out long luid);

        [DllImport("advapi32.dll", SetLastError = true)]
        private static extern bool AdjustTokenPrivileges(IntPtr token, bool disableAll, ref TokenPrivileges state, int length,
            out TokenPrivileges previous, out int returnLength);

        [DllImport("advapi32.dll", EntryPoint = "AdjustTokenPrivileges", SetLastError = true)]
        private static extern bool RestoreTokenPrivileges(IntPtr token, bool disableAll, ref TokenPrivileges state, int length,
            IntPtr previous, IntPtr returnLength);
    }
}
