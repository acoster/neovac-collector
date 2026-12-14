"""Runs the collector against a fake myEnergy, auth server and VictoriaMetrics."""

import json
import threading
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

import neovac_collector as nc


class Fake:
    """Shared state of the fake servers."""

    def __init__(self):
        self.imported: list[str] = []
        self.logins = 0
        self.expire_session = False
        # "prompt_login": the auth server shows its login page for prompt=login
        # even with a session; "always": it never sends a session back.
        self.login_page = None
        self.values = {
            "Water": [("2026-12-10", 527.4, False), ("2026-12-11", 441.17, False)],
            "Heating": [("2026-12-10", 22.32, False), ("2026-12-11", 16.59, True)],
        }


def serve(handler_cls, fake):
    handler = type("H", (handler_cls,), {"fake": fake, "log_message": lambda *a: None})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"


class Base(BaseHTTPRequestHandler):
    def reply(self, status, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else b""
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def env(tmp_path):
    fake = Fake()
    urls = {}

    class Auth(Base):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if body["password"] != "secret":
                return self.reply(400, {"ErrorCode": "WrongPassword"})
            self.reply(200, {"redirectUrl": body["redirectUrl"]}, {"Set-Cookie": "idsrv=1; Path=/"})

        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/auth/login":
                return self.reply(200, {})
            if u.path == "/connect/authorize" and "idsrv=1" in (self.headers.get("Cookie") or ""):
                prompt = parse_qs(u.query).get("prompt", [""])[0]
                if fake.login_page == "always" or (fake.login_page == "prompt_login" and prompt == "login"):
                    return self.reply(302, headers={"Location": "/auth/login?ReturnUrl=x"})
                return self.reply(302, headers={"Location": f"{urls['me']}/signin-oidc?code=abc"})
            self.reply(400)

    class MyEnergy(Base):
        def authed(self):
            return "session=ok" in (self.headers.get("Cookie") or "") and not fake.expire_session

        def do_POST(self):
            u = urlparse(self.path)
            if u.path == "/connect/challenge":
                prompt = parse_qs(u.query)["prompt"][0]
                location = f"{urls['auth']}/connect/authorize?client_id=x&prompt={prompt}"
                return self.reply(302, headers={"Location": location})
            self.reply(404)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/signin-oidc":
                fake.logins += 1
                fake.expire_session = False
                return self.reply(302, headers={"Location": "/", "Set-Cookie": "session=ok; Path=/"})
            if u.path == "/":
                return self.reply(200, {})
            if not self.authed():
                return self.reply(401)
            if u.path == "/api/v4/usageunits":
                return self.reply(200, [{"usageUnitId": 42, "hasConsumptions": True}])
            category = u.path.rsplit("/", 1)[-1]
            if category not in fake.values:
                return self.reply(404)
            q = parse_qs(u.query)
            assert q["resolution"] == ["Daily"]
            start, end = q["startdate"][0][:10], q["enddate"][0][:10]
            values = [
                {"date": f"{d}T00:00:00", "value": v, "isInterpolated": i}
                for d, v, i in fake.values[category]
                if start <= d < end
            ]
            unit = "Liter" if category == "Water" else "KiloWattHours"
            self.reply(200, {"measurementUnit": unit, "currentPeriodValues": values})

    class VM(Base):
        def do_POST(self):
            assert self.path == "/api/v1/import/prometheus"
            fake.imported += self.rfile.read(int(self.headers["Content-Length"])).decode().splitlines()
            self.reply(204)

    servers = []
    for name, cls in (("auth", Auth), ("me", MyEnergy), ("vm", VM)):
        server, urls[name] = serve(cls, fake)
        servers.append(server)

    cfg = nc.Config(
        email="a@example.com",
        password="secret",
        vm_url=urls["vm"],
        state_file=tmp_path / "state.json",
        categories=["Water", "WaterWarm", "Heating"],
        lookback_days=10,
        backfill_days=30,
        interval_hours=6,
        healthcheck_url=None,
    )
    client = nc.NeoVac(cfg.email, cfg.password, myenergy_url=urls["me"], auth_url=urls["auth"])
    yield fake, cfg, client
    for s in servers:
        s.shutdown()


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(nc.time, "sleep", lambda s: None)


TODAY = date(2026, 12, 12)


def test_collects_measured_days_with_their_own_timestamps(env):
    fake, cfg, client = env
    n = nc.collect(client, cfg, nc.State(cfg.state_file), TODAY)

    assert n == 3  # the interpolated heating day is left out
    assert fake.logins == 1
    midnight_dec_10 = int(datetime(2026, 12, 10, tzinfo=nc.TZ).timestamp() * 1000)
    assert (
        f'neovac_daily_consumption{{usage_unit="42",category="water",unit="l"}} 527.4 {midnight_dec_10}'
        in fake.imported
    )
    assert any('category="heating",unit="kWh"} 22.32' in line for line in fake.imported)


def test_second_run_pushes_nothing_twice_and_picks_up_corrections(env):
    fake, cfg, client = env
    nc.collect(client, cfg, nc.State(cfg.state_file), TODAY)
    before = len(fake.imported)

    assert nc.collect(client, cfg, nc.State(cfg.state_file), TODAY) == 0
    assert len(fake.imported) == before

    # NeoVac replaces the interpolated value with a measured one.
    fake.values["Heating"][1] = ("2026-12-11", 17.0, False)
    assert nc.collect(client, cfg, nc.State(cfg.state_file), TODAY) == 1
    assert fake.imported[-1].split()[1] == "17.0"


def test_logs_in_again_when_the_session_expires(env):
    fake, cfg, client = env
    nc.collect(client, cfg, nc.State(cfg.state_file), TODAY)
    fake.expire_session = True
    nc.collect(client, cfg, nc.State(cfg.state_file), TODAY)
    assert fake.logins == 2


def test_wrong_password_is_reported(env):
    fake, cfg, client = env
    client.password = "wrong"
    with pytest.raises(nc.AuthError, match="WrongPassword"):
        client.login()


def test_recovers_when_the_auth_server_shows_its_login_page_again(env):
    fake, cfg, client = env
    fake.login_page = "prompt_login"
    client.login()
    assert client.logged_in
    assert fake.logins == 1


def test_reports_where_login_stopped_when_no_session_comes_back(env):
    fake, cfg, client = env
    fake.login_page = "always"
    with pytest.raises(nc.AuthError, match=r"HTTP 200 on 127\.0\.0\.1:\d+/auth/login"):
        client.login()


def test_timestamps_follow_swiss_local_midnight():
    summer = nc.Sample(1, "Water", date(2026, 7, 1), 1.0, "l").line()
    winter = nc.Sample(1, "Water", date(2026, 1, 1), 1.0, "l").line()
    # Midnight in Zurich is 22:00 UTC the day before in summer, 23:00 in winter.
    assert summer.endswith(str(int(datetime(2026, 6, 30, 22, tzinfo=timezone.utc).timestamp() * 1000)))
    assert winter.endswith(str(int(datetime(2025, 12, 31, 23, tzinfo=timezone.utc).timestamp() * 1000)))


def test_state_forgets_old_days_but_keeps_the_series(tmp_path):
    state = nc.State(tmp_path / "s.json")
    state.mark([nc.Sample(1, "Water", date(2020, 1, 1), 1.0, "l")])
    state.save(keep_after=date(2026, 1, 1))
    again = nc.State(tmp_path / "s.json")
    assert again.has_series("1/Water")
    assert again.pushed["1/Water"] == set()
