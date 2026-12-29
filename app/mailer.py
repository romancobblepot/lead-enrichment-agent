"""Send mail through the Gmail API with a send-only OAuth refresh token."""
from __future__ import annotations

import base64
import html
from email.message import EmailMessage

import httpx

TOKEN_URL = "https://oauth2.googleapis.com/token"
SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"


class MailError(Exception):
    def __init__(self, message: str, maybe_sent: bool = False) -> None:
        super().__init__(message)
        self.maybe_sent = maybe_sent


def html_body(body: str, app_url: str, rich: str = "") -> str:
    """`rich`, or else the plain text as written, followed by a button to the web app."""
    url = html.escape(app_url)
    content = rich or f'<div style="white-space:pre-wrap;font-size:14px;line-height:1.5">{html.escape(body)}</div>'
    button = "" if f'href="{url}"' in content else (  # the lead email places its own button higher up
        f'<p style="margin:24px 0 8px"><a href="{url}" style="display:inline-block;background:#14532d;color:#ffffff;'
        'padding:12px 22px;border-radius:6px;text-decoration:none;font-weight:bold">Open the lead app</a></p>'
        f'<p style="font-size:12px;color:#6b7280">Or open this link: <a href="{url}">{url}</a></p>')
    return ('<!doctype html><html><body style="margin:0;padding:24px;font-family:Arial,sans-serif;color:#1f2933">'
            f'{content}{button}</body></html>')


class GmailMailer:
    def __init__(self, client_id: str, client_secret: str, refresh_token: str,
                 transport: httpx.BaseTransport | None = None, app_url: str = "") -> None:
        if not (client_id and client_secret and refresh_token):
            raise MailError("Gmail credentials are not configured")
        self._form = {"client_id": client_id, "client_secret": client_secret,
                      "refresh_token": refresh_token, "grant_type": "refresh_token"}
        self._transport = transport
        self._app_url = app_url

    def check(self) -> None:
        """Prove the refresh token still works, before anything is paid for."""
        try:
            with httpx.Client(timeout=30, transport=self._transport) as http:
                token = http.post(TOKEN_URL, data=self._form)
        except httpx.HTTPError as exc:
            raise MailError(f"cannot reach Google: {type(exc).__name__}") from exc
        if token.status_code != 200:
            raise MailError(f"Google sign-in failed (HTTP {token.status_code}): {token.text[:200]}")

    def send(self, to: list[str], subject: str, body: str,
             attachments: list[tuple[str, bytes, str]] | None = None, html: str = "",
             cc: list[str] | None = None, bcc: list[str] | None = None) -> str:
        if not to:
            raise MailError("no recipients configured")
        message = EmailMessage()
        message["To"] = ", ".join(to)
        if cc:
            message["Cc"] = ", ".join(cc)
        if bcc:  # Gmail delivers to these and removes the header from what recipients receive
            message["Bcc"] = ", ".join(bcc)
        message["Subject"] = subject
        if self._app_url:
            link = "" if self._app_url in body else f"\n\nOpen the lead app: {self._app_url}"
            message.set_content(f"{body.rstrip()}{link}\n")
            message.add_alternative(html_body(body, self._app_url, html), subtype="html")
        else:
            message.set_content(body)
            if html:
                message.add_alternative(html, subtype="html")
        for filename, content, mime in attachments or []:
            main, sub = mime.split("/", 1)
            message.add_attachment(content, maintype=main, subtype=sub, filename=filename)
        sending = False
        try:
            with httpx.Client(timeout=60, transport=self._transport) as http:
                token = http.post(TOKEN_URL, data=self._form)
                if token.status_code != 200:
                    raise MailError(f"Google sign-in failed (HTTP {token.status_code}): {token.text[:200]}")
                sending = True
                sent = http.post(SEND_URL, headers={"Authorization": f"Bearer {token.json()['access_token']}"},
                                 json={"raw": base64.urlsafe_b64encode(message.as_bytes()).decode()})
                if sent.status_code != 200:
                    raise MailError(f"Gmail send failed (HTTP {sent.status_code}): {sent.text[:200]}",
                                    maybe_sent=sent.status_code >= 500)
                return sent.json().get("id", "")
        except httpx.HTTPError as exc:
            unsent = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
            raise MailError(f"cannot reach Google: {type(exc).__name__}",
                            maybe_sent=sending and not unsent) from exc
