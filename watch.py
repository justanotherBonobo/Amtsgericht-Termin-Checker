#!/usr/bin/env python3
"""
justiztermine-watcher
=====================
Pollt die öffentliche API von justiztermine.nrw.de nach freien Terminen für
ein Gericht + Anliegen und meldet per Discord-Webhook jeden Tag, der früher
liegt als der bereits gebuchte Termin.

Designentscheidungen (bewusst, nicht zufällig):

* **Mengen-State statt Ratsche.** Gemeldet wird jeder passende Tag, der noch
  nicht gemeldet wurde -- nicht nur ein neuer "frühester". Ein Tag, der aus
  der API verschwindet und später wiederkommt, wird nach einer Karenzzeit
  erneut gemeldet.
* **State ist an die Config gebunden.** Aendert sich agency/service/gebuchter
  Termin, wird der State verworfen statt stillschweigend weiterverwendet.
  Tage in der Vergangenheit fliegen bei jedem Durchlauf raus.
* **State wird erst nach zugestellter Nachricht persistiert.** Schlägt der
  Webhook fehl, bleibt der Tag "neu" und wird beim nächsten Durchlauf erneut
  versucht.
* **Kein Durchlauf kann den Prozess beenden.** Jede Ausnahme wird geloggt, die
  Schleife läuft weiter; SIGTERM beendet sauber.
* **Stille ist erkennbar.** Ein Heartbeat meldet sich regelmäßig auch dann,
  wenn es nichts zu melden gibt, und längere Ausfälle der API werden aktiv
  gemeldet.

Nur Standardbibliothek -- keine Abhängigkeiten, damit der systemd-Dienst mit
dem System-Python läuft und nicht an einer venv/Conda-Umgebung hängt.

Nutzung:
    python3 watch.py [--once] [--dry-run] [--config PFAD]
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import random
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, NamedTuple, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = SCRIPT_DIR / "config.json"
STATE_VERSION = 2

KNOWN_CONFIG_KEYS = {
    "agency_id", "agency_name", "service_id", "service_name",
    "discord_webhook_url", "current_appointment_date", "interval_seconds",
    "jitter_seconds", "state_file", "base_url", "booking_url",
    "request_timeout_seconds", "user_agent", "renotify_after_hours",
    "heartbeat_hours", "max_days_in_message", "webhook_max_attempts",
    "failure_alert_after",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stdout,
)
log = logging.getLogger("justiztermine-watcher")


class WatcherError(RuntimeError):
    """Fachlicher Fehler beim Abfragen der API."""


# ---------------------------------------------------------------- Config ----

@dataclass
class Config:
    agency_id: int
    agency_name: str
    service_id: int
    service_name: str
    discord_webhook_url: str
    current_appointment_date: Optional[date]
    interval_seconds: int
    jitter_seconds: int
    state_file: Path
    base_url: str
    booking_url: str
    request_timeout_seconds: int
    user_agent: str
    renotify_after_hours: float
    heartbeat_hours: float
    max_days_in_message: int
    webhook_max_attempts: int
    failure_alert_after: int
    dry_run: bool = False

    @property
    def fingerprint(self) -> str:
        """Identität der Ueberwachung. Aendert sie sich, ist der alte State
        wertlos und wird verworfen."""
        booked = (
            self.current_appointment_date.isoformat()
            if self.current_appointment_date
            else "-"
        )
        return f"v{STATE_VERSION}:{self.agency_id}/{self.service_id}/{booked}"

    def redact(self, text: str) -> str:
        """Verhindert, dass die Webhook-URL (inkl. Token) je im Log landet."""
        if self.discord_webhook_url and self.discord_webhook_url in text:
            text = text.replace(self.discord_webhook_url, "<webhook-url>")
        return text

    @classmethod
    def load(cls, path: Path, dry_run: bool = False) -> "Config":
        if not path.exists():
            log.error(
                "Config-Datei %s fehlt. config.example.json kopieren und anpassen.",
                path,
            )
            sys.exit(1)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.error("Config %s ist nicht lesbar/kein gültiges JSON: %s", path, exc)
            sys.exit(1)

        unknown = {
            k for k in raw
            if not k.startswith("_") and k not in KNOWN_CONFIG_KEYS
        }
        if unknown:
            log.warning("Unbekannte Config-Schlüssel werden ignoriert: %s",
                        ", ".join(sorted(unknown)))

        try:
            agency_id = int(raw["agency_id"])
            service_id = int(raw["service_id"])
            webhook = str(raw["discord_webhook_url"]).strip()
        except (KeyError, TypeError, ValueError) as exc:
            log.error("Pflichtfeld fehlt oder ist ungültig in %s: %s", path, exc)
            sys.exit(1)

        if not webhook.startswith("https://"):
            log.error("discord_webhook_url sieht nicht nach einer URL aus.")
            sys.exit(1)

        booked_raw = raw.get("current_appointment_date")
        booked: Optional[date] = None
        if booked_raw:
            try:
                booked = datetime.strptime(str(booked_raw), "%Y-%m-%d").date()
            except ValueError:
                log.error(
                    "current_appointment_date %r ist kein Datum im Format "
                    "JJJJ-MM-TT.", booked_raw,
                )
                sys.exit(1)

        state_path = Path(raw.get("state_file", "state.json"))
        if not state_path.is_absolute():
            state_path = SCRIPT_DIR / state_path

        cfg = cls(
            agency_id=agency_id,
            agency_name=str(raw.get("agency_name", agency_id)),
            service_id=service_id,
            service_name=str(raw.get("service_name", service_id)),
            discord_webhook_url=webhook,
            current_appointment_date=booked,
            interval_seconds=max(60, int(raw.get("interval_seconds", 600))),
            jitter_seconds=max(0, int(raw.get("jitter_seconds", 30))),
            state_file=state_path,
            base_url=str(raw.get("base_url", "https://justiztermine.nrw.de")).rstrip("/"),
            booking_url=str(raw.get("booking_url",
                                    "https://justiztermine.nrw.de/#/date_first")),
            request_timeout_seconds=max(5, int(raw.get("request_timeout_seconds", 15))),
            user_agent=str(raw.get(
                "user_agent",
                "Mozilla/5.0 (compatible; JustiztermineWatcher/2.0; personal use)",
            )),
            renotify_after_hours=float(raw.get("renotify_after_hours", 6)),
            heartbeat_hours=float(raw.get("heartbeat_hours", 24)),
            max_days_in_message=max(1, int(raw.get("max_days_in_message", 6))),
            webhook_max_attempts=max(1, int(raw.get("webhook_max_attempts", 4))),
            failure_alert_after=max(1, int(raw.get("failure_alert_after", 6))),
            dry_run=dry_run,
        )

        # Genau der Fehler, der diesen Watcher acht Tage lang stumm gemacht hat:
        # ein Vergleichsdatum in der Vergangenheit filtert jeden Treffer weg.
        if cfg.current_appointment_date and cfg.current_appointment_date <= date.today():
            log.warning(
                "current_appointment_date (%s) liegt nicht in der Zukunft -- es "
                "kann kein Termin davor liegen. Bitte Config aktualisieren oder "
                "den Wert auf null setzen.",
                cfg.current_appointment_date,
            )

        try:
            mode = path.stat().st_mode & 0o077
            if mode:
                log.warning(
                    "%s ist für andere Nutzer lesbar (enthält das Webhook-Token). "
                    "Empfehlung: chmod 600 %s", path, path,
                )
        except OSError:
            pass

        return cfg


# ----------------------------------------------------------------- State ----

def _parse_date(value: Any) -> Optional[date]:
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _parse_dt(value: Any) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


class State:
    """Was schon gemeldet wurde, was zuletzt gesehen wurde, wann der letzte
    Heartbeat rausging. An den Config-Fingerprint gebunden."""

    def __init__(self, path: Path, fingerprint: str, read_only: bool = False):
        self.path = path
        self.fingerprint = fingerprint
        self.read_only = read_only
        self.notified: dict[date, datetime] = {}
        self.last_seen_days: set[date] = set()
        self.last_heartbeat: Optional[datetime] = None
        self._load()

    def _reset(self, reason: str) -> None:
        self.notified = {}
        self.last_seen_days = set()
        self.last_heartbeat = None
        log.warning("State wird neu aufgebaut: %s", reason)

    def _load(self) -> None:
        if not self.path.exists():
            log.info("Kein State vorhanden (%s) -- starte mit leerem State.", self.path)
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self._reset(f"State-Datei nicht lesbar ({exc})")
            return
        if not isinstance(data, dict):
            self._reset("State-Datei hat unerwartete Struktur")
            return
        if data.get("version") != STATE_VERSION:
            self._reset(
                f"State-Version {data.get('version')!r} passt nicht zu "
                f"{STATE_VERSION} (älteres Format)"
            )
            return
        if data.get("fingerprint") != self.fingerprint:
            self._reset(
                f"Config hat sich geändert ({data.get('fingerprint')!r} -> "
                f"{self.fingerprint!r})"
            )
            return

        for raw_day, raw_ts in (data.get("notified") or {}).items():
            day = _parse_date(raw_day)
            ts = _parse_dt(raw_ts)
            if day and ts:
                self.notified[day] = ts
        for raw_day in (data.get("last_seen_days") or []):
            day = _parse_date(raw_day)
            if day:
                self.last_seen_days.add(day)
        self.last_heartbeat = _parse_dt(data.get("last_heartbeat"))
        log.info(
            "State geladen: %d gemeldete Tage, %d zuletzt gesehene Tage.",
            len(self.notified), len(self.last_seen_days),
        )

    def prune(self, today: date) -> None:
        """Vergangene Tage können nie wieder relevant sein."""
        self.notified = {d: t for d, t in self.notified.items() if d >= today}
        self.last_seen_days = {d for d in self.last_seen_days if d >= today}

    def save(self) -> None:
        if self.read_only:
            log.debug("[dry-run] State wird nicht geschrieben.")
            return
        data = {
            "version": STATE_VERSION,
            "fingerprint": self.fingerprint,
            "notified": {
                d.isoformat(): t.isoformat(timespec="seconds")
                for d, t in sorted(self.notified.items())
            },
            "last_seen_days": [d.isoformat() for d in sorted(self.last_seen_days)],
            "last_heartbeat": (
                self.last_heartbeat.isoformat(timespec="seconds")
                if self.last_heartbeat else None
            ),
        }
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        try:
            tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                           encoding="utf-8")
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)   # atomar, kein halb geschriebener State
        except OSError as exc:
            log.error("State konnte nicht geschrieben werden: %s", exc)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


# ------------------------------------------------------------------ HTTP ----

class HttpResult(NamedTuple):
    status: int
    headers: Any
    body: str


def http_request(url: str, *, method: str = "GET",
                 payload: Optional[dict] = None,
                 user_agent: str = "python-urllib",
                 timeout: int = 15) -> HttpResult:
    """Dünne urllib-Hülle. Gibt auch 4xx/5xx als Ergebnis zurück statt zu
    werfen -- Transportfehler werfen weiterhin (URLError/OSError)."""
    headers = {
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "User-Agent": user_agent,
    }
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            charset = resp.headers.get_content_charset() or "utf-8"
            return HttpResult(resp.status, resp.headers,
                              resp.read().decode(charset, "replace"))
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - Body ist reine Diagnose
            body = ""
        return HttpResult(exc.code, exc.headers, body)


def fetch_available_days(cfg: Config) -> list[date]:
    query = urllib.parse.urlencode(
        {"agency_id": cfg.agency_id, "service_id": cfg.service_id}
    )
    url = f"{cfg.base_url}/api/public/de/available_dates?{query}"
    res = http_request(url, user_agent=cfg.user_agent,
                       timeout=cfg.request_timeout_seconds)
    if res.status != 200:
        raise WatcherError(f"API antwortete mit HTTP {res.status}: {res.body[:200]}")
    try:
        payload = json.loads(res.body)
    except ValueError as exc:
        raise WatcherError(f"API-Antwort ist kein JSON: {exc}") from exc
    entries = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        raise WatcherError(f"Unerwartete API-Struktur: {res.body[:200]}")

    days: set[date] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        day = _parse_date(entry.get("day"))
        if day:
            days.add(day)
        else:
            log.warning("Unerwarteter Eintrag in API-Antwort: %r", entry)
    return sorted(days)


def send_discord(cfg: Config, content: str, *, kind: str = "Nachricht") -> bool:
    """Zustellung mit Retry. Gibt True nur bei tatsächlich bestätigtem
    Versand zurück -- der Aufrufer persistiert erst danach."""
    if cfg.dry_run:
        log.info("[dry-run] %s würde gesendet:\n%s", kind, content)
        return True

    for attempt in range(1, cfg.webhook_max_attempts + 1):
        wait: Optional[float] = None
        try:
            res = http_request(cfg.discord_webhook_url, method="POST",
                               payload={"content": content},
                               user_agent=cfg.user_agent,
                               timeout=cfg.request_timeout_seconds)
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            log.warning("Discord nicht erreichbar (Versuch %d/%d): %s",
                        attempt, cfg.webhook_max_attempts,
                        cfg.redact(str(exc)))
            wait = min(60.0, 5.0 * 2 ** (attempt - 1))
        else:
            if res.status < 300:
                log.info("%s an Discord zugestellt (HTTP %d).", kind, res.status)
                return True
            if res.status == 429:
                wait = 5.0
                try:
                    body = json.loads(res.body)
                    wait = float(body.get("retry_after", wait))
                except (ValueError, TypeError):
                    header = res.headers.get("Retry-After") if res.headers else None
                    if header:
                        try:
                            wait = float(header)
                        except ValueError:
                            pass
                wait = min(max(wait, 1.0), 60.0)
                log.warning("Discord-Ratelimit, warte %.1fs (Versuch %d/%d).",
                            wait, attempt, cfg.webhook_max_attempts)
            elif res.status >= 500:
                wait = min(60.0, 5.0 * 2 ** (attempt - 1))
                log.warning("Discord-Serverfehler HTTP %d, warte %.1fs "
                            "(Versuch %d/%d).", res.status, wait, attempt,
                            cfg.webhook_max_attempts)
            else:
                # 4xx außer 429: Webhook gelöscht, Token falsch, Payload
                # zu groß -- ein Retry ändert daran nichts.
                log.error("Discord lehnt den Webhook ab (HTTP %d): %s",
                          res.status, cfg.redact(res.body[:300]))
                return False

        if attempt < cfg.webhook_max_attempts and wait:
            time.sleep(wait)

    log.error("%s konnte nach %d Versuchen nicht zugestellt werden.",
              kind, cfg.webhook_max_attempts)
    return False


# ------------------------------------------------------------- Fachlogik ----

def select_new_days(cfg: Config, state: State, days: Iterable[date],
                    now: datetime) -> list[date]:
    """Alle relevanten Tage, über die noch nicht informiert wurde.

    Relevant = ab heute und (falls gesetzt) vor dem gebuchten Termin.
    Ein Tag, der schon gemeldet wurde, wird erneut gemeldet, wenn er
    zwischenzeitlich aus der API verschwunden war und die Karenzzeit
    abgelaufen ist -- sonst würde ein wieder frei gewordener Slot stumm
    bleiben."""
    today = now.date()
    cooldown = timedelta(hours=cfg.renotify_after_hours)
    new: list[date] = []
    for day in sorted(days):
        if day < today:
            continue
        if cfg.current_appointment_date and day >= cfg.current_appointment_date:
            continue
        previous = state.notified.get(day)
        if previous is None:
            new.append(day)
        elif day not in state.last_seen_days and now - previous >= cooldown:
            log.info("Tag %s war zwischenzeitlich weg und ist wieder frei.", day)
            new.append(day)
    return new


def _format_days(days: list[date], limit: int) -> str:
    shown = ", ".join(d.isoformat() for d in days[:limit])
    rest = len(days) - limit
    return f"{shown} (+{rest} weitere)" if rest > 0 else shown


def build_alert(cfg: Config, new_days: list[date], all_days: list[date]) -> str:
    earliest = new_days[0]
    lines = [
        f"📅 **Früherer Termin frei!** ({len(new_days)} neu)",
        f"Gericht: {cfg.agency_name}",
        f"Anliegen: {cfg.service_name}",
        f"Neu verfügbar: **{_format_days(new_days, cfg.max_days_in_message)}**",
    ]
    if cfg.current_appointment_date:
        delta = (cfg.current_appointment_date - earliest).days
        lines.append(
            f"Dein gebuchter Termin: {cfg.current_appointment_date.isoformat()} "
            f"({delta} Tage später)"
        )
    other = [d for d in all_days if d not in new_days]
    if other:
        lines.append(f"Sonst noch frei: {_format_days(other, cfg.max_days_in_message)}")
    lines.append(f"👉 Jetzt buchen: {cfg.booking_url}")
    return "\n".join(lines)


def build_heartbeat(cfg: Config, all_days: list[date]) -> str:
    if all_days:
        status = f"frühester freier Tag: **{all_days[0].isoformat()}**"
    else:
        status = "aktuell kein freier Tag"
    lines = [
        f"💓 Watcher läuft -- {status}",
        f"{cfg.agency_name} / {cfg.service_name}",
    ]
    if cfg.current_appointment_date:
        lines.append(
            f"Gebuchter Termin: {cfg.current_appointment_date.isoformat()} "
            f"(gemeldet wird alles davor)"
        )
    return "\n".join(lines)


@dataclass
class RunContext:
    consecutive_failures: int = 0
    outage_reported: bool = False


def maybe_heartbeat(cfg: Config, state: State, all_days: list[date],
                    now: datetime) -> None:
    if cfg.heartbeat_hours <= 0:
        return
    if (state.last_heartbeat is not None
            and now - state.last_heartbeat < timedelta(hours=cfg.heartbeat_hours)):
        return
    if send_discord(cfg, build_heartbeat(cfg, all_days), kind="Heartbeat"):
        state.last_heartbeat = now
        state.save()


def run_once(cfg: Config, state: State, ctx: RunContext) -> None:
    now = datetime.now().astimezone()

    try:
        all_days = fetch_available_days(cfg)
    except (WatcherError, urllib.error.URLError, OSError, TimeoutError) as exc:
        ctx.consecutive_failures += 1
        log.error("Abfrage fehlgeschlagen (%d in Folge): %s",
                  ctx.consecutive_failures, cfg.redact(str(exc)))
        if (ctx.consecutive_failures >= cfg.failure_alert_after
                and not ctx.outage_reported):
            minutes = ctx.consecutive_failures * cfg.interval_seconds // 60
            if send_discord(
                cfg,
                f"⚠️ **Watcher kommt nicht an die API** ({cfg.agency_name} / "
                f"{cfg.service_name})\nSeit ca. {minutes} Minuten "
                f"({ctx.consecutive_failures} Versuche): {cfg.redact(str(exc))[:200]}",
                kind="Störungsmeldung",
            ):
                ctx.outage_reported = True
        return

    if ctx.outage_reported:
        send_discord(cfg, f"✅ Watcher erreicht die API wieder "
                          f"({cfg.agency_name} / {cfg.service_name}).",
                     kind="Entwarnung")
    ctx.consecutive_failures = 0
    ctx.outage_reported = False

    state.prune(now.date())

    if all_days:
        log.info("Freie Tage: %s | frühester: %s",
                 ", ".join(d.isoformat() for d in all_days[:8]), all_days[0])
    else:
        log.info("Aktuell keine freien Termine.")

    new_days = select_new_days(cfg, state, all_days, now)
    if new_days:
        log.info("Meldepflichtige neue Tage: %s",
                 ", ".join(d.isoformat() for d in new_days))
        if send_discord(cfg, build_alert(cfg, new_days, all_days), kind="Alarm"):
            for day in new_days:
                state.notified[day] = now
            # Ein zugestellter Alarm ist selbst ein Lebenszeichen -- direkt
            # danach noch einen Heartbeat zu schicken waere nur Rauschen.
            state.last_heartbeat = now
        else:
            log.error("Alarm nicht zugestellt -- Tage bleiben ungemeldet und "
                      "werden in %ds erneut versucht.", cfg.interval_seconds)

    # Beobachtung wird immer festgehalten: sie entscheidet später, ob ein Tag
    # "verschwunden und wiedergekommen" ist. Ungemeldete Tage bleiben dadurch
    # trotzdem meldepflichtig, weil sie nicht in notified stehen.
    state.last_seen_days = set(all_days)
    state.save()

    maybe_heartbeat(cfg, state, all_days, now)


# ------------------------------------------------------------------ Main ----

def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="justiztermine.nrw.de Terminwächter")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH,
                        help="Pfad zur config.json")
    parser.add_argument("--once", action="store_true",
                        help="nur einen Durchlauf, dann beenden")
    parser.add_argument("--dry-run", action="store_true",
                        help="nichts an Discord senden und keinen State schreiben")
    return parser.parse_args(argv)


def _install_signal_handlers() -> None:
    def handler(signum, _frame):
        log.info("Signal %s empfangen -- beende.", signal.Signals(signum).name)
        sys.exit(0)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, handler)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    _install_signal_handlers()

    cfg = Config.load(args.config, dry_run=args.dry_run)
    state = State(cfg.state_file, cfg.fingerprint, read_only=cfg.dry_run)
    ctx = RunContext()

    log.info(
        "Starte Watcher für %s / %s (agency_id=%s, service_id=%s), "
        "Intervall=%ss (+bis %ss Jitter)%s",
        cfg.agency_name, cfg.service_name, cfg.agency_id, cfg.service_id,
        cfg.interval_seconds, cfg.jitter_seconds,
        " [DRY-RUN]" if cfg.dry_run else "",
    )
    if cfg.current_appointment_date:
        log.info("Gemeldet wird jeder freie Tag vor dem %s.",
                 cfg.current_appointment_date)
    else:
        log.info("Kein gebuchter Termin gesetzt -- gemeldet wird jeder freie Tag.")
    if cfg.heartbeat_hours > 0:
        log.info("Heartbeat alle %.1f Stunden.", cfg.heartbeat_hours)

    next_run = time.monotonic()
    while True:
        try:
            run_once(cfg, state, ctx)
        except Exception:  # noqa: BLE001 - die Schleife darf niemals sterben
            log.exception("Unerwarteter Fehler im Durchlauf -- Watcher läuft weiter.")

        if args.once:
            return 0

        next_run += cfg.interval_seconds
        delay = next_run - time.monotonic() + random.uniform(0, cfg.jitter_seconds)
        if delay < 1:                      # nach langer Blockade nicht aufholen
            next_run = time.monotonic()
            delay = 1
        time.sleep(delay)


if __name__ == "__main__":
    sys.exit(main())
