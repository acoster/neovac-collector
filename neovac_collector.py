#!/usr/bin/env python3
"""Copy daily NeoVac myEnergy consumption into VictoriaMetrics.

NeoVac publishes one value per day (water in litres, heating in kWh), usually
the morning after. Each value is pushed with the timestamp of the day it
belongs to, so a graph shows it on the right day however late it arrived.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import requests

MYENERGY_URL = "https://myenergy.neovac.ch"
AUTH_URL = "https://auth.neovac.ch"
TZ = ZoneInfo("Europe/Zurich")
TIMEOUT = 30
METRIC = "neovac_daily_consumption"
UNITS = {"Liter": "l", "KiloWattHours": "kWh", "CubicMeter": "m3"}
REDIRECTS = {301, 302, 303, 307, 308}

log = logging.getLogger("neovac")


class AuthError(Exception):
    """Login failed, or the session could not be (re)established."""


class NeoVac:
    """Minimal client for the myEnergy web app's JSON API.

    The web app keeps its session in cookies on myenergy.neovac.ch, which it
    gets through an OIDC login on auth.neovac.ch:

    1. POST /connect/challenge on myEnergy answers with the authorize URL.
    2. POST /api/v1/Account/Login on the auth server, with the credentials and
       that authorize URL's path as redirectUrl.
    3. GET the authorize URL and follow the redirects back to myEnergy, which
       sets the session cookies.

    The challenge asks for prompt=login, so the auth server can show its login
    page at step 3 even though step 2 succeeded. A second challenge with
    prompt=none then reuses the session step 2 made.
    """

    def __init__(
        self,
        email: str,
        password: str,
        myenergy_url: str = MYENERGY_URL,
        auth_url: str = AUTH_URL,
    ) -> None:
        self.email = email
        self.password = password
        self.myenergy_url = myenergy_url.rstrip("/")
        self.auth_url = auth_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "neovac-collector"
        self.logged_in = False

    def login(self) -> None:
        s = self.session
        s.cookies.clear()
        self.logged_in = False

        authorize = self._challenge("login")
        u = urlparse(authorize)
        authorize_path = u.path + (f"?{u.query}" if u.query else "")

        r = s.post(
            f"{self.auth_url}/api/v1/Account/Login",
            json={
                "username": self.email,
                "password": self.password,
                "redirectUrl": authorize_path,
            },
            headers={"Origin": self.auth_url, "Accept": "application/json"},
            allow_redirects=False,
            timeout=TIMEOUT,
        )
        if r.status_code not in (200, 204):
            raise AuthError(f"login rejected: HTTP {r.status_code} {_error_code(r)}".rstrip())
        redirect = _json_field(r, "redirectUrl")
        url = urljoin(self.auth_url, redirect if redirect and redirect != "/" else authorize_path)

        landed = self._follow(url)
        if not _same_host(landed, self.myenergy_url):
            log.info("auth server showed %s after login, retrying with prompt=none", _where(landed))
            landed = self._follow(self._challenge("none"))
            if not _same_host(landed, self.myenergy_url):
                raise AuthError(
                    f"login stopped at HTTP 200 on {_where(landed)}: the auth server took the "
                    "password but did not send a session back to myEnergy"
                )

        r = s.get(f"{self.myenergy_url}/api/v4/usageunits", headers={"Accept": "application/json"}, timeout=TIMEOUT)
        if r.status_code != 200:
            raise AuthError(f"logged in, but the API answered HTTP {r.status_code}")
        self.logged_in = True
        log.info("logged in to myEnergy")

    def _challenge(self, prompt: str) -> str:
        """Ask myEnergy where to authorize. Returns the authorize URL."""
        r = self.session.post(
            f"{self.myenergy_url}/connect/challenge",
            params={"prompt": prompt},
            headers={"Origin": self.myenergy_url, "Accept": "application/json, text/html"},
            allow_redirects=False,
            timeout=TIMEOUT,
        )
        location = r.headers.get("Location")
        if not location:
            raise AuthError(f"challenge answered {r.status_code} without a redirect")
        return urljoin(self.myenergy_url, location)

    def _follow(self, url: str) -> str:
        """Follow redirects from url. Returns the URL of the page that answers 200."""
        for _ in range(15):
            r = self.session.get(
                url,
                allow_redirects=False,
                headers={"Accept": "text/html,application/json"},
                timeout=TIMEOUT,
            )
            location = r.headers.get("Location")
            if location and (r.status_code in REDIRECTS or r.status_code == 401):
                url = urljoin(url, location)
                continue
            if r.status_code == 200:
                return url
            raise AuthError(f"login stopped at HTTP {r.status_code} on {_where(url)}")
        raise AuthError("too many redirects during login")

    def get(self, path: str, params: dict | None = None):
        """GET an API path as JSON. None for 404. Logs in again once on 401."""
        if not self.logged_in:
            self.login()
        url = f"{self.myenergy_url}/api/v4/{path.lstrip('/')}"
        for attempt in (1, 2):
            r = self.session.get(url, params=params, headers={"Accept": "application/json"}, timeout=TIMEOUT)
            if r.status_code == 401 and attempt == 1:
                log.info("session expired, logging in again")
                self.login()
                continue
            if r.status_code == 404:
                return None
            r.raise_for_status()
            return r.json() if r.content else None
        raise AuthError("still unauthorised after logging in again")

    def usage_units(self) -> list[dict]:
        data = self.get("usageunits") or []
        return [u for u in data if u.get("hasConsumptions", True)]

    def daily(self, unit_id: int, category: str, start: date, end: date) -> dict | None:
        """Daily values for start..end (both dates included)."""
        return self.get(
            f"usageunits/{unit_id}/consumption/{category}",
            params={
                "resolution": "Daily",
                "startdate": f"{start:%Y-%m-%d}T00:00:00",
                "enddate": f"{end + timedelta(days=1):%Y-%m-%d}T00:00:00",
            },
        )


def _json_field(r: requests.Response, field: str):
    try:
        data = r.json()
    except ValueError:
        return None
    return data.get(field) if isinstance(data, dict) else None


def _error_code(r: requests.Response) -> str:
    return _json_field(r, "ErrorCode") or ""


def _same_host(a: str, b: str) -> bool:
    return urlparse(a).netloc == urlparse(b).netloc


def _where(url: str) -> str:
    u = urlparse(url)
    return f"{u.netloc}{u.path}"


@dataclass(frozen=True)
class Sample:
    unit_id: int
    category: str
    day: date
    value: float
    unit: str

    @property
    def key(self) -> str:
        return f"{self.unit_id}/{self.category}"

    def line(self) -> str:
        """One line of the Prometheus text format, timestamped at local midnight."""
        midnight = datetime(self.day.year, self.day.month, self.day.day, tzinfo=TZ)
        labels = f'usage_unit="{self.unit_id}",category="{_snake(self.category)}",unit="{self.unit}"'
        return f"{METRIC}{{{labels}}} {self.value!r} {int(midnight.timestamp() * 1000)}"


def _snake(name: str) -> str:
    return "".join("_" + c.lower() if c.isupper() and i else c.lower() for i, c in enumerate(name))


def parse(unit_id: int, category: str, data: dict | None) -> list[Sample]:
    """Measured daily values from a consumption response. Interpolated ones are
    skipped: NeoVac replaces them with measured values later."""
    if not data:
        return []
    unit = UNITS.get(data.get("measurementUnit", ""), data.get("measurementUnit", "unknown"))
    samples = []
    for v in data.get("currentPeriodValues") or []:
        if v.get("isInterpolated") or v.get("value") is None:
            continue
        day = datetime.fromisoformat(v["date"]).date()
        samples.append(Sample(unit_id, category, day, float(v["value"]), unit))
    return samples


class State:
    """Which days were already pushed, per series, so nothing is sent twice."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.pushed: dict[str, set[str]] = {}
        if path.exists():
            raw = json.loads(path.read_text())
            self.pushed = {k: set(v) for k, v in raw.get("pushed", {}).items()}

    def has_series(self, key: str) -> bool:
        return key in self.pushed

    def new(self, samples: list[Sample]) -> list[Sample]:
        return [s for s in samples if s.day.isoformat() not in self.pushed.get(s.key, set())]

    def mark(self, samples: list[Sample]) -> None:
        for s in samples:
            self.pushed.setdefault(s.key, set()).add(s.day.isoformat())

    def save(self, keep_after: date) -> None:
        """Write the state, forgetting days older than keep_after: those are
        never fetched again once a series has been backfilled."""
        cutoff = keep_after.isoformat()
        pushed = {k: sorted(d for d in v if d >= cutoff) for k, v in self.pushed.items()}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"pushed": pushed}, indent=1))
        tmp.replace(self.path)


def push(vm_url: str, samples: list[Sample]) -> None:
    if not samples:
        return
    body = "\n".join(s.line() for s in samples) + "\n"
    r = requests.post(f"{vm_url.rstrip('/')}/api/v1/import/prometheus", data=body.encode(), timeout=TIMEOUT)
    r.raise_for_status()


def chunks(start: date, end: date, days: int):
    while start <= end:
        stop = min(start + timedelta(days=days - 1), end)
        yield start, stop
        start = stop + timedelta(days=1)


@dataclass
class Config:
    email: str
    password: str
    vm_url: str
    state_file: Path
    categories: list[str]
    lookback_days: int
    backfill_days: int
    interval_hours: float
    healthcheck_url: str | None

    @classmethod
    def from_env(cls) -> Config:
        missing = [k for k in ("NEOVAC_EMAIL", "NEOVAC_PASSWORD", "VM_URL") if not os.environ.get(k)]
        if missing:
            sys.exit(f"missing environment variables: {', '.join(missing)}")
        return cls(
            email=os.environ["NEOVAC_EMAIL"],
            password=os.environ["NEOVAC_PASSWORD"],
            vm_url=os.environ["VM_URL"],
            state_file=Path(os.environ.get("STATE_FILE", "/data/state.json")),
            categories=os.environ.get("NEOVAC_CATEGORIES", "Water,WaterWarm,WaterCold,Heating").split(","),
            lookback_days=int(os.environ.get("NEOVAC_LOOKBACK_DAYS", "10")),
            backfill_days=int(os.environ.get("NEOVAC_BACKFILL_DAYS", "730")),
            interval_hours=float(os.environ.get("NEOVAC_INTERVAL_HOURS", "6")),
            healthcheck_url=os.environ.get("HEALTHCHECK_URL") or None,
        )


def collect(client: NeoVac, cfg: Config, state: State, today: date) -> int:
    """Fetch and push everything new. Returns the number of samples pushed."""
    yesterday = today - timedelta(days=1)
    keep_after = today - timedelta(days=cfg.lookback_days + 30)
    total = 0
    for unit in client.usage_units():
        unit_id = unit["usageUnitId"]
        for category in cfg.categories:
            key = f"{unit_id}/{category}"
            backfill = not state.has_series(key)
            days = cfg.backfill_days if backfill else cfg.lookback_days
            samples = []
            for start, end in chunks(yesterday - timedelta(days=days - 1), yesterday, 90):
                samples += parse(unit_id, category, client.daily(unit_id, category, start, end))
                time.sleep(0.5)
            new = state.new(samples)
            push(cfg.vm_url, new)
            state.mark(new)
            state.pushed.setdefault(key, set())
            # Saved after every series, so a failure later in the run can't
            # make the next run push these samples a second time.
            state.save(keep_after)
            total += len(new)
            log.info("%s: %d new day(s)%s", key, len(new), " (backfill)" if backfill else "")
    return total


def ping(url: str | None, suffix: str = "") -> None:
    if not url:
        return
    try:
        requests.get(url.rstrip("/") + suffix, timeout=10)
    except requests.RequestException as err:
        log.warning("healthcheck ping failed: %s", err)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--once", action="store_true", help="run once and exit, for cron")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    cfg = Config.from_env()
    client = NeoVac(cfg.email, cfg.password)
    while True:
        try:
            state = State(cfg.state_file)
            n = collect(client, cfg, state, datetime.now(TZ).date())
            log.info("pushed %d sample(s)", n)
            ping(cfg.healthcheck_url)
        except Exception as err:  # keep running; the healthcheck reports it
            log.error("run failed: %s", err)
            ping(cfg.healthcheck_url, "/fail")
            if args.once:
                sys.exit(1)
        if args.once:
            return
        time.sleep(cfg.interval_hours * 3600)


if __name__ == "__main__":
    main()
