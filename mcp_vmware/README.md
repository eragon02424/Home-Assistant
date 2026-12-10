# MCP VMware

Ein MCP-Server (Port 8778), der VMs von VMware Workstation Pro auf Windows-PCs startet, herunterfährt und ihren Zustand meldet. Er spricht dafür die REST-API `vmrest` an, die bei Workstation Pro dabei ist. Die kostenlose Workstation Pro reicht, der alte Workstation Player nicht (dort fehlt vmrest).

## Werkzeuge

| Werkzeug | Zweck |
|---|---|
| `ListVms` | Alle eingetragenen VMs mit Zustand. Zeigt zusätzlich VMs, die VMware kennt, die aber nicht eingetragen sind |
| `StartVm` | VM starten (`VmName`). Darf beliebig oft aufgerufen werden: startet nur, wenn die VM aus ist; eine angehaltene VM wird fortgesetzt |
| `StopVm` | VM weich herunterfahren (`VmName`, braucht laufende VMware Tools). Darf beliebig oft aufgerufen werden. Schaltet nie hart aus |
| `GetVmStatus` | Zustand einer VM (`VmName`) |

Zustände:

| Zustand | Bedeutung |
|---|---|
| `off` | aus, angehalten (suspended) oder pausiert |
| `starting` | an, antwortet aber noch nicht auf Ping |
| `running` | an und pingbar |
| `unavailable` | PC oder vmrest nicht erreichbar (Grund im Feld `error`) |

Einen eigenen Stopp-Zustand gibt es nicht: Beim Herunterfahren bleibt die VM auf `running`, bis VMware sie als aus meldet. Läuft sie `shutdown_timeout_minutes` nach dem Herunterfahren noch, kommt eine Benachrichtigung in Home Assistant. Ebenso, wenn eine VM länger als `ready_timeout_minutes` an ist, ohne auf Ping zu antworten.

## Sensoren

Pro VM setzt das Add-on `sensor.vmware_<name>` (Zustand wie oben, Attribute `pc`, `power_state`, `ping_ok`, `error`). Die Sensoren werden alle `poll_seconds` abgefragt und nach einem Neustart von Home Assistant von selbst wieder angelegt. Sie haben keine eindeutige ID und lassen sich deshalb in der Oberfläche nicht umbenennen.

## Konfiguration

```yaml
poll_seconds: 30               # Abfrageabstand
shutdown_timeout_minutes: 5    # danach Meldung „fährt nicht herunter“
pcs:
  - name: P14_002              # frei wählbar, Buchstaben/Ziffern/_
    host: p14-002              # DNS-Name oder IP des PCs
    port: 8697                 # Port von vmrest
    user: homeassistant        # Zugang aus „vmrest -C“
    password: "…"
    https: true                # vmrest mit Zertifikat (empfohlen)
    cert_fingerprint: ""       # leer: wird beim ersten Verbinden übernommen und ins Log geschrieben
vms:
  - name: VisualStudio         # Name für die Werkzeuge und den Sensor
    description: "Windows-VM mit Visual Studio"
    pc: P14_002                # Name aus der Liste pcs
    vmx_path: 'C:\01_VM\Tia V21 Openness\Tia V21 Openness.vmx'
    ping_host: 192.168.178.111 # IP oder DNS-Name der VM selbst
    ready_timeout_minutes: 10  # optional
```

Fehler in der Konfiguration (doppelte Namen, unbekannter PC, Pfad ohne `.vmx`, ungültiger Fingerabdruck) verhindern den Start; die Gründe stehen im Log.

## Einrichtung auf dem Windows-PC (einmalig)

1. **Zugang anlegen** (als der Benutzer, unter dem die VMs laufen):
   `& "C:\Program Files (x86)\VMware\VMware Workstation\vmrest.exe" -C`
2. **Zertifikat erzeugen** (z. B. mit dem openssl aus Git für Windows) und den Fingerabdruck für `cert_fingerprint` ablesen:
   `openssl req -x509 -newkey rsa:2048 -nodes -keyout vmrest-key.pem -out vmrest-cert.pem -days 3650 -subj "/CN=vmrest"`
   `openssl x509 -in vmrest-cert.pem -noout -fingerprint -sha256`
3. **vmrest bei der Anmeldung starten** (geplante Aufgabe „Bei Anmeldung“, nur für diesen Benutzer, nicht „unabhängig von der Anmeldung“ – sonst laufen die VMs in einer unsichtbaren Sitzung):
   `vmrest.exe -i <IP des PCs> -c vmrest-cert.pem -k vmrest-key.pem`
4. **Firewall nur für Home Assistant öffnen**:
   `New-NetFirewallRule -DisplayName "vmrest von Home Assistant" -Direction Inbound -Protocol TCP -LocalPort 8697 -RemoteAddress 192.168.178.76 -Action Allow`

Wichtig: vmrest läuft nur, solange der Benutzer angemeldet ist. Nach einem Neustart ohne Anmeldung meldet das Add-on die VMs als `unavailable`.

## Sicherheit

- Von außen nur mit Token (`/data/mcp_token`, steht im Log), wie bei den anderen MCP-Add-ons über den MCP-Proxy.
- Zu vmrest per HTTPS mit festgehaltenem Zertifikat; ändert es sich, wird die Verbindung abgelehnt und der neue Fingerabdruck gemeldet.
- Der vmrest-Zugang kann alle VMs dieses Benutzers steuern, aber nichts anderes auf dem PC.
