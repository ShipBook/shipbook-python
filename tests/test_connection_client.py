import datetime
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from shipbook import connection_client, context
from shipbook import session_manager as session_manager_module
from shipbook.cloud_uploader import CloudUploader
from shipbook.connection_client import ConnectionClient
from shipbook.models.message import Message
from shipbook.models.request_context import RequestContext
from shipbook.session_manager import SessionManager
from shipbook.severity import Severity
from shipbook.shipbook import _Runtime
from shipbook.storage import Storage
from tests.conftest import config_with, make_jwt

LOGIN = "/v2/auth/loginSdkServer"
INGEST = "/v2/sessions/ingest"
CONFIG = "/v2/auth/configSdkServer"

# Instead of a status: the server reads the request and never answers it,
HANG = -1
# or closes the connection without answering.
DROP = -2


class FakeApi:
    """A local HTTP server: the real ConnectionClient talks to it, so its 401 handling is run."""

    def __init__(self) -> None:
        self.paths: list[str] = []
        self.bodies: list[dict] = []
        # Per path, the answers in order; the last one repeats.
        self.answers: dict[str, list[tuple[int, dict, dict, bool]]] = {}
        self._closing = threading.Event()
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                api.paths.append(self.path)
                api.bodies.append(json.loads(raw or b"null"))
                answers = api.answers[self.path]
                status, body, headers, cut = answers.pop(0) if len(answers) > 1 else answers[0]
                if status == HANG:
                    api._closing.wait()
                    return
                # The server answers HTTP/1.0: the connection closes when the handler returns.
                if status == DROP:
                    return
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                # A cut answer announces twice the body it sends.
                self.send_header("Content-Length", str(len(payload) * (2 if cut else 1)))
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}/v2/"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def answer(self, path: str, status: int, body=None, headers=None, cut=False) -> None:
        self.answers.setdefault(path, []).append((status, body or {}, headers or {}, cut))

    def close(self) -> None:
        self._closing.set()
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def api():
    fake = FakeApi()
    yield fake
    fake.close()


@pytest.fixture(autouse=True)
def short_timeout(monkeypatch):
    monkeypatch.setattr(connection_client, "_TIMEOUT", 0.3)


@pytest.fixture
def session_manager(api):
    connection = ConnectionClient()
    connection.set_base_url(api.url)
    sm = SessionManager(connection)
    connection.set_deps(get_token=sm.get_token, refresh_token=sm.refresh)
    yield sm
    sm.destroy()


def _logged_in():
    return 200, {"token": make_jwt(time.time() + 3600), "config": {"loggers": []}}


def test_a_wrong_app_key_is_asked_once(api, session_manager):
    api.answer(LOGIN, 401, {"name": "AuthError", "message": "Unauthorized"})

    assert session_manager.login("app", "wrong-key") is None

    assert api.paths == [LOGIN]
    assert session_manager.get_token() is None


def test_an_expired_token_is_refreshed_and_the_request_sent_again(api, session_manager):
    api.answer(LOGIN, *_logged_in())
    api.answer(INGEST, 401, {"name": "TokenExpired", "message": "Token Expired"})
    api.answer(INGEST, 200, {"success": True})
    session_manager.login("app", "key")

    resp = session_manager._connection.request("sessions/ingest", {"sessions": []}, "POST")

    assert resp.ok
    assert api.paths == [LOGIN, INGEST, LOGIN, INGEST]


def test_a_token_that_stays_expired_is_refreshed_only_once(api, session_manager):
    api.answer(LOGIN, *_logged_in())
    api.answer(INGEST, 401, {"name": "TokenExpired", "message": "Token Expired"})
    session_manager.login("app", "key")

    resp = session_manager._connection.request("sessions/ingest", {"sessions": []}, "POST")

    assert resp.status == 401
    assert api.paths == [LOGIN, INGEST, LOGIN, INGEST]


def test_a_401_for_another_reason_does_not_log_in_again(api, session_manager):
    api.answer(LOGIN, *_logged_in())
    api.answer(INGEST, 401, {"name": "AuthError", "message": "Unauthorized"})
    session_manager.login("app", "key")

    resp = session_manager._connection.request("sessions/ingest", {"sessions": []}, "POST")

    assert resp.status == 401
    assert api.paths == [LOGIN, INGEST]


def test_an_app_deleted_while_running_stops_the_sdk(api, session_manager):
    api.answer(LOGIN, *_logged_in())
    api.answer(LOGIN, 401, {"name": "AuthError", "message": "Unauthorized"})
    api.answer(INGEST, 401, {"name": "TokenExpired", "message": "Token Expired"})
    session_manager.login("app", "key")

    resp = session_manager._connection.request("sessions/ingest", {"sessions": []}, "POST")

    assert resp.status == 401
    assert api.paths == [LOGIN, INGEST, LOGIN]
    # Without a token the uploader sends nothing more.
    assert session_manager.get_token() is None


def test_the_wait_the_server_asks_for_is_read(api, session_manager):
    api.answer(INGEST, 429, {"name": "TooManyRequestsError"}, {"Retry-After": "120"})

    resp = session_manager._connection.request("sessions/ingest", {"sessions": []}, "POST")

    assert resp.status == 429
    assert resp.retry_after == 120


@pytest.mark.parametrize("fault", [HANG, DROP])
def test_a_request_the_server_does_not_answer_is_a_failed_response(api, session_manager, fault):
    api.answer(INGEST, fault)

    resp = session_manager._connection.request("sessions/ingest", {"sessions": []}, "POST")

    assert not resp.ok
    assert resp.status == 0


@pytest.mark.parametrize("status", [200, 503])
def test_an_answer_cut_off_is_a_failed_response_with_its_status(api, session_manager, status):
    api.answer(INGEST, status, {"name": "x" * 100}, cut=True)

    resp = session_manager._connection.request("sessions/ingest", {"sessions": []}, "POST")

    assert not resp.ok
    # A 503 the server did send is still a 503, so the uploader waits as for one.
    assert resp.status == (0 if status == 200 else 503)


@pytest.mark.parametrize("fault", [HANG, DROP])
def test_a_login_the_server_does_not_answer_is_tried_again(
    api, session_manager, monkeypatch, fault
):
    monkeypatch.setattr(session_manager_module, "_LOGIN_RETRY_SECONDS", 0.1)
    api.answer(LOGIN, fault)
    api.answer(LOGIN, *_logged_in())

    assert session_manager.login("app", "key") is None

    assert _wait_for(lambda: session_manager.get_token() is not None, 3)
    assert api.paths == [LOGIN, LOGIN]


def _wait_for(predicate, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _uploaded(api) -> list[str]:
    return [
        log["message"]
        for path, body in zip(api.paths, api.bodies)
        if path == INGEST
        for session in body["sessions"]
        for log in session["logs"]
    ]


@pytest.fixture
def worker(api, session_manager, tmp_path):
    api.answer(LOGIN, *_logged_in())
    session_manager.login("app", "key")
    up = CloudUploader(
        session_manager._connection,
        session_manager,
        Storage(directory=str(tmp_path)),
        config_with(maxTime=0.05),
    )
    yield up
    up.shutdown(0.5)


@pytest.mark.parametrize("fault", [HANG, DROP])
def test_an_upload_the_server_does_not_answer_is_sent_again(api, worker, fault):
    api.answer(INGEST, fault)
    api.answer(INGEST, 200, {"success": True})

    worker.push(Message(severity=Severity.Warning, message="kept", tag="app"))

    assert _wait_for(lambda: api.paths.count(INGEST) == 2, 3)
    assert _uploaded(api) == ["kept", "kept"]


def test_an_upload_that_raises_does_not_stop_the_uploads(api, worker):
    api.answer(INGEST, 200, {"success": True})
    # The app's own attribute that JSON can't encode: that batch can never go up.
    attributes: dict = {"at": datetime.datetime.now()}
    job = RequestContext(session_id="job", attributes=attributes, is_background=True)
    with context.run(job):
        worker.push(Message(severity=Severity.Warning, message="lost", tag="app"))
    time.sleep(0.3)

    worker.push(Message(severity=Severity.Warning, message="after", tag="app"))

    assert _wait_for(lambda: _uploaded(api) == ["after"], 3)


def test_the_config_refresh_starts_after_a_first_login_that_was_retried(api, monkeypatch, tmp_path):
    monkeypatch.setenv("SHIPBOOK_STORAGE_PATH", str(tmp_path))
    monkeypatch.setattr(session_manager_module, "_LOGIN_RETRY_SECONDS", 0.1)
    api.answer(LOGIN, 503)
    api.answer(
        LOGIN,
        200,
        {"token": make_jwt(time.time() + 3600), "config": {"configRefreshInterval": 1}},
    )
    api.answer(CONFIG, 200, {"configRefreshInterval": 1})
    runtime = _Runtime("app", "key", None, api.url)
    try:
        runtime.start()

        assert _wait_for(lambda: CONFIG in api.paths, 3)
        assert api.paths[:2] == [LOGIN, LOGIN]
    finally:
        runtime.shutdown()
