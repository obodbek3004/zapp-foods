"""Eskiz.uz orqali SMS yuborish."""
import logging
import os

import aiohttp

EMAIL = os.environ.get("ESKIZ_EMAIL", "")
PASSWORD = os.environ.get("ESKIZ_PASSWORD", "")
SENDER = os.environ.get("ESKIZ_FROM", "4546")
# Bu matn Eskiz kabinetida tasdiqlangan shablonga mos bo'lishi kerak
TEMPLATE = os.environ.get("ESKIZ_TEMPLATE", "Zapp Foods tasdiqlash kodi: {code}")
API = "https://notify.eskiz.uz/api"
ENABLED = bool(EMAIL and PASSWORD)


async def send_code(phone: str, code: str) -> bool:
    """phone: 998901234567"""
    try:
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.post(f"{API}/auth/login", data={"email": EMAIL, "password": PASSWORD}) as r:
                r.raise_for_status()
                token = (await r.json(content_type=None))["data"]["token"]
            async with s.post(
                f"{API}/message/sms/send",
                headers={"Authorization": f"Bearer {token}"},
                data={"mobile_phone": phone, "message": TEMPLATE.format(code=code), "from": SENDER},
            ) as r:
                if r.status >= 300:
                    logging.error("Eskiz %s: %s", r.status, await r.text())
                    return False
        return True
    except Exception:
        logging.exception("SMS yuborilmadi")
        return False
