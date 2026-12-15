
import html
import json
import logging
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from app.core.config import settings

logger = logging.getLogger(__name__)

BREVO_EMAIL_API_URL = "https://api.brevo.com/v3/smtp/email"

BRAND_NAME = "ONTIME SUBDATA LTD"
BRAND_COLOR = "#155EEF"
DARK_COLOR = "#14213D"
MUTED_COLOR = "#667085"


def _email_layout(
    title: str,
    subtitle: str,
    content: str,
) -> str:
    """Build a responsive, branded HTML email."""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta name="color-scheme" content="light">
    <title>{html.escape(title)}</title>
</head>
<body style="
    margin:0;
    padding:0;
    background-color:#F2F5FA;
    font-family:Arial,Helvetica,sans-serif;
    color:{DARK_COLOR};
">
    <table role="presentation" width="100%" cellspacing="0"
           cellpadding="0" border="0"
           style="background-color:#F2F5FA;padding:35px 12px;">
        <tr>
            <td align="center">

                <table role="presentation" width="100%"
                       cellspacing="0" cellpadding="0" border="0"
                       style="
                           max-width:580px;
                           background-color:#FFFFFF;
                           border-radius:14px;
                           overflow:hidden;
                       ">

                    <!-- Brand header -->
                    <tr>
                        <td align="center"
                            style="
                                background-color:{BRAND_COLOR};
                                padding:30px 24px;
                            ">
                            <div style="
                                display:inline-block;
                                border:2px solid #FFFFFF;
                                border-radius:12px;
                                padding:10px 15px;
                                color:#FFFFFF;
                                font-size:22px;
                                font-weight:bold;
                                letter-spacing:1px;
                            ">
                                ONTIME
                            </div>

                            <h1 style="
                                color:#FFFFFF;
                                font-size:21px;
                                margin:15px 0 5px;
                                font-weight:700;
                            ">
                                {BRAND_NAME}
                            </h1>

                            <p style="
                                color:#EAF1FF;
                                font-size:12px;
                                margin:0;
                                letter-spacing:1px;
                            ">
                                YOUR TRUSTED DIGITAL SERVICES PARTNER
                            </p>
                        </td>
                    </tr>

                    <!-- Email content -->
                    <tr>
                        <td style="padding:35px 30px 30px;">
                            <h2 style="
                                color:{DARK_COLOR};
                                font-size:23px;
                                line-height:1.35;
                                margin:0 0 10px;
                            ">
                                {html.escape(title)}
                            </h2>

                            <p style="
                                color:{MUTED_COLOR};
                                font-size:14px;
                                line-height:1.7;
                                margin:0 0 25px;
                            ">
                                {html.escape(subtitle)}
                            </p>

                            {content}
                        </td>
                    </tr>

                    <!-- Security footer -->
                    <tr>
                        <td style="
                            background-color:#F8FAFC;
                            border-top:1px solid #E8EDF4;
                            padding:25px 30px;
                            text-align:center;
                        ">
                            <p style="
                                color:{DARK_COLOR};
                                font-size:13px;
                                font-weight:bold;
                                margin:0 0 8px;
                            ">
                                Stay secure. Stay protected.
                            </p>

                            <p style="
                                color:{MUTED_COLOR};
                                font-size:12px;
                                line-height:1.7;
                                margin:0 0 15px;
                            ">
                                This is an automated email from
                                ONTIME SUBDATA LTD. Please do not
                                reply directly to this message.
                            </p>

                            <p style="
                                color:#98A2B3;
                                font-size:11px;
                                margin:0;
                            ">
                                &copy; 2026 ONTIME SUBDATA LTD.
                                All rights reserved.
                            </p>
                        </td>
                    </tr>

                </table>

            </td>
        </tr>
    </table>
</body>
</html>
"""


def _send_email(
    recipient_email: str,
    subject: str,
    text_body: str,
    html_body: str,
) -> None:
    """Send a branded transactional email using Brevo HTTPS API."""

    api_key = (settings.BREVO_API_KEY or "").strip()
    sender_email = (settings.SMTP_FROM_EMAIL or "").strip()
    sender_name = (
        settings.SMTP_FROM_NAME or BRAND_NAME
    ).strip()

    if not api_key:
        raise ValueError("BREVO_API_KEY is not configured.")

    if not sender_email:
        raise ValueError("SMTP_FROM_EMAIL is not configured.")

    if not recipient_email or "@" not in recipient_email:
        raise ValueError("A valid recipient email is required.")

    payload = {
        "sender": {
            "name": sender_name,
            "email": sender_email,
        },
        "to": [
            {"email": recipient_email}
        ],
        "subject": subject,
        "textContent": text_body,
        "htmlContent": html_body,
    }

    request = Request(
        BREVO_EMAIL_API_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "accept": "application/json",
            "api-key": api_key,
            "content-type": "application/json",
        },
        method="POST",
    )

    try:
        with urlopen(request, timeout=30) as response:
            result = json.loads(
                response.read().decode("utf-8")
            )

            message_id = result.get("messageId")

            logger.info(
                "Brevo accepted email. message_id=%s",
                message_id,
            )

    except HTTPError as exc:
        error_body = exc.read().decode(
            "utf-8",
            errors="replace",
        )

        logger.error(
            "Brevo API error. HTTP %s: %s",
            exc.code,
            error_body,
        )

        raise RuntimeError(
            f"Brevo rejected the email request "
            f"(HTTP {exc.code})."
        ) from exc

    except (URLError, TimeoutError) as exc:
        logger.exception(
            "Could not connect to Brevo HTTPS API."
        )

        raise RuntimeError(
            "Could not connect to Brevo email service."
        ) from exc


def send_password_reset_otp_email(
    recipient_email: str,
    otp: str,
) -> None:
    """Send a professional password-reset OTP email."""

    safe_otp = html.escape(str(otp))

    content = f"""
        <p style="
            color:{DARK_COLOR};
            font-size:14px;
            line-height:1.7;
            margin:0 0 20px;
        ">
            We received a request to reset the password
            associated with your ONTIME SUBDATA LTD account.
        </p>

        <div style="
            background-color:#F0F5FF;
            border:1px solid #D6E4FF;
            border-radius:12px;
            padding:25px 15px;
            text-align:center;
            margin:20px 0;
        ">
            <p style="
                color:{MUTED_COLOR};
                font-size:12px;
                font-weight:bold;
                letter-spacing:1.5px;
                margin:0 0 12px;
            ">
                YOUR VERIFICATION CODE
            </p>

            <div style="
                color:{BRAND_COLOR};
                font-size:36px;
                font-weight:bold;
                letter-spacing:9px;
                margin:0;
            ">
                {safe_otp}
            </div>

            <p style="
                color:{MUTED_COLOR};
                font-size:12px;
                margin:15px 0 0;
            ">
                Enter this code in your app to continue.
            </p>
        </div>

        <div style="
            background-color:#FFF8E7;
            border-left:4px solid #E9A23B;
            border-radius:5px;
            padding:15px;
            margin:25px 0;
        ">
            <p style="
                color:#8A5A12;
                font-size:13px;
                line-height:1.6;
                margin:0;
            ">
                <strong>Important:</strong>
                This verification code expires in 5 minutes.
                Never share it with anyone, including someone
                claiming to represent our company.
            </p>
        </div>

        <p style="
            color:{MUTED_COLOR};
            font-size:13px;
            line-height:1.7;
            margin:20px 0 0;
        ">
            If you did not request a password reset,
            please ignore this email. Your account remains
            protected.
        </p>
    """

    html_body = _email_layout(
        title="Password Reset Verification",
        subtitle="Secure access to your account with the verification code below.",
        content=content,
    )

    text_body = f"""
ONTIME SUBDATA LTD

PASSWORD RESET VERIFICATION

We received a request to reset your account password.

Your verification code is: {otp}

This code expires in 5 minutes.

Never share this code with anyone.

If you did not request a password reset, please ignore this email.

ONTIME SUBDATA LTD
Your trusted digital services partner.
"""

    _send_email(
        recipient_email=recipient_email,
        subject="Your Password Reset Code | ONTIME SUBDATA LTD",
        text_body=text_body.strip(),
        html_body=html_body,
    )


def send_transaction_pin_reset_otp_email(recipient_email: str, otp: str) -> None:
    """Deliver the purpose-specific transaction PIN recovery code."""
    safe_otp = html.escape(str(otp))
    content = f"""
      <p style="color:{DARK_COLOR};font-size:14px;line-height:1.7">A request was made to reset the transaction PIN on your ONTIME account.</p>
      <div style="background:#F0F5FF;border:1px solid #D6E4FF;border-radius:12px;padding:24px;text-align:center;margin:20px 0">
        <p style="color:{MUTED_COLOR};font-size:12px;font-weight:bold;letter-spacing:1.5px">YOUR VERIFICATION CODE</p>
        <div style="color:{BRAND_COLOR};font-size:36px;font-weight:bold;letter-spacing:9px">{safe_otp}</div>
        <p style="color:{MUTED_COLOR};font-size:12px">This code expires in 5 minutes. Never share it.</p>
      </div>
      <p style="color:{MUTED_COLOR};font-size:13px">If you did not request this change, ignore this email and contact customer support.</p>
    """
    _send_email(
        recipient_email=recipient_email,
        subject="Your Transaction PIN Reset Code | ONTIME SUBDATA LTD",
        text_body=f"ONTIME SUBDATA LTD\n\nYour transaction PIN reset code is: {otp}\n\nThis code expires in 5 minutes. Never share it. If you did not request this change, contact customer support.",
        html_body=_email_layout(title="Transaction PIN Reset", subtitle="Verify this security change using the code below.", content=content),
    )


def send_transaction_pin_changed_email(recipient_email: str) -> None:
    """Send a security alert that contains no PIN or verification material."""
    when = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    content = f"<p style=\"color:{DARK_COLOR};font-size:14px;line-height:1.7\">Your ONTIME transaction PIN was successfully reset on {html.escape(when)}. If you did not authorize this change, contact customer support immediately.</p>"
    _send_email(
        recipient_email=recipient_email,
        subject="Transaction PIN Changed | ONTIME SUBDATA LTD",
        text_body=f"Your ONTIME transaction PIN was successfully reset on {when}. If you did not authorize this change, contact customer support immediately.",
        html_body=_email_layout(title="Transaction PIN Changed", subtitle="Security alert", content=content),
    )


def send_password_reset_email(
    recipient_email: str,
    reset_token: str,
) -> None:
    """Send a branded password-reset link email."""

    frontend_url = (
        settings.FRONTEND_URL or ""
    ).rstrip("/")

    if not frontend_url:
        raise ValueError("FRONTEND_URL is not configured.")

    reset_url = (
        f"{frontend_url}/reset-password"
        f"?token={quote(reset_token, safe='')}"
    )

    safe_reset_url = html.escape(
        reset_url,
        quote=True,
    )

    content = f"""
        <p style="
            color:{DARK_COLOR};
            font-size:14px;
            line-height:1.7;
            margin:0 0 25px;
        ">
            We received a request to reset your
            ONTIME SUBDATA LTD account password.
            Click the button below to continue.
        </p>

        <div style="text-align:center;margin:30px 0;">
            <a href="{safe_reset_url}"
               style="
                   display:inline-block;
                   background-color:{BRAND_COLOR};
                   color:#FFFFFF;
                   text-decoration:none;
                   font-size:15px;
                   font-weight:bold;
                   padding:16px 30px;
                   border-radius:8px;
               ">
                Reset My Password
            </a>
        </div>

        <p style="
            color:{MUTED_COLOR};
            font-size:12px;
            line-height:1.7;
            margin:20px 0;
        ">
            If the button does not work, copy and paste
            this link into your browser:
        </p>

        <p style="
            word-break:break-all;
            background-color:#F8FAFC;
            padding:14px;
            border-radius:6px;
            font-size:12px;
            line-height:1.7;
        ">
            <a href="{safe_reset_url}"
               style="color:{BRAND_COLOR};">
                {safe_reset_url}
            </a>
        </p>

        <div style="
            background-color:#FFF8E7;
            border-left:4px solid #E9A23B;
            border-radius:5px;
            padding:15px;
            margin:25px 0;
        ">
            <p style="
                color:#8A5A12;
                font-size:13px;
                line-height:1.6;
                margin:0;
            ">
                <strong>Security notice:</strong>
                If you did not request this password reset,
                do not click the link. Contact support if
                you suspect unauthorised access.
            </p>
        </div>
    """

    html_body = _email_layout(
        title="Reset Your Password",
        subtitle="Follow the secure link below to create a new password.",
        content=content,
    )

    text_body = f"""
ONTIME SUBDATA LTD

PASSWORD RESET

We received a request to reset your account password.

Use this link to reset your password:

{reset_url}

If you did not request this password reset, please ignore this email.

ONTIME SUBDATA LTD
Your trusted digital services partner.
"""

    _send_email(
        recipient_email=recipient_email,
        subject="Reset Your Password | ONTIME SUBDATA LTD",
        text_body=text_body.strip(),
        html_body=html_body,
    )
