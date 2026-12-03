"""Sends the verification code by email through SMTP (standard library only). Never raises.

Settings come from environment variables (or Streamlit secrets with the same names). Nothing is hard-coded:
    SMTP_HOST       e.g. smtp.gmail.com
    SMTP_PORT       587 (STARTTLS, default) or 465 (SSL)
    SMTP_USER       the sending account, e.g. yourname@gmail.com
    SMTP_PASSWORD   its password. For Gmail this must be an "App password", not your normal password.
    SMTP_FROM       optional, defaults to SMTP_USER
"""
import os
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr


def _cfg(name, default=""):
    v = os.getenv(name, "").strip()
    if v:
        return v
    try:  # Streamlit secrets (optional)
        import streamlit as st
        return str(st.secrets.get(name, default)).strip()
    except Exception:
        return default


def is_configured():
    return bool(_cfg("SMTP_HOST") and _cfg("SMTP_USER") and _cfg("SMTP_PASSWORD"))


def send_code(to_email, name, code, lang="en"):
    """-> (True, "") or (False, "no_smtp" | "mail_fail"). The text is bilingual so it works for any user."""
    if not is_configured():
        return False, "no_smtp"
    try:
        host, user, pw = _cfg("SMTP_HOST"), _cfg("SMTP_USER"), _cfg("SMTP_PASSWORD")
        port = int(_cfg("SMTP_PORT", "587") or 587)
        sender = _cfg("SMTP_FROM") or user
        msg = EmailMessage()
        msg["Subject"] = "HeritageVision verification code | رمز التأكيد"
        msg["From"] = formataddr(("HeritageVision", sender))
        msg["To"] = to_email
        safe_name = "".join(ch for ch in str(name) if ch.isprintable())[:60]
        msg.set_content(
            f"Hello {safe_name},\n\nYour HeritageVision verification code is: {code}\n"
            f"It is valid for 10 minutes. If you did not request it, ignore this email.\n\n"
            f"مرحباً {safe_name}،\n\nرمز التأكيد الخاص بك في HeritageVision هو: {code}\n"
            f"صالح لمدة 10 دقائق. إذا لم تطلبه فتجاهل هذه الرسالة.\n"
        )
        ctx = ssl.create_default_context()
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=15, context=ctx) as s:
                s.login(user, pw)
                s.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=15) as s:
                s.starttls(context=ctx)
                s.login(user, pw)
                s.send_message(msg)
        return True, ""
    except Exception:
        return False, "mail_fail"
