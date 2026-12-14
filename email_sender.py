"""
email_sender.py — отправка отчётов на email через SMTP.

Используется для доставки результатов скилов/агентов на почту пользователя.
По умолчанию настроен на Yandex (smtp.yandex.ru:465, SSL), но параметры
SMTP-сервера настраиваются — можно подключить Gmail, Mail.ru и т.п.

Настройки SMTP хранятся в config (зашифрованный пароль).

Yandex: чтобы отправлять через SMTP, нужно создать "пароль приложения"
в настройках Яндекс ID (Безопасность → Пароли приложений → Почта).
Обычный пароль от аккаунта может не работать при включённой 2FA.
"""

import smtplib
import ssl
import os
from email.message import EmailMessage
from email.utils import formatdate
from typing import Optional, List


# Пресеты SMTP-серверов для популярных провайдеров.
# (host, port, use_ssl) — use_ssl=True для прямого SSL (порт 465),
# False для STARTTLS (порт 587).
SMTP_PRESETS = {
    "yandex": ("smtp.yandex.ru", 465, True),
    "gmail": ("smtp.gmail.com", 465, True),
    "mailru": ("smtp.mail.ru", 465, True),
    "outlook": ("smtp-mail.outlook.com", 587, False),
}


def detect_smtp_preset(email_addr: str):
    """По адресу почты угадывает SMTP-пресет. Возвращает (host, port, use_ssl) или None."""
    addr = (email_addr or "").lower()
    if "@yandex." in addr or "@ya.ru" in addr:
        return SMTP_PRESETS["yandex"]
    if "@gmail." in addr:
        return SMTP_PRESETS["gmail"]
    if "@mail.ru" in addr or "@bk.ru" in addr or "@inbox.ru" in addr or "@list.ru" in addr:
        return SMTP_PRESETS["mailru"]
    if "@outlook." in addr or "@hotmail." in addr or "@live." in addr:
        return SMTP_PRESETS["outlook"]
    return None


def send_report_email(
    smtp_host: str,
    smtp_port: int,
    use_ssl: bool,
    login: str,
    password: str,
    to_addr: str,
    subject: str,
    body: str,
    attachments: Optional[List[str]] = None,
    timeout: int = 30,
) -> dict:
    """
    Отправляет письмо с опциональными вложениями.

    Args:
        smtp_host/port/use_ssl: параметры SMTP-сервера
        login: логин (обычно = email отправителя)
        password: пароль приложения SMTP
        to_addr: получатель
        subject: тема письма
        body: текст письма (plain text)
        attachments: список путей к файлам (Excel/docx/png) для вложения
        timeout: таймаут соединения

    Returns:
        {"success": bool, "error": str|None, "attached": int}
    """
    msg = EmailMessage()
    msg["From"] = login
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg.set_content(body)

    attached_count = 0
    if attachments:
        for path in attachments:
            if not path or not os.path.exists(path):
                continue
            try:
                with open(path, "rb") as f:
                    data = f.read()
                filename = os.path.basename(path)
                # Определяем MIME по расширению (упрощённо)
                ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
                maintype, subtype = _guess_mime(ext)
                msg.add_attachment(data, maintype=maintype, subtype=subtype,
                                   filename=filename)
                attached_count += 1
            except Exception:
                # Одно вложение не прикрепилось — продолжаем с остальными
                continue

    try:
        if use_ssl:
            context = ssl.create_default_context()
            with smtplib.SMTP_SSL(smtp_host, smtp_port, context=context, timeout=timeout) as server:
                server.login(login, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=timeout) as server:
                server.ehlo()
                server.starttls(context=ssl.create_default_context())
                server.ehlo()
                server.login(login, password)
                server.send_message(msg)
        return {"success": True, "error": None, "attached": attached_count}
    except smtplib.SMTPAuthenticationError as e:
        return {"success": False,
                "error": f"Ошибка авторизации SMTP. Для Yandex нужен 'пароль приложения' "
                         f"(не основной пароль). Детали: {e}",
                "attached": 0}
    except Exception as e:
        return {"success": False, "error": f"{type(e).__name__}: {e}", "attached": 0}


def _guess_mime(ext: str):
    """Упрощённое определение MIME-типа по расширению."""
    mapping = {
        "xlsx": ("application", "vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        "xls": ("application", "vnd.ms-excel"),
        "docx": ("application", "vnd.openxmlformats-officedocument.wordprocessingml.document"),
        "pdf": ("application", "pdf"),
        "png": ("image", "png"),
        "jpg": ("image", "jpeg"),
        "jpeg": ("image", "jpeg"),
        "txt": ("text", "plain"),
        "csv": ("text", "csv"),
        "zip": ("application", "zip"),
    }
    return mapping.get(ext, ("application", "octet-stream"))
