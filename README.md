# Amtsgericht-Termin-Checker

Fragt die öffentliche API von justiztermine.nrw.de ab und meldet per
Discord-Webhook jeden freien Tag, der vor dem bereits gebuchten Termin liegt.
Nur Python-Standardbibliothek.

## Einrichtung

```sh
git clone https://github.com/justanotherBonobo/Amtsgericht-Termin-Checker.git ~/scripts/justiztermine-watcher
cd ~/scripts/justiztermine-watcher
cp config.example.json config.json && chmod 600 config.json
```

In `config.json` Gericht (`agency_id`), Anliegen (`service_id`), Webhook-URL und
den gebuchten Termin eintragen. Die IDs liefern
`/api/public/de/agencies` und `/api/public/de/services?agency_id=<id>`.

Test ohne Nachricht und ohne State-Änderung:

```sh
/usr/bin/python3 watch.py --once --dry-run
```

## Als systemd-User-Dienst

```sh
cp justiztermine-watcher.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now justiztermine-watcher
loginctl enable-linger "$USER"
journalctl --user -u justiztermine-watcher -f
```
