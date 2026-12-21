import logging

from shipbook.models.message import Message
from shipbook.severity import Severity


def _record(**kwargs) -> logging.LogRecord:
    defaults = dict(
        name="myapp.svc",
        level=logging.INFO,
        pathname="/srv/app/svc.py",
        lineno=42,
        msg="hello %s",
        args=("world",),
        exc_info=None,
        func="handle",
    )
    defaults.update(kwargs)
    return logging.LogRecord(
        name=defaults["name"],
        level=defaults["level"],
        pathname=defaults["pathname"],
        lineno=defaults["lineno"],
        msg=defaults["msg"],
        args=defaults["args"],
        exc_info=defaults["exc_info"],
        func=defaults["func"],
    )


def test_from_record_maps_fields():
    rec = _record()
    msg = Message.from_record(rec, Severity.Info, include_stack=False)
    d = msg.to_dict()
    assert d["type"] == "message"
    assert d["severity"] == "Info"
    assert d["message"] == "hello world"  # %-formatting applied
    assert d["tag"] == "myapp.svc"
    assert d["function"] == "handle"
    assert d["fileName"] == "/srv/app/svc.py"
    assert d["lineNumber"] == 42
    assert d["threadInfo"]["threadName"] is not None
    assert "orderId" in d and d["time"].endswith("Z")
    assert "exception" not in d
    assert "stackTrace" not in d


def test_order_id_increments():
    a = Message.from_record(_record(), Severity.Info, include_stack=False)
    b = Message.from_record(_record(), Severity.Info, include_stack=False)
    assert b.order_id > a.order_id


def test_exception_captured_from_exc_info():
    try:
        raise ValueError("boom")
    except ValueError:
        import sys

        rec = _record(level=logging.ERROR, exc_info=sys.exc_info())
    msg = Message.from_record(rec, Severity.Error, include_stack=False)
    d = msg.to_dict()
    assert d["exception"]["name"] == "ValueError"
    assert d["exception"]["reason"] == "boom"
    assert len(d["exception"]["stackTrace"]) >= 1
    frame = d["exception"]["stackTrace"][-1]
    assert frame["methodName"] and frame["fileName"] and frame["lineNumber"]
    # stackTrace mirrors the exception stack
    assert d["stackTrace"] == d["exception"]["stackTrace"]


def _reason_of(raiser):
    try:
        raiser()
    except Exception:
        import sys

        rec = _record(level=logging.ERROR, exc_info=sys.exc_info())
    return Message.from_record(rec, Severity.Error, include_stack=False).to_dict()["exception"]


def test_an_exception_raised_from_another_names_its_cause():
    def load_order():
        try:
            {}["missing"]
        except KeyError as error:
            raise RuntimeError("could not load the order") from error

    exception = _reason_of(load_order)
    assert exception["name"] == "RuntimeError"
    assert exception["reason"] == "could not load the order (caused by KeyError: 'missing')"


def test_an_exception_raised_while_handling_another_names_it():
    def clean_up():
        try:
            {}["missing"]
        except KeyError:
            raise ValueError("cleanup failed")  # noqa: B904 — the implicit chain is the point

    assert _reason_of(clean_up)["reason"] == "cleanup failed (while handling KeyError: 'missing')"


def test_a_cause_the_app_suppressed_is_left_out():
    def load_order():
        try:
            {}["missing"]
        except KeyError:
            raise RuntimeError("could not load the order") from None

    assert _reason_of(load_order)["reason"] == "could not load the order"


def test_a_chain_that_loops_ends():
    def loop():
        first, second = ValueError("first"), ValueError("second")
        first.__cause__, second.__cause__ = second, first
        raise first

    assert _reason_of(loop)["reason"] == "first (caused by ValueError: second)"


def test_include_stack_trims_sdk_and_logging_frames():
    msg = Message.from_record(_record(), Severity.Verbose, include_stack=True)
    d = msg.to_dict()
    assert "stackTrace" in d
    for frame in d["stackTrace"]:
        assert "/shipbook/" not in frame["fileName"]
        assert "/logging/" not in frame["fileName"]


def _with_extra(rec: logging.LogRecord, **extra) -> logging.LogRecord:
    rec.__dict__.update(extra)  # what Logger.makeRecord does with extra=
    return rec


def test_extra_fields_follow_the_message_as_json_like_the_js_sdk():
    rec = _with_extra(_record(msg="Order received", args=()), order_id=1042, paid=True, note="ünï")
    message = Message.from_record(rec, Severity.Info, include_stack=False).message
    assert message == 'Order received {\n  "order_id": 1042,\n  "paid": true,\n  "note": "ünï"\n}'


def test_a_record_without_extra_fields_keeps_its_message():
    rec = _record()
    logging.Formatter("%(asctime)s %(message)s").format(rec)  # sets message and asctime
    rec.shipbook_stack = []  # set by the handler on records it holds
    assert Message.from_record(rec, Severity.Info, include_stack=False).message == "hello world"


def test_a_value_json_cannot_encode_is_written_as_text():
    from datetime import datetime, timezone

    at = datetime(2026, 12, 21, 9, 30, tzinfo=timezone.utc)
    rec = _with_extra(_record(msg="Shipped", args=()), at=at)
    message = Message.from_record(rec, Severity.Info, include_stack=False).message
    assert message == 'Shipped {\n  "at": "2026-12-21 09:30:00+00:00"\n}'


def test_fields_json_cannot_write_at_all_still_make_a_message():
    loop: dict = {}
    loop["self"] = loop
    rec = _with_extra(_record(msg="Odd", args=()), loop=loop, by_pair={(1, 2): "x"})
    message = Message.from_record(rec, Severity.Info, include_stack=False).message
    assert message.startswith("Odd {'loop': {'self': {...}}")
    assert "(1, 2): 'x'" in message


def test_frameworks_own_extra_fields_are_left_out():
    django = _record(name="django.request", msg="Not Found: /x", args=())
    django = _with_extra(django, status_code=404, request=object())
    assert Message.from_record(django, Severity.Warning, False).message == "Not Found: /x"
    uvicorn = _with_extra(_record(name="uvicorn.error", msg="Started", args=()), color_message="x")
    assert Message.from_record(uvicorn, Severity.Info, False).message == "Started"


def test_an_apps_field_named_like_a_framework_one_is_kept():
    rec = _with_extra(_record(msg="Paid", args=()), status_code=200)
    message = Message.from_record(rec, Severity.Info, include_stack=False).message
    assert message == 'Paid {\n  "status_code": 200\n}'
