using System;
using System.Collections.Generic;
using System.Security.Cryptography;
using System.Text;

namespace Helpdesk.Agent
{
    /// <summary>
    /// The server's BitLocker vault public key, handed out on enroll/check-in.
    /// Recovery passwords are encrypted with it here on the PC, so the server
    /// (and anything between) only ever sees ciphertext. Kept in memory only.
    /// </summary>
    internal static class VaultKey
    {
        private static string _keyId;
        private static RSAParameters _parameters;

        public static bool Available => _keyId != null;

        public static string KeyId => _keyId;

        public static void Update(Dictionary<string, object> response)
        {
            if (!response.TryGetValue("vault", out var value)) return;
            if (!(value is Dictionary<string, object> vault))
            {
                _keyId = null; // server has no vault yet
                return;
            }
            try
            {
                var parameters = new RSAParameters
                {
                    Modulus = Convert.FromBase64String((string)vault["n"]),
                    Exponent = Convert.FromBase64String((string)vault["e"]),
                };
                if (parameters.Modulus.Length < 256) throw new CryptographicException("vault key too small");
                _parameters = parameters;
                _keyId = (string)vault["key_id"];
            }
            catch (Exception ex)
            {
                _keyId = null;
                Log.Error("ignoring bad vault key from server", ex);
            }
        }

        public static string Encrypt(string text)
        {
            using (var rsa = new RSACng())
            {
                rsa.ImportParameters(_parameters);
                return Convert.ToBase64String(rsa.Encrypt(Encoding.UTF8.GetBytes(text), RSAEncryptionPadding.OaepSHA256));
            }
        }
    }
}
