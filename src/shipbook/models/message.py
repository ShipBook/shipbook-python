import json
import logging
import os
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from .._util import next_order_id, to_iso
from ..severity import Severity
from .exception import reason_with_causes, stack_from_traceback
from .frames import to_frames

_LOGGING_DIR = os.path.dirname(logging.__file__)
_SDK_DIR = os.path.dirname(os.path.dirname(__file__))

# What logging, a Formatter and the SDK put on a record; whatever else is on it came from extra=.
_RECORD_ATTRS = frozenset(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {
    "message",
    "asctime",
    "shipbook_stack",
}
# Frameworks' own extra= on their loggers: Django's request and SQL logs, uvicorn's colors.
_FRAMEWORK_EXTRAS = {
    "django": frozenset(
        {"request", "status_code", "server_time", "duration", "sql", "params", "alias"}
    ),
    "uvicorn": frozenset({"color_message"}),
}


def current_stack() -> list[dict[str, Any]]:
    """The caller's stack with logging-machinery and SDK frames trimmed out."""
    return to_frames(
        frame
        for frame in traceback.extract_stack()
        if not frame.filename.startswith((_LOGGING_DIR, _SDK_DIR))
    )


@dataclass
class Message:
    severity: Severity
    message: str
    tag: str
    function: str = ""
    file_name: str = ""
    line_number: int = 0
    thread_name: Optional[str] = None
    thread_id: Optional[int] = None
    exception: Optional[dict[str, Any]] = None
    stack_trace: Optional[list[dict[str, Any]]] = None
    order_id: int = field(default_factory=next_order_id)
    time: str = field(default_factory=lambda: to_iso(datetime.now(timezone.utc)))

    @classmethod
    def from_record(
        cls, record: logging.LogRecord, severity: Severity, include_stack: bool
    ) -> "Message":
        framework_extras = _FRAMEWORK_EXTRAS.get(record.name.split(".")[0], frozenset())
        fields = {
            key: value
            for key, value in vars(record).items()
            if key not in _RECORD_ATTRS and key not in framework_extras
        }
        message = record.getMessage()
        if fields:
            # What the JS SDK makes of log.i('msg', fields): the message, a space, the JSON.
            try:
                message += " " + json.dumps(fields, indent=2, ensure_ascii=False, default=str)
            except (TypeError, ValueError):  # a value that holds itself, or a key JSON can't take
                message += f" {fields}"

        msg = cls(
            severity=severity,
            message=message,
            tag=record.name,
            function=record.funcName or "",
            file_name=record.pathname or "",
            line_number=record.lineno or 0,
            thread_name=record.threadName,
            thread_id=record.thread,
            time=to_iso(datetime.fromtimestamp(record.created, tz=timezone.utc)),
        )

        if record.exc_info and record.exc_info[0] is not None:
            exc_type, exc_value, exc_tb = record.exc_info
            stack = stack_from_traceback(exc_tb)
            msg.exception = {
                "name": exc_type.__name__,
                "reason": reason_with_causes(exc_value),
                "stackTrace": stack,
            }
            msg.stack_trace = stack
        elif include_stack:
            msg.stack_trace = getattr(record, "shipbook_stack", None) or current_stack()

        return msg

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "type": "message",
            "time": self.time,
            "orderId": self.order_id,
            "severity": self.severity.name,
            "message": self.message,
            "tag": self.tag,
            "function": self.function,
            "fileName": self.file_name,
            "lineNumber": self.line_number,
        }
        if self.thread_name is not None or self.thread_id is not None:
            d["threadInfo"] = {
                "threadName": self.thread_name,
                "threadId": self.thread_id,
            }
        if self.stack_trace is not None:
            d["stackTrace"] = self.stack_trace
        if self.exception is not None:
            d["exception"] = self.exception
        return d
