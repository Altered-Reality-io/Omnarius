using System;
using System.Collections.Generic;
using System.IO;
using System.IO.Compression;
using System.Net;
using System.Net.Security;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using System.Text;
using System.Web.Script.Serialization;

namespace Helpdesk.Agent
{
    internal sealed class ApiException : Exception
    {
        public ApiException(int status, string message) : base(message) { Status = status; }
        public int Status { get; }
    }

    /// <summary>
    /// JSON over HTTPS to /api/agent/v1/. Unlike the Spiceworks agent, the
    /// server certificate must validate (or match the configured pin).
    /// </summary>
    internal static class ApiClient
    {
        private static readonly JavaScriptSerializer Json = new JavaScriptSerializer { MaxJsonLength = int.MaxValue };

        static ApiClient()
        {
            // TLS 1.2, plus 1.3 where the OS might have it (12288 = Tls13, not in the 4.8 enum on
            // every box). Never on Windows 7 (6.1): it has no TLS 1.3, and asking for it there can
            // fail the handshake. (Windows 8 and later all report 6.2+ to an unmanifested exe.)
            var protocols = SecurityProtocolType.Tls12;
            if (Environment.OSVersion.Version >= new Version(6, 2)) protocols |= (SecurityProtocolType)12288;
            ServicePointManager.SecurityProtocol = protocols;
            ServicePointManager.ServerCertificateValidationCallback = ValidateCertificate;
        }

        private static bool ValidateCertificate(object sender, X509Certificate certificate, X509Chain chain, SslPolicyErrors errors)
        {
            var pin = Config.CertSha256;
            if (string.IsNullOrEmpty(pin))
            {
                if (errors != SslPolicyErrors.None) Log.Warn("server certificate rejected: " + errors);
                return errors == SslPolicyErrors.None;
            }
            using (var sha = SHA256.Create())
            {
                var actual = BitConverter.ToString(sha.ComputeHash(certificate.GetRawCertData())).Replace("-", "");
                if (actual != pin) Log.Warn("server certificate " + actual + " does not match CertSha256 in the registry. " +
                                             "If the certificate changed on purpose, update or delete that value.");
                return actual == pin;
            }
        }

        public static Dictionary<string, object> Post(string path, object body, string token = null)
        {
            var url = Config.ServerUrl + "/api/agent/v1/" + path;
            // The token and BitLocker escrow only ever go over HTTPS, and never follow a redirect elsewhere.
            if (!url.StartsWith("https://", StringComparison.OrdinalIgnoreCase))
            {
                throw new ApiException(0, "ServerUrl must be an https:// address");
            }
            var payload = Encoding.UTF8.GetBytes(Json.Serialize(body));
            var request = (HttpWebRequest)WebRequest.Create(url);
            request.Method = "POST";
            request.AllowAutoRedirect = false;
            request.ContentType = "application/json";
            request.UserAgent = Brand.ExeName + "/" + Program.Version;
            request.Timeout = 60000;
            request.ReadWriteTimeout = 120000;
            if (token != null) request.Headers[HttpRequestHeader.Authorization] = "Bearer " + token;
            if (payload.Length > 8192)
            {
                payload = Gzip(payload);
                request.Headers[HttpRequestHeader.ContentEncoding] = "gzip";
            }
            request.ContentLength = payload.Length;
            using (var stream = request.GetRequestStream())
            {
                stream.Write(payload, 0, payload.Length);
            }

            try
            {
                using (var response = (HttpWebResponse)request.GetResponse())
                {
                    // Redirects are not followed, so they arrive here: anything but 2xx is a failure.
                    var status = (int)response.StatusCode;
                    if (status < 200 || status > 299)
                    {
                        throw new ApiException(status, "unexpected HTTP " + status + " " + response.StatusDescription +
                                                       " (redirect to " + response.Headers[HttpResponseHeader.Location] + "?)");
                    }
                    return Parse(response);
                }
            }
            catch (WebException ex) when (ex.Response is HttpWebResponse error)
            {
                using (error)
                {
                    var detail = Parse(error);
                    throw new ApiException((int)error.StatusCode, detail.TryGetValue("error", out var e) ? e?.ToString() : error.StatusDescription);
                }
            }
        }

        private static Dictionary<string, object> Parse(HttpWebResponse response)
        {
            using (var reader = new StreamReader(response.GetResponseStream(), Encoding.UTF8))
            {
                var text = reader.ReadToEnd();
                try
                {
                    return Json.Deserialize<Dictionary<string, object>>(text) ?? new Dictionary<string, object>();
                }
                catch (ArgumentException)
                {
                    return new Dictionary<string, object>();
                }
            }
        }

        private static byte[] Gzip(byte[] data)
        {
            using (var output = new MemoryStream())
            {
                using (var gz = new GZipStream(output, CompressionLevel.Optimal))
                {
                    gz.Write(data, 0, data.Length);
                }
                return output.ToArray();
            }
        }

        public static string ToJson(object value) => Json.Serialize(value);
    }
}
