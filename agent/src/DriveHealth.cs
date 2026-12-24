using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.IO;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;

namespace Helpdesk.Agent
{
    /// <summary>
    /// Reads a drive's own health data, for when Windows' reliability counters
    /// are mostly blank (typical with the inbox NVMe driver):
    ///   NVMe:  the SMART / Health Information log page (log 02h) through
    ///          IOCTL_STORAGE_QUERY_PROPERTY, as in Microsoft's stornvme docs.
    ///   ATA:   SMART READ DATA through SMART_RCV_DRIVE_DATA.
    /// Both need the handle to \\.\PhysicalDriveN, i.e. Administrator / SYSTEM.
    /// Nothing here writes to the drive.
    /// </summary>
    internal static class DriveHealth
    {
        public static Dictionary<string, object> Read(int diskNumber, string bus)
        {
            using (var handle = Open(diskNumber))
            {
                if (bus == "NVMe") return Nvme(handle);
                // RAID: Intel RST "RAID On" (the Dell default) reports even a single plain disk as RAID.
                // Its driver passes SMART through on some models and not others, so it is worth a try.
                if (bus == "SATA" || bus == "ATA" || bus == "RAID") return Ata(handle);
                return null;
            }
        }

        // --- NVMe ---------------------------------------------------------------

        private const uint IoctlStorageQueryProperty = 0x002D1400;
        private const int StorageDeviceProtocolSpecificProperty = 50;
        private const int ProtocolTypeNvme = 3;
        private const int NvmeDataTypeLogPage = 2;
        private const int NvmeLogHealthInfo = 2;
        private const int ProtocolDataSize = 40; // STORAGE_PROTOCOL_SPECIFIC_DATA
        private const int HealthLogSize = 512;

        private static Dictionary<string, object> Nvme(SafeFileHandle handle)
        {
            // STORAGE_PROPERTY_QUERY header (PropertyId, QueryType) followed by
            // STORAGE_PROTOCOL_SPECIFIC_DATA in AdditionalParameters, then room for the log.
            var buffer = new byte[8 + ProtocolDataSize + HealthLogSize];
            PutInt(buffer, 0, StorageDeviceProtocolSpecificProperty);
            PutInt(buffer, 4, 0);                       // PropertyStandardQuery
            PutInt(buffer, 8, ProtocolTypeNvme);
            PutInt(buffer, 12, NvmeDataTypeLogPage);
            PutInt(buffer, 16, NvmeLogHealthInfo);      // ProtocolDataRequestValue
            PutInt(buffer, 20, 0);                      // ProtocolDataRequestSubValue
            PutInt(buffer, 24, ProtocolDataSize);       // ProtocolDataOffset
            PutInt(buffer, 28, HealthLogSize);          // ProtocolDataLength

            Ioctl(handle, IoctlStorageQueryProperty, buffer, buffer.Length, buffer);

            // Reply is STORAGE_PROTOCOL_DATA_DESCRIPTOR: Version, Size, then the
            // protocol data struct whose ProtocolDataOffset locates the log.
            var offset = 8 + BitConverter.ToInt32(buffer, 8 + 16);
            var length = BitConverter.ToInt32(buffer, 8 + 20);
            if (length < HealthLogSize || offset + HealthLogSize > buffer.Length)
            {
                throw new InvalidDataException("short NVMe health log (" + length + " bytes)");
            }
            var log = new byte[HealthLogSize];
            Buffer.BlockCopy(buffer, offset, log, 0, HealthLogSize);

            var kelvin = BitConverter.ToUInt16(log, 1);
            return new Dictionary<string, object>
            {
                ["critical_warning"] = (int)log[0],
                ["temperature_c"] = kelvin > 0 ? kelvin - 273 : (int?)null,
                ["available_spare_percent"] = (int)log[3],
                ["available_spare_threshold"] = (int)log[4],
                ["wear_percent"] = (int)log[5],          // "Percentage Used"; can exceed 100
                ["data_read_bytes"] = Units(log, 32),
                ["data_written_bytes"] = Units(log, 48),
                ["power_cycles"] = Low64(log, 112),
                ["power_on_hours"] = Low64(log, 128),
                ["unsafe_shutdowns"] = Low64(log, 144),
                ["media_errors"] = Low64(log, 160),
                ["error_log_entries"] = Low64(log, 176),
            };
        }

        /// <summary>NVMe "data units" are thousands of 512-byte sectors.</summary>
        private static long Units(byte[] log, int offset) => Low64(log, offset) * 512000L;

        /// <summary>The counters are 128-bit; the low 64 bits are plenty.</summary>
        private static long Low64(byte[] log, int offset) => (long)BitConverter.ToUInt64(log, offset);

        // --- ATA SMART -----------------------------------------------------------

        private const uint SmartRcvDriveData = 0x0007C088;

        private static Dictionary<string, object> Ata(SafeFileHandle handle)
        {
            // SENDCMDINPARAMS (packed): cBufferSize, IDEREGS[8], bDriveNumber, 3+16 reserved.
            var input = new byte[32];
            PutInt(input, 0, 512);
            input[4] = 0xD0;  // feature: SMART READ DATA
            input[5] = 1;     // sector count
            input[6] = 1;     // sector number
            input[7] = 0x4F;  // cylinder low  (SMART signature)
            input[8] = 0xC2;  // cylinder high
            input[9] = 0xA0;  // drive/head
            input[10] = 0xB0; // command: SMART
            // SENDCMDOUTPARAMS: cBufferSize, DRIVERSTATUS[12], then 512 bytes of data.
            var output = new byte[16 + 512];
            Ioctl(handle, SmartRcvDriveData, input, input.Length, output);

            var attributes = new Dictionary<int, Tuple<int, long>>(); // id -> (normalized value, raw)
            for (var i = 0; i < 30; i++)
            {
                var at = 16 + 2 + i * 12;
                int id = output[at];
                if (id == 0) continue;
                long raw = 0;
                for (var b = 5; b >= 0; b--) raw = (raw << 8) | output[at + 5 + b];
                attributes[id] = Tuple.Create((int)output[at + 3], raw);
            }
            // A driver that accepts the request but passes nothing back (seen behind RAID controllers).
            if (attributes.Count == 0) throw new InvalidDataException("no SMART attributes returned");

            long? Raw(int id, long mask = -1) => attributes.TryGetValue(id, out var a) ? a.Item2 & mask : (long?)null;
            int? Life(params int[] ids)
            {
                // Vendors' "life left" attributes count down from 100 in the normalized value.
                foreach (var id in ids)
                {
                    if (attributes.TryGetValue(id, out var a) && a.Item1 > 0 && a.Item1 <= 100) return 100 - a.Item1;
                }
                return null;
            }

            var temperature = Raw(194, 0xFF) ?? Raw(190, 0xFF);
            var lbasWritten = Raw(241);
            return new Dictionary<string, object>
            {
                ["power_on_hours"] = Raw(9, 0xFFFFFFFF),
                ["power_cycles"] = Raw(12, 0xFFFFFFFF),
                ["temperature_c"] = temperature > 0 && temperature < 120 ? temperature : null,
                // 231 SSD life left, 233 Intel media wearout, 177 Samsung wear leveling, 202 Crucial/Micron.
                ["wear_percent"] = Life(231, 233, 177, 202),
                ["reallocated_sectors"] = Raw(5, 0xFFFFFFFF),
                ["pending_sectors"] = Raw(197, 0xFFFFFFFF),
                ["uncorrectable_sectors"] = Raw(198, 0xFFFFFFFF),
                ["data_written_bytes"] = lbasWritten.HasValue ? lbasWritten * 512 : null,
            };
        }

        // --- plumbing -----------------------------------------------------------------

        private static void PutInt(byte[] buffer, int offset, int value) =>
            Buffer.BlockCopy(BitConverter.GetBytes(value), 0, buffer, offset, 4);

        private static SafeFileHandle Open(int diskNumber)
        {
            const uint GenericRead = 0x80000000, GenericWrite = 0x40000000, ShareReadWrite = 3, OpenExisting = 3;
            var path = @"\\.\PhysicalDrive" + diskNumber;
            // SMART over ATA needs write access to the handle (not to the disk's data).
            var handle = CreateFile(path, GenericRead | GenericWrite, ShareReadWrite, IntPtr.Zero, OpenExisting, 0, IntPtr.Zero);
            if (handle.IsInvalid) handle = CreateFile(path, GenericRead, ShareReadWrite, IntPtr.Zero, OpenExisting, 0, IntPtr.Zero);
            if (handle.IsInvalid) throw new Win32Exception(Marshal.GetLastWin32Error(), "open " + path);
            return handle;
        }

        private static void Ioctl(SafeFileHandle handle, uint code, byte[] input, int inputLength, byte[] output)
        {
            if (!DeviceIoControl(handle, code, input, inputLength, output, output.Length, out _, IntPtr.Zero))
            {
                throw new Win32Exception(Marshal.GetLastWin32Error());
            }
        }

        [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
        private static extern SafeFileHandle CreateFile(string name, uint access, uint share, IntPtr security,
            uint disposition, uint flags, IntPtr template);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool DeviceIoControl(SafeFileHandle device, uint code, byte[] input, int inputSize,
            byte[] output, int outputSize, out int returned, IntPtr overlapped);
    }
}
