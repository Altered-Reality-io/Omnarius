"""Microsoft Graph client for the support shared mailbox.

App-only auth with a certificate; Exchange RBAC for Applications limits the
app to this one mailbox (see deploy/MAIL.md). Only this module talks to Graph."""

import base64
import os
from functools import cached_property

import httpx
import msal
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from django.conf import settings

from siteconfig import conf

from . import parse
from .backend import MailError

GRAPH = "https://graph.microsoft.com/v1.0"
MESSAGE_FIELDS = (
    "id,internetMessageId,conversationId,receivedDateTime,from,subject,bodyPreview,body,uniqueBody,"
    "hasAttachments,parentFolderId,internetMessageHeaders,toRecipients,ccRecipients"
)
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024


class GraphError(MailError):
    pass


MISSING = "mail settings missing (tenant, client ID, mailbox, and a client secret or certificate + key)"


def has_cert():
    """A certificate is installed on the server. The Docker setup always points
    HELPDESK_MAIL_CERT/KEY at ./secrets/, so a path alone means nothing: there's a
    certificate once either file is there (if only one is, signing in reports the
    missing one rather than quietly using the client secret)."""
    paths = [p for p in (settings.MAIL_CERT, settings.MAIL_KEY) if p]
    return len(paths) == 2 and any(os.path.exists(p) for p in paths)


def configured():
    signs_in = has_cert() or conf.MAIL_CLIENT_SECRET
    return bool(conf.MAIL_TENANT and conf.MAIL_CLIENT and conf.MAIL_MAILBOX and signs_in)


class Mailbox:
    def __init__(self):
        if not configured():
            raise GraphError(MISSING)
        self.base = f"{GRAPH}/users/{conf.MAIL_MAILBOX}"
        self._http = None
        self._folders = None

    @property
    def http(self):
        """Opened again after close(): the worker keeps one Mailbox and closes it after
        every poll, so the next poll needs a new client (the sign-in token is kept)."""
        if self._http is None or self._http.is_closed:
            self._http = httpx.Client(timeout=60)
        return self._http

    @cached_property
    def app(self):
        """Signs in with the certificate when there is one (the server's files), else
        with the client secret saved on the Settings page."""
        authority = f"https://login.microsoftonline.com/{conf.MAIL_TENANT}"
        if not has_cert():
            return msal.ConfidentialClientApplication(conf.MAIL_CLIENT, authority=authority,
                                                      client_credential=conf.MAIL_CLIENT_SECRET)
        with open(settings.MAIL_CERT, "rb") as f:
            thumbprint = x509.load_pem_x509_certificate(f.read()).fingerprint(hashes.SHA1()).hex()
        with open(settings.MAIL_KEY) as f:
            key = f.read()
        return msal.ConfidentialClientApplication(
            conf.MAIL_CLIENT, authority=authority,
            client_credential={"private_key": key, "thumbprint": thumbprint},
        )

    def request(self, method, url, **kwargs):
        result = self.app.acquire_token_for_client(scopes=["https://graph.microsoft.com/.default"])
        if "access_token" not in result:
            raise GraphError(f"token: {result.get('error')}: {result.get('error_description')}")
        headers = kwargs.pop("headers", {})
        # Immutable IDs don't change when a message moves, so a ticket can still
        # find its email after someone files it by hand in Outlook.
        prefer = ", ".join(filter(None, ['IdType="ImmutableId"', headers.pop("Prefer", "")]))
        headers = {"Authorization": f"Bearer {result['access_token']}", "Prefer": prefer, **headers}
        url = url if url.startswith("https://") else f"{self.base}/{url}"
        response = self.http.request(method, url, headers=headers, **kwargs)
        if response.status_code >= 400:
            raise GraphError(f"{method} {url.split('?')[0]} -> {response.status_code}: {response.text[:300]}",
                             response.status_code)
        return response.json() if response.content else {}

    def inbox_changes(self, delta_link="", since=None):
        return self.folder_changes("inbox", delta_link)

    def folder_changes(self, folder, delta_link="", since=None):
        """New/changed messages in a well-known folder since the last call. Returns
        ([(id, receivedDateTime)], next delta link). Moved-out and deleted ones come
        back as @removed and are skipped."""
        url = delta_link or f"mailFolders/{folder}/messages/delta?$select=id,receivedDateTime"
        ids = []
        while True:
            page = self.request("GET", url, headers={"Prefer": "odata.maxpagesize=100"})
            ids += [(m["id"], m.get("receivedDateTime") or "") for m in page.get("value", []) if "@removed" not in m]
            if "@odata.nextLink" in page:
                url = page["@odata.nextLink"]
            else:
                return ids, page["@odata.deltaLink"]

    def message(self, graph_id):
        return self.request("GET", f"messages/{graph_id}?$select={MESSAGE_FIELDS}",
                            headers={"Prefer": 'outlook.body-content-type="text"'})

    def attachments(self, graph_id):
        """File attachments as (name, content type, bytes, is_inline). Attached emails and
        anything over the size cap are listed in `skipped` instead."""
        files, skipped = [], []
        budget = parse.AttachmentBudget()
        url = f"messages/{graph_id}/attachments"
        while url:
            page = self.request("GET", url)
            for a in page.get("value", []):
                name = str(a.get("name") or "attachment")
                if budget.count >= parse.MAX_ATTACHMENTS:  # full: name it, don't decode it
                    skipped.append(f"{name} (too many attachments)")
                    continue
                encoded = a.get("contentBytes")
                if a.get("@odata.type") != "#microsoft.graph.fileAttachment" or not encoded or not isinstance(encoded, str):
                    skipped.append(name)
                    continue
                # The decoded size, from the text itself: "size" is only what Graph says.
                if len(encoded) * 3 // 4 > MAX_ATTACHMENT_BYTES + 3:
                    skipped.append(f"{name} (too big)")
                    continue
                try:
                    data = base64.b64decode(encoded, validate=True)
                except (ValueError, TypeError):
                    skipped.append(f"{name} (can't be read)")
                    continue
                if len(data) > MAX_ATTACHMENT_BYTES:
                    skipped.append(f"{name} (too big)")
                    continue
                why = budget.take(len(data))
                if why:
                    skipped.append(f"{name} ({why})")
                    continue
                files.append((name, a.get("contentType") or "", data, bool(a.get("isInline"))))
            url = page.get("@odata.nextLink")
            if budget.count >= parse.MAX_ATTACHMENTS and len(skipped) > 2 * parse.MAX_ATTACHMENTS:
                skipped.append("more attachments (not read)")
                break
        return files, skipped

    def folders(self):
        """Folder path -> id. Walks the normal tree, then also names the folders
        recent messages live in: the Quick Step "Completed" folder doesn't show up
        in Graph's folder listing but its messages do."""
        if self._folders is not None:
            return self._folders
        names = {}

        def walk(url, prefix):
            while url:
                page = self.request("GET", url)
                for f in page.get("value", []):
                    path = prefix + f["displayName"]
                    names[path.lower()] = f["id"]
                    if f.get("childFolderCount"):
                        walk(f"mailFolders/{f['id']}/childFolders?$top=100&includeHiddenFolders=true", path + "/")
                url = page.get("@odata.nextLink")

        walk("mailFolders/msgfolderroot/childFolders?$top=100&includeHiddenFolders=true", "")
        known = set(names.values())
        recent = self.request("GET", "messages?$select=parentFolderId&$top=500&$orderby=receivedDateTime desc")
        for folder_id in {m["parentFolderId"] for m in recent.get("value", [])} - known:
            names.setdefault(self.request("GET", f"mailFolders/{folder_id}")["displayName"].lower(), folder_id)
        self._folders = names
        return names

    def file_from_inbox(self, graph_id, folder):
        """Move a message to `folder` only if it's still in the Inbox. Returns
        "moved", "already filed" (someone handled it in Outlook) or "gone"."""
        try:
            parent = self.request("GET", f"messages/{graph_id}?$select=parentFolderId")["parentFolderId"]
        except GraphError as exc:
            if exc.status == 404:
                return "gone"
            raise
        if parent != self.request("GET", "mailFolders/inbox?$select=id")["id"]:
            return "already filed"
        self.move(graph_id, folder)
        return "moved"

    def send_reply(self, graph_id, to, html, subject):
        """Reply in the thread of `graph_id` from the shared mailbox. Graph's createReply
        keeps the quoted history and threading headers, but picks its own recipients
        (Reply-To, for one), so we replace them with `to`.
        Returns the draft (id, internetMessageId) as it was just before sending."""
        draft = self.request("POST", f"messages/{graph_id}/createReply", json={"comment": html})
        self.request("PATCH", f"messages/{draft['id']}", json={
            "subject": subject, "toRecipients": [{"emailAddress": {"address": to}}],
            "ccRecipients": [], "bccRecipients": [],
        })
        return self._send(draft["id"])

    def send_new(self, to, html, subject, *, in_reply_to=None, conversation=None):
        """A new message (for tickets that never came in by email)."""
        draft = self.request("POST", "messages", json={
            "subject": subject, "body": {"contentType": "html", "content": html},
            "toRecipients": [{"emailAddress": {"address": to}}],
        })
        return self._send(draft["id"])

    def _send(self, draft_id):
        """Every send ends here. The last check before mail leaves: read the draft back and
        refuse unless each recipient on it is in our organization."""
        sent = self.request("GET", f"messages/{draft_id}?$select=id,internetMessageId,conversationId,"
                                   "toRecipients,ccRecipients,bccRecipients")
        recipients = [(r.get("emailAddress") or {}).get("address") or ""
                      for key in ("toRecipients", "ccRecipients", "bccRecipients") for r in sent.get(key) or []]
        outside = [address for address in recipients if not parse.is_internal(address)]
        if outside or not recipients:
            self.request("DELETE", f"messages/{draft_id}")
            raise GraphError(f"Refused to send outside the organization: {', '.join(outside) or 'no recipients'}")
        self.request("POST", f"messages/{draft_id}/send")
        return sent

    def close(self):
        if self._http is not None:
            self._http.close()
            self._http = None

    def move(self, graph_id, folder):
        folder_id = self.folders().get(folder.lower())
        if not folder_id:
            raise GraphError(f'no folder named "{folder}" in the mailbox')
        return self.request("POST", f"messages/{graph_id}/move", json={"destinationId": folder_id})
