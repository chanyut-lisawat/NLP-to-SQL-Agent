"""The error text a caller of the API is allowed to see.

A raw exception from the database driver or the LLM client can carry a host
name, an IP address, a table name or the failing SQL. None of that is for a
Consumer. Outside the demo UI, the API therefore answers every error with a
fixed Thai message plus the request's reference id, and the real detail goes to
the server log under that same id.

The demo UI is a local debugging aid (ADR 0012), so there the detail is shown
as before.

Error codes are not changed here: they remain the closed set of ADR 0003.
"""

import logging
from typing import Optional

from core.config import settings

logger = logging.getLogger(__name__)

# One message per error code (ADR 0003), plus INTERNAL for failures that have
# no code of their own (an unexpected exception, a broken /schema read).
PUBLIC_MESSAGES = {
    "LLM_FAILED": "ระบบสร้างคำตอบไม่สำเร็จ กรุณาลองใหม่อีกครั้ง",
    "SQL_INVALID": "คำสั่งที่ระบบสร้างไม่ผ่านการตรวจสอบ กรุณาปรับคำถามแล้วลองใหม่",
    "EXEC_FAILED": "ดึงข้อมูลสำหรับคำถามนี้ไม่สำเร็จ กรุณาปรับคำถามแล้วลองใหม่",
    "STEP_BUDGET_EXCEEDED": "คำถามนี้ซับซ้อนเกินกว่าจะตอบได้ในครั้งเดียว กรุณาแบ่งเป็นคำถามย่อย",
    "INTERNAL": "เกิดข้อผิดพลาดภายในระบบ กรุณาลองใหม่อีกครั้ง",
}


def public_message(code: str, detail: str, request_id: Optional[str] = None) -> str:
    """Return the message to send for an error, and log the detail.

    ``detail`` is the internal text (usually ``str(exception)``). It is returned
    unchanged only when the demo UI is enabled.
    """
    logger.warning("request %s failed (%s): %s", request_id or "-", code, detail)

    if settings.demo_ui_enabled():
        return detail or code

    message = PUBLIC_MESSAGES.get(code, PUBLIC_MESSAGES["INTERNAL"])
    if request_id:
        message += f" (รหัสอ้างอิง {request_id})"
    return message
