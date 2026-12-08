# MCP Claude Code Sitzungen

Ein MCP-Server (Port 8777) für alle Claude-Code-Rechner im eigenen Netz. Er startet headless Claude-Code-Jobs (`claude -p`) per SSH auf Linux- und Windows-VMs und überwacht sie. Er übernimmt die Abläufe der Add-ons `mcp_claude_code` (Linux) und `mcp_VisualStudioConector` (Windows).

## Werkzeuge

Pro aktivem Eintrag der Liste `sessions` entsteht eine eigene Werkzeuggruppe. Das Präfix ist der Wert `prefix`:

| Werkzeug | Zweck |
|---|---|
| `<Prefix>_StartTask` | Job starten. Parameter: `Prompt`, optional `Model`, `ResumeSessionId`, `AllowedTools`, `PermissionMode` |
| `<Prefix>_GetJobStatus` | `RUNNING`, `DONE` (mit `exit_code` und `session_id`), `STOPPED` oder `LOST` |
| `<Prefix>_GetJobLog` | stream-json-Ausgabe lesen (`TailLines`, Standard 200, 0 = alles) |
| `<Prefix>_ListJobs` | Jobs dieser Sitzung, neueste zuerst (bleibt über Neustarts erhalten) |
| `<Prefix>_StopTask` | Job abbrechen |
| `<Prefix>_CheckLogin` | Prüfen, ob Claude Code auf dem Rechner angemeldet ist |
| `<Prefix>_Login` | Claude Code auf dem Rechner anmelden: erst ohne `Code` (liefert den Anmelde-Link), dann genau einmal mit `Code` |

Es gibt keinen Ziel-Parameter. Host, Port, Benutzer, Schlüssel und Arbeitsordner stehen nur in der Konfiguration. Die Beschreibung des Eintrags steht in jeder Werkzeugbeschreibung der Gruppe.

## Konfiguration

```yaml
sessions:
  - prefix: SmartHome          # Pflicht, nur Buchstaben/Ziffern, eindeutig
    description: "Linux-VM …"  # Pflicht
    enabled: true              # Pflicht
    os: linux                  # Pflicht: linux | windows
    host: 192.168.178.113      # Pflicht
    port: 22                   # Pflicht
    user: eragon02424          # Pflicht
    workspace_path: /home/eragon02424/mcp_claude_code   # Pflicht
    claude_binary: /home/eragon02424/.npm-global/bin/claude  # Pflicht
    ide: false                 # optional, nur Windows: Claude Code mit --ide
    key_path: /config/.ssh/claude_speaker_assistant     # optional
    password: ""               # optional, nur Notlösung
    host_fingerprint: ""       # optional, SHA256:…
    login_check_minutes: 10    # optional, 1–1440
```

Neue Sitzung: Eintrag in der Liste ergänzen und das Add-on neu starten.

## Anmeldung über den Chat (`<Prefix>_Login`)

1. `<Prefix>_Login` ohne Parameter aufrufen. Das Add-on startet auf der VM `claude auth login --claudeai` in einer eigenen SSH-Sitzung mit Terminal und gibt den Anmelde-Link zurück.
2. Link öffnen, mit dem Claude-Konto anmelden, den angezeigten Code kopieren.
3. `<Prefix>_Login` mit `Code=<Code>` aufrufen. Das Add-on gibt den Code ein, schließt den Vorgang und prüft mit `claude auth status`. Bei Erfolg verschwindet die Benachrichtigung „Claude Code neu anmelden“.

Strenge Regeln:
- Nur die Reihenfolge „erst ohne Code, dann einmal mit Code“ ist erlaubt.
- Abgelehnt werden: ein zweiter Aufruf ohne Code, solange ein Vorgang offen ist; ein Code ohne offenen Vorgang; ein zweiter Code.
- Ein Code mit ungültigem Format wird nicht weitergegeben und schließt den Vorgang.
- Kommt innerhalb von 5 Minuten kein Code, wird der Vorgang abgebrochen und die SSH-Sitzung geschlossen. Damit endet auch `claude auth login` auf der VM.
- Startet das Add-on neu, ist ein offener Vorgang verloren.

## Sicherheit

- **SSH-Schlüssel:** Ist `key_path` leer, erzeugt das Add-on pro Sitzung ein ed25519-Paar unter `/data/keys/<Prefix>_ed25519`. Der öffentliche Schlüssel steht bei jedem Start im Log und wird einmal auf der VM eingetragen (Linux `~/.ssh/authorized_keys`; Windows-Administratoren `C:\ProgramData\ssh\administrators_authorized_keys`).
- **Host-Fingerabdruck:** Ist `host_fingerprint` leer, übernimmt das Add-on den Fingerabdruck beim ersten Verbinden. Es speichert ihn in `/data/host_fingerprints.json` und schreibt ihn ins Log. Danach verbindet es nur bei passendem Abdruck. Die Prüfung erfolgt vor der Anmeldung. Weicht der Abdruck ab, steht der neue Wert im Log. Zum Übernehmen den neuen Wert in `host_fingerprint` eintragen und neu starten.
- **Startprüfung:** Doppelte Präfixe (Groß/Klein egal), fehlende Pflichtfelder, ungültige Werte, fehlende Schlüsseldateien oder keine aktive Sitzung: Das Add-on startet nicht und nennt jeden Fehler im Log.
- **Unabhängige Sitzungen:** Jede Sitzung hat eine eigene SSH-Verbindung mit 15 s Verbindungs-Timeout. Ist eine VM nicht erreichbar, bleiben die anderen Sitzungen nutzbar.
- **Zugriff von außen:** Token wie bei den anderen MCP-Add-ons (`/data/mcp_token`, steht im Log), Einbindung über den Proxy.
- **Watchdog:** Der Supervisor prüft Port 8777 und startet das Add-on bei Ausfall neu.

## Ablauf je Betriebssystem

- **Linux:** Job-Verzeichnis `~/mcp_claude_code_sessions_jobs/<job_id>/`. `run.sh` läuft per `setsid -f nohup` als eigene Sitzung.
- **Windows:** Job-Verzeichnis `%USERPROFILE%\mcp_claude_code_sessions_jobs\<job_id>\`. Gestartet wird über eine geplante Aufgabe `mcpccs_<job_id>`, die sofort nach dem Start deaktiviert wird (Zweitlauf-Schutz). Aufgaben beendeter Jobs werden entfernt. Prompt und Ausgabe laufen in UTF-8.
- **LOST:** Lebt der Prozess nicht mehr und gibt es kein Ergebnis, meldet der Status `LOST`. Weiterarbeiten geht mit `ResumeSessionId`.
- **Anmeldeprüfung:** Je Sitzung läuft `claude auth status` im Abstand von `login_check_minutes`. Ist Claude Code nicht angemeldet oder endet ein Job mit Anmeldefehler, erscheint in Home Assistant eine Benachrichtigung je Sitzung (spätestens alle 6 h erneut). Nach erneuter Anmeldung verschwindet sie wieder. Hinweis: `claude auth status` prüft nur, ob Zugangsdaten vorliegen, nicht ob sie noch gültig sind. Scheitert ein Job mit Anmeldefehler, bleibt die Sitzung deshalb als nicht angemeldet markiert, bis wieder ein Job erfolgreich endet.
