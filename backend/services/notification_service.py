import os
import re
import html
import asyncio
import logging
import smtplib
from datetime import datetime, timezone
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from typing import List, Dict, Any, Optional, Tuple
from zoneinfo import ZoneInfo

import requests
from motor.motor_asyncio import AsyncIOMotorDatabase

from models import NotificationLog, Booking, CRMClient, now_iso
from services.audit_service import AuditService
from services.meta_whatsapp_template_service import MetaWhatsAppTemplateService

# ==================== Environment Configuration ====================
# Render Free can make outbound HTTPS requests but SMTP delivery on common mail ports
# is not a reliable production path. HTTPS email delivery is therefore the default.
EMAIL_PROVIDER = os.environ.get("EMAIL_PROVIDER", "resend").strip().lower()
EMAIL_FROM = (
    os.environ.get("EMAIL_FROM")
    or os.environ.get("RESEND_FROM")
    or os.environ.get("SMTP_FROM")
)
RESEND_API_KEY = os.environ.get("RESEND_API_KEY")
RESEND_API_URL = os.environ.get("RESEND_API_URL", "https://api.resend.com/emails")
CONTACT_NOTIFICATION_TO = os.environ.get("CONTACT_NOTIFICATION_TO", "info@academyfoundations.com")
CONTACT_REPLY_TO = os.environ.get("CONTACT_REPLY_TO", "info@academyfoundations.com")

# Optional SMTP path for paid/local environments.
SMTP_HOST = os.environ.get("SMTP_HOST")
SMTP_PORT = int(os.environ.get("SMTP_PORT", 587))
SMTP_USER = os.environ.get("SMTP_USER")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD")
SMTP_FROM = os.environ.get("SMTP_FROM") or EMAIL_FROM

META_GRAPH_API_VERSION = os.environ.get("META_GRAPH_API_VERSION", "v23.0")
WHATSAPP_PHONE_NUMBER_ID = os.environ.get("WHATSAPP_PHONE_NUMBER_ID")
WHATSAPP_ACCESS_TOKEN = os.environ.get("WHATSAPP_ACCESS_TOKEN")
WHATSAPP_API_URL = os.environ.get("WHATSAPP_API_URL", f"https://graph.facebook.com/{META_GRAPH_API_VERSION}")
WHATSAPP_BOOKING_TEMPLATE_NAME = os.environ.get("WHATSAPP_BOOKING_TEMPLATE_NAME")
WHATSAPP_TEMPLATE_LANGUAGE = os.environ.get("WHATSAPP_TEMPLATE_LANGUAGE", "en")

CAT_TZ = ZoneInfo("Africa/Gaborone")


def mask_recipient(val: Optional[str]) -> str:
    if not val:
        return "Unknown"
    val = str(val).strip()
    if "@" in val:
        parts = val.split("@", 1)
        name_part = parts[0]
        masked = (name_part[:1] or "*") + "***" + (name_part[-1:] if len(name_part) > 1 else "")
        return f"{masked}@{parts[1]}"
    digits = re.sub(r"\D", "", val)
    if len(digits) >= 7:
        return digits[:3] + "****" + digits[-2:]
    return "***"


def whatsapp_recipient(val: Optional[str]) -> Optional[str]:
    """Normalize an explicit E.164 phone number without guessing or appending a country code."""
    if not val:
        return None
    raw = str(val).strip()
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("+") and 8 <= len(digits) <= 15:
        return digits
    return None


def _cat_datetime(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(CAT_TZ)


def _format_booking_datetime(value: str) -> Tuple[str, str]:
    dt = _cat_datetime(value)
    return dt.strftime("%a %d %b %Y"), dt.strftime("%H:%M CAT")


def _safe_provider_error(prefix: str, response: Optional[requests.Response] = None, exc: Optional[Exception] = None) -> str:
    if response is not None:
        code = None
        message = None
        try:
            body = response.json()
            err = body.get("error") if isinstance(body, dict) else None
            if isinstance(err, dict):
                code = err.get("code") or err.get("type")
                message = err.get("message")
            elif isinstance(body, dict):
                message = body.get("message") or body.get("error")
        except Exception:
            pass
        detail = f"HTTP {response.status_code}"
        if code:
            detail += f" code={code}"
        if message:
            detail += f" {str(message)[:180]}"
        return f"{prefix}: {detail}"
    if exc is not None:
        return f"{prefix}: {exc.__class__.__name__}"
    return prefix


class NotificationService:
    @staticmethod
    def is_email_configured() -> bool:
        if EMAIL_PROVIDER == "resend":
            return bool(RESEND_API_KEY and EMAIL_FROM)
        if EMAIL_PROVIDER == "smtp":
            return bool(SMTP_HOST and SMTP_USER and SMTP_PASSWORD and SMTP_FROM)
        return False

    @staticmethod
    def is_whatsapp_configured() -> bool:
        return bool(WHATSAPP_PHONE_NUMBER_ID and WHATSAPP_ACCESS_TOKEN)

    @staticmethod
    async def get_config_status() -> Dict[str, Any]:
        return {
            "email_provider": EMAIL_PROVIDER,
            "email_configured": NotificationService.is_email_configured(),
            "email_sender_configured": bool(EMAIL_FROM),
            "whatsapp_provider": "meta",
            "whatsapp_configured": NotificationService.is_whatsapp_configured(),
            "whatsapp_template_configured": True,
            "operating_timezone": "CAT (Africa/Gaborone, UTC+2)",
            "delivery_status_policy": "sent means accepted by a configured provider"
        }

    @staticmethod
    async def send_email_message(
        recipient: str,
        subject: str,
        html_body: str,
        *,
        reply_to: Optional[str] = None,
    ) -> Tuple[bool, Optional[str], Optional[str]]:
        """Send a transactional email through the configured provider.

        Returns (accepted, provider_reference, safe_error). Provider failures are
        deliberately returned to the caller so business records can remain saved
        even when email delivery is temporarily unavailable.
        """
        if not recipient:
            return False, None, "Recipient email address is missing"
        if not NotificationService.is_email_configured():
            return False, None, f"Email provider '{EMAIL_PROVIDER}' is not configured"

        try:
            if EMAIL_PROVIDER == "resend":
                def _send_resend():
                    payload = {
                        "from": EMAIL_FROM,
                        "to": [recipient],
                        "subject": subject,
                        "html": html_body,
                    }
                    if reply_to:
                        payload["reply_to"] = reply_to
                    return requests.post(
                        RESEND_API_URL,
                        headers={
                            "Authorization": f"Bearer {RESEND_API_KEY}",
                            "Content-Type": "application/json",
                        },
                        json=payload,
                        timeout=15,
                    )

                response = await asyncio.to_thread(_send_resend)
                if response.status_code in (200, 201, 202):
                    body = response.json() if response.content else {}
                    return True, str(body.get("id") or "resend-accepted"), None
                return False, None, _safe_provider_error("Resend delivery rejected", response=response)

            if EMAIL_PROVIDER == "smtp":
                def _send_smtp():
                    msg = MIMEMultipart("alternative")
                    msg["Subject"] = subject
                    msg["From"] = SMTP_FROM
                    msg["To"] = recipient
                    if reply_to:
                        msg["Reply-To"] = reply_to
                    msg.attach(MIMEText(html_body, "html"))
                    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=10) as server:
                        server.starttls()
                        server.login(SMTP_USER, SMTP_PASSWORD)
                        server.sendmail(SMTP_FROM, [recipient], msg.as_string())

                await asyncio.to_thread(_send_smtp)
                return True, "smtp-provider-accepted", None

            return False, None, f"Unsupported email provider '{EMAIL_PROVIDER}'"
        except Exception as exc:
            return False, None, _safe_provider_error("Email delivery error", exc=exc)

    @staticmethod
    def build_contact_admin_email(submission: Dict[str, Any]) -> Tuple[str, str]:
        name = html.escape(str(submission.get("name") or "Website visitor"))
        email_address = html.escape(str(submission.get("email") or ""))
        company = html.escape(str(submission.get("company") or "Not provided"))
        phone = html.escape(str(submission.get("phone") or "Not provided"))
        inquiry_type = html.escape(str(submission.get("inquiry_type") or "General enquiry"))
        message = html.escape(str(submission.get("message") or "")).replace("\n", "<br>")
        reference = html.escape(str(submission.get("id") or ""))

        subject = f"New FCA website enquiry — {inquiry_type}"
        body = f"""
        <!doctype html>
        <html>
        <body style="margin:0;padding:24px;background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;color:#0f172a;">
          <div style="max-width:640px;margin:0 auto;background:#ffffff;border:1px solid #e2e8f0;border-radius:14px;overflow:hidden;">
            <div style="background:#1C3F3A;padding:22px 26px;color:#ffffff;">
              <div style="font-size:12px;letter-spacing:.12em;text-transform:uppercase;opacity:.75;">Foundations Counselling Academy</div>
              <h1 style="margin:6px 0 0;font-size:20px;">New website enquiry</h1>
            </div>
            <div style="padding:26px;">
              <table style="width:100%;border-collapse:collapse;font-size:14px;">
                <tr><td style="padding:7px 0;color:#64748b;width:145px;">Name</td><td style="padding:7px 0;font-weight:600;">{name}</td></tr>
                <tr><td style="padding:7px 0;color:#64748b;">Email</td><td style="padding:7px 0;">{email_address}</td></tr>
                <tr><td style="padding:7px 0;color:#64748b;">Company</td><td style="padding:7px 0;">{company}</td></tr>
                <tr><td style="padding:7px 0;color:#64748b;">Phone</td><td style="padding:7px 0;">{phone}</td></tr>
                <tr><td style="padding:7px 0;color:#64748b;">Enquiry type</td><td style="padding:7px 0;">{inquiry_type}</td></tr>
              </table>
              <div style="margin-top:20px;padding:16px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;font-size:14px;line-height:1.6;">{message}</div>
              <p style="margin:20px 0 0;font-size:11px;color:#94a3b8;">Reference: {reference}. This enquiry is already saved in the Foundations system; email is a notification copy.</p>
            </div>
          </div>
        </body>
        </html>
        """
        return subject, body

    @staticmethod
    def build_contact_acknowledgement(submission: Dict[str, Any]) -> Tuple[str, str]:
        first_name = html.escape(str(submission.get("name") or "there").strip().split(" ")[0] or "there")
        subject = "We received your Foundations enquiry"
        body = f"""
        <!doctype html>
        <html>
        <body style="margin:0;padding:24px;background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;color:#0f172a;">
          <div style="max-width:600px;margin:0 auto;background:#ffffff;border:1px solid #e2e8f0;border-radius:14px;overflow:hidden;">
            <div style="background:#1C3F3A;padding:22px 26px;color:#ffffff;">
              <h1 style="margin:0;font-size:20px;">Foundations Counselling Academy</h1>
            </div>
            <div style="padding:28px;">
              <h2 style="margin:0 0 12px;font-size:18px;">Thank you, {first_name}.</h2>
              <p style="margin:0;color:#475569;font-size:14px;line-height:1.7;">We have received your enquiry and a member of the Foundations team will respond within one business day.</p>
              <p style="margin:18px 0 0;color:#475569;font-size:14px;line-height:1.7;">If your enquiry is urgent, you can also contact us directly at <strong>info@academyfoundations.com</strong> or +267 73 860 490.</p>
              <p style="margin:24px 0 0;color:#64748b;font-size:13px;">Warm regards,<br><strong>Foundations Administration Team</strong></p>
            </div>
          </div>
        </body>
        </html>
        """
        return subject, body

    @staticmethod
    async def send_contact_notifications(submission: Dict[str, Any]) -> Dict[str, Any]:
        admin_subject, admin_html = NotificationService.build_contact_admin_email(submission)
        ack_subject, ack_html = NotificationService.build_contact_acknowledgement(submission)

        admin_result, ack_result = await asyncio.gather(
            NotificationService.send_email_message(
                CONTACT_NOTIFICATION_TO,
                admin_subject,
                admin_html,
                reply_to=str(submission.get("email") or "") or None,
            ),
            NotificationService.send_email_message(
                str(submission.get("email") or ""),
                ack_subject,
                ack_html,
                reply_to=CONTACT_REPLY_TO,
            ),
        )

        admin_ok, admin_ref, admin_error = admin_result
        ack_ok, ack_ref, ack_error = ack_result
        return {
            "admin_notification_status": "sent" if admin_ok else "failed",
            "admin_notification_reference": admin_ref,
            "admin_notification_error": admin_error,
            "acknowledgement_status": "sent" if ack_ok else "failed",
            "acknowledgement_reference": ack_ref,
            "acknowledgement_error": ack_error,
        }

    @staticmethod
    async def send_secure_intake_alert(intake: Dict[str, Any]) -> Dict[str, Any]:
        """Notify staff that a secure intake exists without emailing clinical content."""
        reference = html.escape(str(intake.get("intake_id") or ""))
        submitted_at = html.escape(str(intake.get("created_at") or now_iso()))
        source_type = html.escape(str(intake.get("source_type") or "private"))

        subject = "New secure intake received — review in Foundations Admin"
        html_body = f"""
        <!doctype html>
        <html>
        <body style="margin:0;padding:24px;background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;color:#0f172a;">
          <div style="max-width:620px;margin:0 auto;background:#ffffff;border:1px solid #e2e8f0;border-radius:14px;overflow:hidden;">
            <div style="background:#1C3F3A;padding:22px 26px;color:#ffffff;">
              <div style="font-size:12px;letter-spacing:.12em;text-transform:uppercase;opacity:.75;">Foundations Counselling Academy</div>
              <h1 style="margin:6px 0 0;font-size:20px;">New secure intake received</h1>
            </div>
            <div style="padding:26px;">
              <p style="margin:0;color:#475569;font-size:14px;line-height:1.7;">
                A new intake form has been securely stored in the Foundations system.
                Sign in to the authenticated Admin portal to review the submission.
              </p>
              <div style="margin:20px 0;padding:14px 16px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;font-size:13px;line-height:1.7;">
                <strong>Reference:</strong> {reference}<br>
                <strong>Submitted:</strong> {submitted_at}<br>
                <strong>Intake type:</strong> {source_type}
              </div>
              <div style="padding:12px 14px;background:#ecfdf5;border-left:4px solid #059669;border-radius:0 8px 8px 0;color:#065f46;font-size:12px;line-height:1.6;">
                Privacy safeguard: this email intentionally contains no client identity, therapy reason, safety-screen response, emergency contact, or other clinical intake content.
              </div>
            </div>
          </div>
        </body>
        </html>
        """

        ok, ref, error = await NotificationService.send_email_message(
            CONTACT_NOTIFICATION_TO,
            subject,
            html_body,
            reply_to=CONTACT_REPLY_TO,
        )
        return {
            "notification_status": "sent" if ok else "failed",
            "notification_reference": ref,
            "notification_error": error,
        }

    @staticmethod
    async def send_chat_lead_notification(lead: Dict[str, Any]) -> Dict[str, Any]:
        name = html.escape(str(lead.get("name") or "Website chatbot visitor"))
        email_address = html.escape(str(lead.get("email") or "Not provided"))
        company = html.escape(str(lead.get("company") or "Not provided"))
        phone = html.escape(str(lead.get("phone") or "Not provided"))
        inquiry = html.escape(str(lead.get("inquiry_type") or "Chatbot lead"))
        notes = html.escape(str(lead.get("notes") or "No additional notes")).replace("\n", "<br>")
        subject = f"New FCA chatbot lead — {inquiry}"
        html_body = f"""
        <!doctype html><html><body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;background:#f1f5f9;padding:24px;">
        <div style="max-width:620px;margin:auto;background:white;border:1px solid #e2e8f0;border-radius:12px;padding:24px;">
        <h2 style="margin-top:0;color:#1C3F3A;">New chatbot lead</h2>
        <p><strong>Name:</strong> {name}<br><strong>Email:</strong> {email_address}<br><strong>Company:</strong> {company}<br><strong>Phone:</strong> {phone}<br><strong>Enquiry:</strong> {inquiry}</p>
        <div style="background:#f8fafc;padding:14px;border-radius:8px;">{notes}</div>
        <p style="font-size:11px;color:#94a3b8;">The lead is already stored in the Foundations system.</p>
        </div></body></html>
        """
        ok, ref, error = await NotificationService.send_email_message(
            CONTACT_NOTIFICATION_TO,
            subject,
            html_body,
            reply_to=str(lead.get("email") or "") or None,
        )
        return {
            "notification_status": "sent" if ok else "failed",
            "notification_reference": ref,
            "notification_error": error,
        }

    @staticmethod
    async def _persist_log(db: AsyncIOMotorDatabase, log_entry: NotificationLog) -> NotificationLog:
        await db.notification_log.insert_one(log_entry.model_dump())
        await NotificationService._queue_failed_whatsapp(db, log_entry)
        await AuditService.log_activity(
            db,
            action=f"{log_entry.channel}_{'sent' if log_entry.status == 'sent' else 'failed'}",
            client_id=log_entry.client_id,
            booking_id=log_entry.booking_id,
            booking_batch_id=log_entry.booking_batch_id,
            metadata={
                "recipient_masked": mask_recipient(log_entry.recipient),
                "status": log_entry.status,
                "provider": EMAIL_PROVIDER if log_entry.channel == "email" else "meta"
            }
        )
        return log_entry

    @staticmethod
    async def _queue_failed_whatsapp(db, log_entry):
        if log_entry.channel != "whatsapp" or log_entry.status != "failed" or not log_entry.booking_id:
            return
        from services.notification_outbox import NotificationOutbox, initial_failure_status, utc_datetime, utc_now
        from datetime import timedelta
        booking = await db.bookings.find_one({"id": log_entry.booking_id}, {"_id": 0})
        if booking:
            starts_at = utc_datetime(booking["starts_at"]).isoformat()
            await NotificationOutbox.enqueue(db, f"client-booking:{booking['id']}:{starts_at}", "client_booking",
                {"booking_id": booking["id"], "starts_at": starts_at},
                (utc_now() + timedelta(minutes=2)).isoformat(),
                status=initial_failure_status(log_entry.error_message), error=log_entry.error_message)

    # ==================== Confirmation Content ====================
    @staticmethod
    def build_booking_email_content(
        client: CRMClient,
        bookings: List[Booking],
        is_batch: bool = False
    ) -> Tuple[str, str]:
        first_b = bookings[0]
        session_type_display = first_b.session_type.capitalize()
        subject = f"Appointment Confirmation: {session_type_display} Counselling with Foundations"
        if is_batch and len(bookings) > 1:
            subject = f"Booking Confirmation ({len(bookings)} Sessions) - Foundations Counselling"

        slots_html = ""
        for idx, booking in enumerate(bookings, 1):
            date_str, time_str = _format_booking_datetime(booking.starts_at)
            mode_display = "In-Person" if booking.session_mode == "in_person" else "Virtual"
            access_line = ""
            if booking.session_mode == "virtual" and booking.virtual_meeting_link:
                link = html.escape(booking.virtual_meeting_link, quote=True)
                access_line = f'<p style="margin:4px 0 0;font-size:12px;color:#0284c7;">Meeting link: <a href="{link}">{link}</a></p>'
            elif booking.session_mode == "virtual":
                access_line = '<p style="margin:4px 0 0;font-size:12px;color:#475569;">Virtual access details will be provided by FCA administration.</p>'
            elif booking.location:
                access_line = f'<p style="margin:4px 0 0;font-size:12px;color:#475569;">Location: {html.escape(booking.location)}</p>'

            slots_html += f"""
            <div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:12px 16px;margin-bottom:8px;">
                <p style="margin:0 0 4px;font-weight:600;color:#1e293b;">Session {idx}: {date_str} at {time_str}</p>
                <p style="margin:0;font-size:13px;color:#64748b;">
                    Type: {html.escape(booking.session_type.capitalize())} | Mode: {mode_display}
                </p>
                {access_line}
            </div>
            """

        client_name = html.escape(client.first_name or "Client")
        html_body = f"""
        <!DOCTYPE html>
        <html>
        <head><meta charset="utf-8"></head>
        <body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;background-color:#f1f5f9;margin:0;padding:24px;">
            <div style="max-width:600px;margin:0 auto;background:#fff;border-radius:12px;overflow:hidden;border:1px solid #e2e8f0;">
                <div style="background:#0f172a;padding:24px;text-align:center;">
                    <h1 style="color:#fff;margin:0;font-size:20px;font-weight:700;">Foundations Counselling & Advisory</h1>
                </div>
                <div style="padding:24px 28px;">
                    <h2 style="color:#1e293b;font-size:18px;margin-top:0;">Dear {client_name},</h2>
                    <p style="color:#475569;font-size:14px;line-height:1.6;">Your appointment has been successfully scheduled. Below are your session details:</p>
                    <div style="margin:20px 0;">{slots_html}</div>
                    <div style="background:#f0fdf4;border-left:4px solid #16a34a;padding:12px 16px;margin:20px 0;border-radius:0 8px 8px 0;">
                        <p style="margin:0;font-size:13px;color:#166534;line-height:1.5;">
                            <strong>Therapist assignment:</strong> A suitable therapist will be assigned based on availability and your counselling needs.
                        </p>
                    </div>
                    <div style="background:#eff6ff;border-left:4px solid #3b82f6;padding:12px 16px;margin:20px 0;border-radius:0 8px 8px 0;">
                        <p style="margin:0;font-size:13px;color:#1e40af;line-height:1.5;">
                            <strong>Privacy & scheduling:</strong> Please contact FCA administration at least 6 hours before your appointment if you need to reschedule or cancel. Cancellations within 6 hours may be billable under the FCA cancellation policy.
                        </p>
                    </div>
                    <p style="color:#64748b;font-size:13px;line-height:1.5;margin-bottom:0;">Warm regards,<br><strong>Foundations Administration Team</strong></p>
                </div>
            </div>
        </body>
        </html>
        """
        return subject, html_body

    @staticmethod
    def build_booking_whatsapp_content(client: CRMClient, bookings: List[Booking]) -> str:
        first_b = bookings[0]
        date_str, time_str = _format_booking_datetime(first_b.starts_at)
        mode = "In-Person" if first_b.session_mode == "in_person" else "Virtual"
        lines = [
            f"Hello {client.first_name or 'there'}, your Foundations Counselling & Advisory appointment is confirmed.",
            f"Date: {date_str}",
            f"Time: {time_str}",
            f"Session: {first_b.session_type.capitalize()}",
            f"Mode: {mode}",
            "A suitable therapist will be assigned based on availability and your counselling needs."
        ]
        if len(bookings) > 1:
            lines.append(f"Confirmed sessions: {len(bookings)} (details are included in your email confirmation).")
        if first_b.session_mode == "virtual" and first_b.virtual_meeting_link:
            lines.append(f"Meeting link: {first_b.virtual_meeting_link}")
        elif first_b.session_mode == "virtual":
            lines.append("Virtual access details will be provided by FCA administration.")
        elif first_b.location:
            lines.append(f"Location: {first_b.location}")
        lines.append("Please contact FCA at least 6 hours before the appointment if you need to reschedule or cancel.")
        return "\n".join(lines)

    @staticmethod
    async def resolve_notification_recipient(
        db: AsyncIOMotorDatabase,
        client: CRMClient,
        bookings: Optional[List[Booking]] = None,
    ) -> Tuple[CRMClient, Optional[str]]:
        """Resolve the responsible contact for booking notifications.

        For a minor patient, operational booking notifications always route to the
        responsible guardian rather than the child's (typically empty) contact fields.
        Returns (recipient_client, minor_patient_first_name_or_none).
        """
        if not getattr(client, "is_minor", False):
            return client, None
        guardian_id = None
        if bookings:
            guardian_id = getattr(bookings[0], "guardian_client_id", None)
        guardian_id = guardian_id or getattr(client, "primary_guardian_id", None)
        if guardian_id:
            guardian_doc = await db.crm_clients.find_one({"id": str(guardian_id)}, {"_id": 0})
            if guardian_doc:
                return CRMClient(**guardian_doc), (client.first_name or "your child")
        return client, (client.first_name or "your child")

    # ==================== Email Dispatch ====================
    @staticmethod
    async def send_booking_email(
        db: AsyncIOMotorDatabase,
        client: CRMClient,
        bookings: List[Booking],
        booking_batch_id: Optional[str] = None
    ) -> NotificationLog:
        primary_booking_id = bookings[0].id if bookings else None
        contact_client, minor_patient_name = await NotificationService.resolve_notification_recipient(
            db, client, bookings=bookings
        )
        recipient = getattr(contact_client, "email", None)
        subject = "Booking confirmation"
        html_body = ""
        if bookings:
            subject, html_body = NotificationService.build_booking_email_content(
                contact_client, bookings, is_batch=bool(booking_batch_id or len(bookings) > 1)
            )
            if minor_patient_name:
                subject = f"{subject} (for {minor_patient_name})"

        log_entry = NotificationLog(
            client_id=client.id,
            booking_id=primary_booking_id,
            booking_batch_id=booking_batch_id,
            channel="email",
            recipient=recipient or "None",
            template="booking_confirmation",
            subject=subject,
            content_summary=f"Booking confirmation for {len(bookings)} session(s)",
            status="pending",
            created_at=now_iso()
        )

        if not bookings:
            log_entry.status = "failed"
            log_entry.error_message = "No booking supplied for confirmation"
            return await NotificationService._persist_log(db, log_entry)
        if not recipient:
            log_entry.status = "failed"
            log_entry.error_message = "Client email address is missing"
            return await NotificationService._persist_log(db, log_entry)
        if not NotificationService.is_email_configured():
            log_entry.status = "failed"
            log_entry.error_message = f"Email provider '{EMAIL_PROVIDER}' is not configured"
            return await NotificationService._persist_log(db, log_entry)

        accepted, provider_reference, provider_error = await NotificationService.send_email_message(
            recipient,
            subject,
            html_body,
        )
        if accepted:
            log_entry.status = "sent"
            log_entry.sent_at = now_iso()
            log_entry.provider_reference = provider_reference
        else:
            log_entry.status = "failed"
            log_entry.error_message = provider_error
            logging.error("Email booking confirmation failed for %s", mask_recipient(recipient))

        return await NotificationService._persist_log(db, log_entry)

    # ==================== WhatsApp Dispatch ====================
    @staticmethod
    async def send_booking_whatsapp(
        db: AsyncIOMotorDatabase,
        client: CRMClient,
        bookings: List[Booking],
        booking_batch_id: Optional[str] = None
    ) -> NotificationLog:
        primary_booking_id = bookings[0].id if bookings else None
        contact_client, minor_patient_name = await NotificationService.resolve_notification_recipient(
            db, client, bookings=bookings
        )
        raw_recipient = getattr(contact_client, "phone", None)
        recipient = whatsapp_recipient(raw_recipient)

        log_entry = NotificationLog(
            client_id=client.id,
            booking_id=primary_booking_id,
            booking_batch_id=booking_batch_id,
            channel="whatsapp",
            recipient=raw_recipient or "None",
            template=WHATSAPP_BOOKING_TEMPLATE_NAME or "booking_confirmation",
            subject="WhatsApp Booking Confirmation",
            content_summary=f"Booking confirmation for {len(bookings)} session(s)",
            status="pending",
            created_at=now_iso()
        )

        if not bookings:
            log_entry.status = "failed"
            log_entry.error_message = "No booking supplied for confirmation"
            return await NotificationService._persist_log(db, log_entry)
        if not raw_recipient:
            log_entry.status = "failed"
            log_entry.error_message = "Client phone number is missing"
            return await NotificationService._persist_log(db, log_entry)
        if not recipient:
            log_entry.status = "failed"
            log_entry.error_message = "Client phone must be stored in international E.164 format"
            return await NotificationService._persist_log(db, log_entry)
        if not NotificationService.is_whatsapp_configured():
            log_entry.status = "failed"
            log_entry.error_message = "Meta WhatsApp Cloud API is not configured"
            return await NotificationService._persist_log(db, log_entry)

        try:
            first_b = bookings[0]
            date_str, time_str = _format_booking_datetime(first_b.starts_at)
            session_type = "In-person" if first_b.session_mode == "in_person" else "Virtual"

            # Virtual confirmations intentionally do not expose the meeting URL.
            # The secure link is delivered by fca_virtual_session_link 3 hours
            # before the appointment by the reminder dispatcher.
            event = (
                "virtual_session_confirmation"
                if first_b.session_mode == "virtual"
                else "booking_confirmation"
            )
            display_name = contact_client.first_name or "Client"
            if minor_patient_name:
                display_name = f"{display_name} (for {minor_patient_name})"
            variables = {
                "client_name": display_name,
                "appointment_date": date_str,
                "appointment_time": time_str,
            }
            if event == "booking_confirmation":
                variables["session_type"] = session_type

            result = await MetaWhatsAppTemplateService.send(
                db,
                phone=raw_recipient,
                event=event,
                variables=variables,
                client_id=client.id,
                booking_id=primary_booking_id,
                booking_batch_id=booking_batch_id,
            )
            await NotificationService._queue_failed_whatsapp(db, result)
            return result

        except Exception as exc:
            log_entry.status = "failed"
            log_entry.error_message = _safe_provider_error("WhatsApp delivery error", exc=exc)
            logging.error("WhatsApp booking confirmation failed for %s", mask_recipient(raw_recipient))

        return await NotificationService._persist_log(db, log_entry)

    @staticmethod
    async def list_notifications(
        db: AsyncIOMotorDatabase,
        client_id: Optional[str] = None,
        limit: int = 100
    ) -> List[NotificationLog]:
        filter_dict: Dict[str, Any] = {}
        if client_id:
            filter_dict["client_id"] = client_id
        cursor = db.notification_log.find(filter_dict, {"_id": 0}).sort("created_at", -1).limit(limit)
        docs = await cursor.to_list(limit)
        return [NotificationLog(**doc) for doc in docs]
