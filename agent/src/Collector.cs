using System;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;
using System.Management;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using Microsoft.Win32;

namespace Helpdesk.Agent
{
    /// <summary>
    /// Builds one inventory snapshot in the shape the server's ingest.py
    /// expects. Each section is collected independently: a missing WMI
    /// provider (Defender on Server 2012, TPM on a VM...) costs that section,
    /// not the report, and lands in facts.collector_errors.
    /// </summary>
    internal sealed class Collector
    {
        private readonly Dictionary<string, object> _computer = new Dictionary<string, object>();
        private readonly Dictionary<string, object> _facts = new Dictionary<string, object>();
        private readonly List<string> _errors = new List<string>();

        public static Dictionary<string, object> Identity()
        {
            var product = Wmi.First("SELECT UUID, IdentifyingNumber FROM Win32_ComputerSystemProduct");
            var bios = Wmi.First("SELECT SerialNumber FROM Win32_BIOS");
            var system = Wmi.First("SELECT Manufacturer, Model FROM Win32_ComputerSystem");
            return new Dictionary<string, object>
            {
                ["smbios_uuid"] = Wmi.Str(product, "UUID"),
                ["serial_number"] = Wmi.Str(bios, "SerialNumber") ?? Wmi.Str(product, "IdentifyingNumber"),
                ["hostname"] = Environment.MachineName,
                ["manufacturer"] = Wmi.Str(system, "Manufacturer"),
                ["model"] = Wmi.Str(system, "Model"),
            };
        }

        public Dictionary<string, object> Collect()
        {
            var snapshot = new Dictionary<string, object>();
            Section("computer", Computer);
            Section("os", OperatingSystem);
            Section("disks", () => snapshot["disks"] = Disks());
            Section("adapters", () => snapshot["adapters"] = Adapters());
            Section("software", () => snapshot["software"] = Software());
            Section("drives", Drives);
            Section("tpm", Tpm);
            Section("firmware", Firmware);
            Section("secure_boot_certs", () => { if ((string)_facts["firmware"] == "UEFI") _facts["secure_boot_certs"] = SecureBootCerts.Read(); });
            Section("defender", Defender);
            Section("antivirus", Antivirus);
            Section("hotfixes", Hotfixes);
            Section("pending_reboot", PendingReboot);
            Section("update_history", () => { var updates = History.Updates(); if (updates != null) _facts["update_history"] = updates; });
            Section("power_events", () => _facts["power_events"] = History.PowerEvents());
            Section("monitors", Monitors);
            Section("battery", Battery);
            if (Config.CollectBitLockerKeys && VaultKey.Available) Section("bitlocker_keys", () => snapshot["bitlocker_keys"] = BitLockerKeys());

            _facts["agent"] = Brand.ExeName + " " + Program.Version;
            _facts["collected_at"] = Wmi.Iso(DateTime.Now);
            _facts["collector_errors"] = _errors;
            snapshot["computer"] = _computer;
            snapshot["facts"] = _facts;
            return snapshot;
        }

        private void Section(string name, Action collect)
        {
            try
            {
                collect();
            }
            catch (Exception ex)
            {
                if (ex is System.Reflection.TargetInvocationException wrapped && wrapped.InnerException != null) ex = wrapped.InnerException;
                _errors.Add(name + ": " + ex.GetType().Name + ": " + ex.Message);
                Log.Warn("collecting " + name + " failed: " + ex.Message);
            }
        }

        // --- hardware and OS -------------------------------------------------

        private void Computer()
        {
            foreach (var pair in Identity()) _computer[pair.Key] = pair.Value;

            var system = Wmi.First("SELECT Domain, PartOfDomain, TotalPhysicalMemory, UserName, HypervisorPresent FROM Win32_ComputerSystem");
            _computer["domain"] = Wmi.Str(system, "Domain");
            // Installed RAM (sum of the sticks), not the usable figure Windows reports.
            var sticks = Wmi.Query("SELECT Capacity FROM Win32_PhysicalMemory").Sum(m => Wmi.Long(m, "Capacity") ?? 0);
            var memory = sticks > 0 ? sticks : Wmi.Long(system, "TotalPhysicalMemory");
            if (memory.HasValue) _computer["memory_mb"] = memory.Value / (1024 * 1024);
            // UserName is the console session only; RDP users show up as explorer.exe owners.
            _computer["current_user"] = Wmi.Str(system, "UserName") ?? ExplorerOwners();

            var bios = Wmi.First("SELECT SMBIOSBIOSVersion, ReleaseDate FROM Win32_BIOS");
            _computer["bios_version"] = Wmi.Str(bios, "SMBIOSBIOSVersion");
            _computer["bios_date"] = Wmi.Date(bios, "ReleaseDate");

            var cpus = Wmi.Query("SELECT Name, NumberOfCores, NumberOfLogicalProcessors FROM Win32_Processor");
            _computer["cpu"] = Wmi.Str(cpus.FirstOrDefault(), "Name");
            _computer["cpu_count"] = cpus.Count;
            _facts["cpu_cores"] = cpus.Sum(c => Wmi.Long(c, "NumberOfCores") ?? 0);
            _facts["cpu_threads"] = cpus.Sum(c => Wmi.Long(c, "NumberOfLogicalProcessors") ?? 0);

            var enclosure = Wmi.First("SELECT ChassisTypes, SMBIOSAssetTag FROM Win32_SystemEnclosure");
            var chassis = (enclosure?["ChassisTypes"] as ushort[])?.FirstOrDefault() ?? 0;
            _facts["chassis"] = ChassisName(chassis);
            var assetTag = Wmi.Str(enclosure, "SMBIOSAssetTag");
            if (assetTag != null && !assetTag.Equals("No Asset Tag", StringComparison.OrdinalIgnoreCase)) _facts["smbios_asset_tag"] = assetTag;

            var model = ((Wmi.Str(system, "Model") ?? "") + " " + (Wmi.Str(system, "Manufacturer") ?? "")).ToLowerInvariant();
            _facts["virtual"] = model.Contains("virtual") || model.Contains("vmware") || model.Contains("qemu") || model.Contains("kvm");
        }

        private static string ExplorerOwners()
        {
            var owners = new List<string>();
            foreach (ManagementObject p in Wmi.Query("SELECT Handle FROM Win32_Process WHERE Name = 'explorer.exe'"))
            {
                var result = p.InvokeMethod("GetOwner", null, null);
                var user = Wmi.Str(result, "User");
                if (user == null) continue;
                var domain = Wmi.Str(result, "Domain");
                var name = domain != null ? domain + "\\" + user : user;
                if (!owners.Contains(name)) owners.Add(name);
            }
            return owners.Count == 0 ? null : string.Join(", ", owners);
        }

        private static string ChassisName(int type)
        {
            switch (type)
            {
                case 8: case 9: case 10: case 14: case 31: return "laptop";
                case 30: case 32: return "tablet";
                case 3: case 4: case 5: case 6: case 7: case 13: case 15: case 16: case 35: case 36: return "desktop";
                case 17: case 23: case 28: return "server";
                case 1: case 2: return "other";
                default: return "unknown";
            }
        }

        private void OperatingSystem()
        {
            var os = Wmi.First("SELECT Caption, Version, BuildNumber, OSArchitecture, InstallDate, LastBootUpTime FROM Win32_OperatingSystem");
            // Caption, not the registry ProductName, which still says "Windows 10" on Windows 11.
            _computer["os_name"] = Wmi.Str(os, "Caption");
            _computer["os_version"] = Wmi.Str(os, "Version");
            _computer["os_architecture"] = Wmi.Str(os, "OSArchitecture");
            _computer["os_install_date"] = Wmi.Date(os, "InstallDate");
            _computer["last_boot_at"] = Wmi.Date(os, "LastBootUpTime");

            using (var nt = Hklm.OpenSubKey(@"SOFTWARE\Microsoft\Windows NT\CurrentVersion"))
            {
                var build = nt?.GetValue("CurrentBuild")?.ToString() ?? Wmi.Str(os, "BuildNumber");
                var ubr = nt?.GetValue("UBR");
                _computer["os_build"] = ubr != null ? build + "." + ubr : build;
                var release = nt?.GetValue("DisplayVersion") ?? nt?.GetValue("ReleaseId");
                if (release != null) _facts["os_release"] = release.ToString(); // "24H2"
            }

            var primary = PrimaryAddress();
            if (primary != null)
            {
                _computer["ip_address"] = primary.Item1;
                _computer["mac_address"] = primary.Item2;
            }
        }

        private static Tuple<string, string> PrimaryAddress()
        {
            foreach (var nic in Wmi.Query("SELECT IPAddress, MACAddress, DefaultIPGateway FROM Win32_NetworkAdapterConfiguration WHERE IPEnabled = TRUE"))
            {
                if (Wmi.Strings(nic, "DefaultIPGateway").Length == 0) continue;
                var ipv4 = Wmi.Strings(nic, "IPAddress").FirstOrDefault(IsIpv4);
                if (ipv4 != null) return Tuple.Create(ipv4, Wmi.Str(nic, "MACAddress"));
            }
            return null;
        }

        private static bool IsIpv4(string address) =>
            System.Net.IPAddress.TryParse(address, out var ip) && ip.AddressFamily == AddressFamily.InterNetwork;

        // --- disks and BitLocker ----------------------------------------------

        private List<object> Disks()
        {
            var bitlocker = BitLockerStatus();
            var disks = new List<object>();
            foreach (var d in Wmi.Query("SELECT DeviceID, VolumeName, FileSystem, Size, FreeSpace FROM Win32_LogicalDisk WHERE DriveType = 3"))
            {
                var name = Wmi.Str(d, "DeviceID");
                disks.Add(new Dictionary<string, object>
                {
                    ["name"] = name,
                    ["volume_name"] = Wmi.Str(d, "VolumeName"),
                    ["file_system"] = Wmi.Str(d, "FileSystem"),
                    ["size_bytes"] = Wmi.Long(d, "Size"),
                    ["free_bytes"] = Wmi.Long(d, "FreeSpace"),
                    ["bitlocker"] = name != null && bitlocker.TryGetValue(name, out var state) ? state : null,
                });
            }
            return disks;
        }

        private const string BitLockerScope = @"root\CIMV2\Security\MicrosoftVolumeEncryption";

        private Dictionary<string, string> BitLockerStatus()
        {
            var states = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            List<ManagementBaseObject> volumes;
            try
            {
                volumes = Wmi.Query("SELECT * FROM Win32_EncryptableVolume", BitLockerScope);
            }
            catch (ManagementException)
            {
                return states; // BitLocker not installed (servers without the feature)
            }
            foreach (ManagementObject v in volumes)
            {
                var letter = Wmi.Str(v, "DriveLetter");
                if (letter == null) continue;
                var protection = Wmi.Long(v, "ProtectionStatus") ?? 2;
                var status = v.InvokeMethod("GetConversionStatus", null, null);
                var conversion = Wmi.Long(status, "ConversionStatus") ?? -1;
                var percent = Wmi.Long(status, "EncryptionPercentage") ?? 0;
                var method = EncryptionMethod(Wmi.Long(v, "EncryptionMethod") ?? 0);
                string text;
                switch (conversion)
                {
                    case 0: text = "Off"; break;
                    case 1: text = protection == 1 ? "On" + method : "Suspended" + method; break;
                    case 2: text = "Encrypting " + percent + "%"; break;
                    case 3: text = "Decrypting " + percent + "%"; break;
                    case 4: text = "Encryption paused " + percent + "%"; break;
                    case 5: text = "Decryption paused " + percent + "%"; break;
                    default: text = "Unknown"; break;
                }
                states[letter] = text;
            }
            return states;
        }

        private static string EncryptionMethod(long method)
        {
            switch (method)
            {
                case 1: case 3: return " (AES 128)";
                case 2: case 4: return " (AES 256)";
                case 5: return " (hardware)";
                case 6: return " (XTS-AES 128)";
                case 7: return " (XTS-AES 256)";
                default: return "";
            }
        }

        private List<object> BitLockerKeys()
        {
            var keys = new List<object>();
            foreach (ManagementObject v in Wmi.Query("SELECT * FROM Win32_EncryptableVolume", BitLockerScope))
            {
                var input = v.GetMethodParameters("GetKeyProtectors");
                input["KeyProtectorType"] = 3; // numerical password = the 48-digit recovery key
                var ids = v.InvokeMethod("GetKeyProtectors", input, null)?["VolumeKeyProtectorID"] as string[];
                foreach (var id in ids ?? new string[0])
                {
                    var args = v.GetMethodParameters("GetKeyProtectorNumericalPassword");
                    args["VolumeKeyProtectorID"] = id;
                    var result = v.InvokeMethod("GetKeyProtectorNumericalPassword", args, null);
                    var password = Wmi.Str(result, "NumericalPassword");
                    if (string.IsNullOrEmpty(password)) continue;
                    // Encrypted here; the plaintext never leaves this method.
                    keys.Add(new Dictionary<string, object>
                    {
                        ["drive"] = Wmi.Str(v, "DriveLetter"),
                        ["protector_id"] = id,
                        ["ciphertext"] = VaultKey.Encrypt(password),
                        ["key_id"] = VaultKey.KeyId,
                    });
                }
            }
            return keys;
        }

        // --- physical drive health -----------------------------------------------

        private const string StorageScope = @"root\Microsoft\Windows\Storage";

        /// <summary>
        /// Physical disks with the reliability counters behind
        /// Get-StorageReliabilityCounter: SSD wear, power-on hours, temperature,
        /// error counts. Some controllers (Intel RST/VMD, USB bridges, VMs) do not
        /// pass the counters through; those fields are then null. Windows 7 has no
        /// Storage namespace, so it only gets SMART's predict-failure flag.
        /// </summary>
        private void Drives()
        {
            List<ManagementBaseObject> disks;
            try
            {
                disks = Wmi.Query("SELECT * FROM MSFT_PhysicalDisk", StorageScope);
            }
            catch (ManagementException)
            {
                _facts["drives"] = SmartOnly();
                return;
            }
            var counters = new Dictionary<string, ManagementBaseObject>();
            try
            {
                foreach (var c in Wmi.Query("SELECT * FROM MSFT_StorageReliabilityCounter", StorageScope))
                {
                    var id = Wmi.Str(c, "DeviceId");
                    if (id != null) counters[id] = c;
                }
            }
            catch (ManagementException ex)
            {
                _errors.Add("drives: reliability counters unavailable: " + ex.Message);
            }
            var predicted = PredictFailure();

            _facts["drives"] = disks.Select(d =>
            {
                // The counters usually only come back through the disk's association
                // (what Get-StorageReliabilityCounter does); a plain query is the fallback.
                var c = RelatedCounter(d);
                if (c == null) counters.TryGetValue(Wmi.Str(d, "DeviceId") ?? "", out c);
                var serial = Wmi.Str(d, "SerialNumber")?.TrimEnd('.');
                var drive = new Dictionary<string, object>
                {
                    ["model"] = Wmi.Str(d, "FriendlyName") ?? Wmi.Str(d, "Model"),
                    ["serial"] = serial,
                    ["firmware"] = Wmi.Str(d, "FirmwareVersion"),
                    ["media"] = MediaType(Wmi.Long(d, "MediaType") ?? 0),
                    ["bus"] = BusType(Wmi.Long(d, "BusType") ?? 0),
                    ["size_bytes"] = Wmi.Long(d, "Size"),
                    ["health"] = HealthStatus(Wmi.Long(d, "HealthStatus") ?? 5),
                    ["wear_percent"] = Wmi.Long(c, "Wear"),
                    ["power_on_hours"] = Wmi.Long(c, "PowerOnHours"),
                    ["power_cycles"] = Wmi.Long(c, "StartStopCycleCount"),
                    ["temperature_c"] = Celsius(Wmi.Long(c, "Temperature")),
                    ["temperature_max_c"] = Celsius(Wmi.Long(c, "TemperatureMax")),
                    ["read_errors"] = Wmi.Long(c, "ReadErrorsTotal"),
                    ["write_errors"] = Wmi.Long(c, "WriteErrorsTotal"),
                    ["read_errors_uncorrected"] = Wmi.Long(c, "ReadErrorsUncorrected"),
                    ["write_errors_uncorrected"] = Wmi.Long(c, "WriteErrorsUncorrected"),
                    ["predict_failure"] = predicted.Count == 0 ? (bool?)null : predicted.Any(p => p),
                };
                AddDriveLog(drive, Wmi.Str(d, "DeviceId"));
                return (object)drive;
            }).ToList();
        }

        /// <summary>
        /// Overlay the drive's own SMART / NVMe health log. Windows often leaves
        /// most reliability counters blank for NVMe; the drive's log is the source
        /// those counters come from anyway, so its values win when present.
        /// </summary>
        private void AddDriveLog(Dictionary<string, object> drive, string deviceId)
        {
            if (!int.TryParse(deviceId, out var number)) return;
            try
            {
                var log = DriveHealth.Read(number, drive["bus"] as string);
                if (log == null) return;
                foreach (var pair in log)
                {
                    if (pair.Value != null) drive[pair.Key] = pair.Value;
                }
                drive["source"] = "drive log";
            }
            catch (Exception ex)
            {
                // USB bridges, RAID volumes and some vendor drivers refuse pass-through. Behind a RAID
                // controller that is expected and not worth an error on every report: the card just
                // keeps Windows' own counters.
                if (drive["bus"] as string == "RAID") return;
                _errors.Add("drives: health log for disk " + number + " (" + drive["model"] + "): " + ex.Message);
            }
        }

        private ManagementBaseObject RelatedCounter(ManagementBaseObject disk)
        {
            try
            {
                using (var related = ((ManagementObject)disk).GetRelated("MSFT_StorageReliabilityCounter"))
                {
                    foreach (var counter in related) return counter;
                }
            }
            catch (ManagementException ex)
            {
                _errors.Add("drives: reliability counter for " + Wmi.Str(disk, "FriendlyName") + ": " + ex.Message);
            }
            return null;
        }

        private static long? NonZero(long? value) => value.HasValue && value.Value > 0 ? value : null;

        /// <summary>Drives report 0 or 255 when they have no reading.</summary>
        private static long? Celsius(long? value) => value.HasValue && value.Value > 0 && value.Value < 150 ? value : null;

        /// <summary>SMART's own verdict per drive (root\wmi, needs SMART-capable controllers).</summary>
        private static List<bool> PredictFailure()
        {
            try
            {
                return Wmi.Query("SELECT PredictFailure FROM MSStorageDriver_FailurePredictStatus", @"root\wmi")
                    .Select(s => Wmi.Bool(s, "PredictFailure") == true).ToList();
            }
            catch (ManagementException)
            {
                return new List<bool>();
            }
        }

        private static List<object> SmartOnly()
        {
            var predicted = PredictFailure();
            return Wmi.Query("SELECT Model, SerialNumber, Size, InterfaceType FROM Win32_DiskDrive")
                .Select((d, i) => (object)new Dictionary<string, object>
                {
                    ["model"] = Wmi.Str(d, "Model"),
                    ["serial"] = Wmi.Str(d, "SerialNumber"),
                    ["bus"] = Wmi.Str(d, "InterfaceType"),
                    ["size_bytes"] = Wmi.Long(d, "Size"),
                    ["predict_failure"] = i < predicted.Count ? predicted[i] : (bool?)null,
                }).ToList();
        }

        private static string MediaType(long type)
        {
            switch (type)
            {
                case 3: return "HDD";
                case 4: return "SSD";
                case 5: return "SCM";
                default: return null;
            }
        }

        private static string BusType(long type)
        {
            switch (type)
            {
                case 1: return "SCSI";
                case 3: return "ATA";
                case 7: return "USB";
                case 8: return "RAID";
                case 10: return "SAS";
                case 11: return "SATA";
                case 12: return "SD";
                case 15: return "Virtual";
                case 17: return "NVMe";
                default: return null;
            }
        }

        private static string HealthStatus(long status)
        {
            switch (status)
            {
                case 0: return "Healthy";
                case 1: return "Warning";
                case 2: return "Unhealthy";
                default: return null;
            }
        }

        // --- network ------------------------------------------------------------

        private static List<object> Adapters()
        {
            var names = new Dictionary<string, string>();
            foreach (var a in Wmi.Query("SELECT Index, NetConnectionID FROM Win32_NetworkAdapter WHERE NetConnectionID IS NOT NULL"))
            {
                names[Wmi.Str(a, "Index") ?? ""] = Wmi.Str(a, "NetConnectionID");
            }
            var adapters = new List<object>();
            foreach (var c in Wmi.Query("SELECT Index, Description, MACAddress, IPAddress, DefaultIPGateway, DNSServerSearchOrder, DHCPEnabled FROM Win32_NetworkAdapterConfiguration WHERE IPEnabled = TRUE"))
            {
                names.TryGetValue(Wmi.Str(c, "Index") ?? "", out var connection);
                var description = Wmi.Str(c, "Description");
                adapters.Add(new Dictionary<string, object>
                {
                    ["name"] = connection != null ? connection + " (" + description + ")" : description,
                    ["mac_address"] = Wmi.Str(c, "MACAddress"),
                    ["ip_addresses"] = string.Join(", ", Wmi.Strings(c, "IPAddress")),
                    ["gateway"] = string.Join(", ", Wmi.Strings(c, "DefaultIPGateway")),
                    ["dns_servers"] = string.Join(", ", Wmi.Strings(c, "DNSServerSearchOrder")),
                    ["dhcp_enabled"] = Wmi.Bool(c, "DHCPEnabled"),
                });
            }
            return adapters;
        }

        // --- software (registry, never Win32_Product: that triggers MSI repairs) ---

        private const string UninstallPath = @"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall";

        private static List<object> Software()
        {
            var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            var items = new List<object>();
            foreach (var view in new[] { RegistryView.Registry64, RegistryView.Registry32 })
            {
                using (var root = RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, view))
                {
                    ReadUninstall(root, UninstallPath, seen, items);
                }
            }
            // Per-user installs (Teams, Zoom, Chrome without admin) of whoever is logged on.
            using (var users = RegistryKey.OpenBaseKey(RegistryHive.Users, RegistryView.Registry64))
            {
                foreach (var sid in users.GetSubKeyNames().Where(s => s.StartsWith("S-1-5-21-") && !s.EndsWith("_Classes")))
                {
                    ReadUninstall(users, sid + "\\" + UninstallPath, seen, items);
                }
            }
            return items;
        }

        private static void ReadUninstall(RegistryKey root, string path, HashSet<string> seen, List<object> items)
        {
            using (var uninstall = root.OpenSubKey(path))
            {
                if (uninstall == null) return;
                foreach (var subName in uninstall.GetSubKeyNames())
                {
                    using (var app = uninstall.OpenSubKey(subName))
                    {
                        var name = app?.GetValue("DisplayName")?.ToString()?.Trim();
                        if (string.IsNullOrEmpty(name)) continue;
                        if (Convert.ToInt32(app.GetValue("SystemComponent") ?? 0) == 1) continue;
                        if (app.GetValue("ParentKeyName") != null) continue;
                        // Chrome/Edge "installed" web apps (Gmail, Docs, YouTube...).
                        if ((app.GetValue("UninstallString")?.ToString() ?? "").Contains("--uninstall-app-id")) continue;
                        var releaseType = app.GetValue("ReleaseType")?.ToString() ?? "";
                        if (releaseType.Contains("Update") || releaseType == "Hotfix") continue;
                        var version = app.GetValue("DisplayVersion")?.ToString()?.Trim();
                        if (!seen.Add(name + "\u0001" + version)) continue;
                        items.Add(new Dictionary<string, object>
                        {
                            ["name"] = name,
                            ["vendor"] = app.GetValue("Publisher")?.ToString()?.Trim(),
                            ["version"] = version,
                            ["install_date"] = app.GetValue("InstallDate")?.ToString(),
                            ["install_location"] = app.GetValue("InstallLocation")?.ToString(),
                        });
                    }
                }
            }
        }

        // --- security posture -----------------------------------------------------

        private void Tpm()
        {
            var tpm = Wmi.First("SELECT * FROM Win32_Tpm", @"root\CIMV2\Security\MicrosoftTpm");
            if (tpm == null)
            {
                _facts["tpm"] = new Dictionary<string, object> { ["present"] = false };
                return;
            }
            var spec = Wmi.Str(tpm, "SpecVersion"); // "2.0, 0, 1.59"
            _facts["tpm"] = new Dictionary<string, object>
            {
                ["present"] = true,
                ["version"] = spec?.Split(',')[0].Trim(),
                ["enabled"] = Wmi.Bool(tpm, "IsEnabled_InitialValue"),
                ["activated"] = Wmi.Bool(tpm, "IsActivated_InitialValue"),
                ["manufacturer"] = Wmi.Str(tpm, "ManufacturerIdTxt"),
                ["firmware"] = Wmi.Str(tpm, "ManufacturerVersion"),
            };
        }

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool GetFirmwareType(out int firmwareType);

        private void Firmware()
        {
            string type;
            try
            {
                type = GetFirmwareType(out var ft) ? (ft == 2 ? "UEFI" : ft == 1 ? "BIOS" : "unknown") : "unknown";
            }
            catch (EntryPointNotFoundException)
            {
                type = "unknown"; // Windows 7
            }
            _facts["firmware"] = type;
            using (var key = Hklm.OpenSubKey(@"SYSTEM\CurrentControlSet\Control\SecureBoot\State"))
            {
                var value = key?.GetValue("UEFISecureBootEnabled");
                _facts["secure_boot"] = value == null ? (object)null : Convert.ToInt32(value) == 1;
            }
        }

        private void Defender()
        {
            ManagementBaseObject status;
            try
            {
                status = Wmi.First("SELECT * FROM MSFT_MpComputerStatus", @"root\Microsoft\Windows\Defender");
            }
            catch (ManagementException)
            {
                return; // no Defender namespace (Windows 7 / Server 2012)
            }
            if (status == null) return;
            _facts["defender"] = new Dictionary<string, object>
            {
                ["mode"] = Wmi.Str(status, "AMRunningMode"),
                ["antivirus_enabled"] = Wmi.Bool(status, "AntivirusEnabled"),
                ["realtime"] = Wmi.Bool(status, "RealTimeProtectionEnabled"),
                ["tamper_protected"] = Wmi.Bool(status, "IsTamperProtected"),
                ["signature_version"] = Wmi.Str(status, "AntivirusSignatureVersion"),
                ["signature_updated"] = Wmi.Date(status, "AntivirusSignatureLastUpdated"),
                ["product_version"] = Wmi.Str(status, "AMProductVersion"),
            };
        }

        private void Antivirus()
        {
            List<ManagementBaseObject> products;
            try
            {
                products = Wmi.Query("SELECT displayName, productState FROM AntiVirusProduct", @"root\SecurityCenter2");
            }
            catch (ManagementException)
            {
                return; // Security Center only exists on client SKUs
            }
            _facts["antivirus"] = products.GroupBy(p => Wmi.Str(p, "displayName")).Select(g => g.First()).Select(p =>
            {
                var state = Wmi.Long(p, "productState") ?? 0;
                return (object)new Dictionary<string, object>
                {
                    ["name"] = Wmi.Str(p, "displayName"),
                    ["enabled"] = ((state >> 12) & 0xF) == 1,
                    ["up_to_date"] = ((state >> 4) & 0xF) == 0,
                };
            }).ToList();
        }

        private void Hotfixes()
        {
            var fixes = new List<object>();
            DateTime? newest = null;
            foreach (var q in Wmi.Query("SELECT HotFixID, Description, InstalledOn FROM Win32_QuickFixEngineering"))
            {
                var installed = ParseLooseDate(Wmi.Str(q, "InstalledOn"));
                if (installed.HasValue && (!newest.HasValue || installed > newest)) newest = installed;
                fixes.Add(new Dictionary<string, object>
                {
                    ["id"] = Wmi.Str(q, "HotFixID"),
                    ["description"] = Wmi.Str(q, "Description"),
                    ["installed_on"] = installed?.ToString("yyyy-MM-dd"),
                });
            }
            _facts["hotfixes"] = fixes;
            _facts["last_patch_installed"] = newest?.ToString("yyyy-MM-dd");
        }

        private static DateTime? ParseLooseDate(string text)
        {
            if (string.IsNullOrEmpty(text)) return null;
            if (DateTime.TryParse(text, CultureInfo.InvariantCulture, DateTimeStyles.None, out var d)) return d;
            if (DateTime.TryParse(text, CultureInfo.CurrentCulture, DateTimeStyles.None, out d)) return d;
            // Some builds report InstalledOn as hex FILETIME.
            if (long.TryParse(text, NumberStyles.HexNumber, CultureInfo.InvariantCulture, out var ft))
            {
                try { return DateTime.FromFileTime(ft); } catch (ArgumentOutOfRangeException) { }
            }
            return null;
        }

        private void PendingReboot()
        {
            var reasons = new List<string>();
            if (KeyExists(@"SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending")) reasons.Add("component servicing");
            if (KeyExists(@"SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired")) reasons.Add("windows update");
            using (var sm = Hklm.OpenSubKey(@"SYSTEM\CurrentControlSet\Control\Session Manager"))
            {
                if (sm?.GetValue("PendingFileRenameOperations") is string[] renames && renames.Length > 0) reasons.Add("file rename");
            }
            // Plenty of apps leave PendingFileRenameOperations set for good, so it is
            // listed as a reason but only servicing / Windows Update set the flag.
            _facts["pending_reboot"] = reasons.Any(r => r != "file rename");
            _facts["pending_reboot_reasons"] = reasons;
        }

        private void Monitors()
        {
            List<ManagementBaseObject> found;
            try
            {
                found = Wmi.Query("SELECT ManufacturerName, UserFriendlyName, SerialNumberID, YearOfManufacture FROM WmiMonitorID", @"root\wmi");
            }
            catch (ManagementException)
            {
                return; // VMs and RDP-only servers have no monitor
            }
            _facts["monitors"] = found.Select(m => (object)new Dictionary<string, object>
            {
                ["manufacturer"] = Wmi.Chars(m, "ManufacturerName"),
                ["model"] = Wmi.Chars(m, "UserFriendlyName"),
                ["serial"] = Wmi.Chars(m, "SerialNumberID"),
                ["year"] = Wmi.Long(m, "YearOfManufacture"),
            }).ToList();
        }

        private void Battery()
        {
            List<ManagementBaseObject> design, full;
            try
            {
                design = Wmi.Query("SELECT DesignedCapacity FROM BatteryStaticData", @"root\wmi");
                full = Wmi.Query("SELECT FullChargedCapacity FROM BatteryFullChargedCapacity", @"root\wmi");
            }
            catch (ManagementException)
            {
                return; // desktops
            }
            var designed = design.Sum(b => Wmi.Long(b, "DesignedCapacity") ?? 0);
            var charged = full.Sum(b => Wmi.Long(b, "FullChargedCapacity") ?? 0);
            if (designed <= 0) return;
            _facts["battery"] = new Dictionary<string, object>
            {
                ["designed_mwh"] = designed,
                ["full_charge_mwh"] = charged,
                ["health_percent"] = (int)Math.Round(100.0 * charged / designed),
            };
        }

        private static RegistryKey Hklm => RegistryKey.OpenBaseKey(RegistryHive.LocalMachine, RegistryView.Registry64);

        private static bool KeyExists(string path)
        {
            using (var key = Hklm.OpenSubKey(path))
            {
                return key != null;
            }
        }
    }
}
