"""
MCP VMware für Home Assistant v0.1.0

Startet und stoppt VMs von VMware Workstation Pro auf Windows-PCs über die
REST-API vmrest und meldet ihren Zustand.

Konfiguration (Add-on-Optionen):
  pcs: Liste der PCs mit vmrest (name, host, port, user, password, https,
       cert_fingerprint). Zugangsdaten stehen nur einmal pro PC.
  vms: Liste der VMs (name, description, pc, vmx_path, ping_host,
       ready_timeout_minutes). Ein PC kann beliebig viele VMs haben.

Zustände einer VM (Entscheidungen Jonathan, chat 2026-12-10):
  off       VM aus, angehalten (suspended) oder pausiert
  starting  VM an, antwortet aber noch nicht auf Ping
  running   VM an und pingbar
  Es gibt keinen eigenen Stopp-Zustand: beim Herunterfahren bleibt „running“,
  bis VMware „aus“ meldet. Ist der PC bzw. vmrest nicht erreichbar, steht der
  Sensor auf „unavailable“.

Werkzeuge: ListVms, StartVm, StopVm, GetVmStatus. StartVm und StopVm dürfen
beliebig oft aufgerufen werden und lösen nur dann etwas aus, wenn nötig.
StopVm fährt weich herunter (VMware Tools). Hängt das Herunterfahren länger
als shutdown_timeout_minutes, kommt nur eine Meldung, die VM wird nicht hart
ausgeschaltet.

Sensoren: Pro VM sensor.vmware_<name> über die Home-Assistant-API, alle
poll_seconds neu gesetzt (übersteht so auch einen Neustart von Home Assistant).

Sicherheit zu vmrest: HTTPS mit festgehaltenem Zertifikat. Ist
cert_fingerprint leer, wird das Zertifikat beim ersten Verbinden übernommen,
unter /data/certs/ gespeichert und sein Fingerabdruck ins Log geschrieben.
Danach wird nur mit genau diesem Zertifikat verbunden.
"""
import asyncio
import functools
import hashlib
import json
import logging
import os
import re
import ssl
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import httpx
import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

Version = "0.1.0"
ListenPort = int(os.environ.get("LISTEN_PORT", "8778"))
ServerName = "MCP VMware"

DataDir = Path(os.environ.get("DATA_DIR", "/data"))
OptionsFile = DataDir / "options.json"
CertDir = DataDir / "certs"

Token = os.environ.get("MCP_TOKEN", "")
SupervisorToken = os.environ.get("SUPERVISOR_TOKEN", "")
SupervisorUrl = os.environ.get("SUPERVISOR_URL", "http://supervisor").rstrip("/")

ContentType = "application/vnd.vmware.vmw.rest-v1+json"
RequestTimeoutSeconds = 15      # normale Abfragen an vmrest
PowerTimeoutSeconds = 120       # Ein-/Ausschaltbefehle können dauern
PingTimeoutSeconds = 2
DefaultReadyTimeoutMinutes = 10
LibraryCacheSeconds = 300       # so lange gilt die Zuordnung Pfad -> VM-ID
NamePattern = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
HostPattern = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]*$")
FingerprintPattern = re.compile(r"^([0-9A-Fa-f]{2}:?){31}[0-9A-Fa-f]{2}$")

# ── Logging ──────────────────────────────────────────────────────────────────

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
Log = logging.getLogger("mcp_vmware")
for NoisyLogger in ("uvicorn.access", "uvicorn.error", "httpx", "mcp", "mcp.server"):
    logging.getLogger(NoisyLogger).setLevel(logging.WARNING)


def Now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def NormalizePath(Path_: str) -> str:
    # Windows-Pfade ohne Rücksicht auf Groß/Klein und Schrägstrich-Art vergleichen
    return Path_.strip().strip('"').replace("/", "\\").lower()


def NormalizeFingerprint(Value: str) -> str:
    Hex = Value.replace(":", "").strip().upper()
    return ":".join(Hex[I:I + 2] for I in range(0, len(Hex), 2))


# ── Konfiguration ────────────────────────────────────────────────────────────

@dataclass
class PcConfig:
    Name: str
    Host: str
    Port: int
    User: str
    Password: str
    Https: bool
    CertFingerprint: str = ""


@dataclass
class VmConfig:
    Name: str
    Description: str
    Pc: str
    VmxPath: str
    PingHost: str
    ReadyTimeoutMinutes: int


@dataclass
class AppConfig:
    PollSeconds: int
    ShutdownTimeoutMinutes: int
    Pcs: dict = field(default_factory=dict)
    Vms: dict = field(default_factory=dict)


def ValidateOptions(Raw: dict) -> tuple[AppConfig | None, list[str], list[str]]:
    Errors: list[str] = []
    Warnings: list[str] = []
    try:
        Config = AppConfig(PollSeconds=int(Raw.get("poll_seconds", 30)),
                           ShutdownTimeoutMinutes=int(Raw.get("shutdown_timeout_minutes", 5)))
    except (TypeError, ValueError):
        return None, ["poll_seconds bzw. shutdown_timeout_minutes ist keine Zahl"], []
    if not 10 <= Config.PollSeconds <= 3600:
        Errors.append("poll_seconds muss zwischen 10 und 3600 liegen")
    if not 1 <= Config.ShutdownTimeoutMinutes <= 120:
        Errors.append("shutdown_timeout_minutes muss zwischen 1 und 120 liegen")

    for Index, Entry in enumerate(Raw.get("pcs") or [], start=1):
        Where = f"PC-Eintrag {Index}"
        Name = str(Entry.get("name") or "").strip()
        if not NamePattern.match(Name):
            Errors.append(f"{Where}: name '{Name}' ungültig (Buchstabe am Anfang, dann Buchstaben, Ziffern, _)")
            continue
        Where = f"PC '{Name}'"
        if Name.lower() in (K.lower() for K in Config.Pcs):
            Errors.append(f"{Where}: name ist doppelt (auch nur Groß/Klein verschieden)")
            continue
        Host = str(Entry.get("host") or "").strip()
        if not HostPattern.match(Host):
            Errors.append(f"{Where}: host '{Host}' ungültig (DNS-Name oder IP-Adresse)")
        User = str(Entry.get("user") or "").strip()
        Password = str(Entry.get("password") or "")
        if not User or not Password:
            Errors.append(f"{Where}: user und password sind Pflicht (Zugang aus 'vmrest -C')")
        Fingerprint = str(Entry.get("cert_fingerprint") or "").strip()
        if Fingerprint and not FingerprintPattern.match(Fingerprint):
            Errors.append(f"{Where}: cert_fingerprint muss ein SHA-256-Fingerabdruck sein (64 Hex-Zeichen, Doppelpunkte erlaubt)")
        Https = bool(Entry.get("https", True))
        if not Https:
            Warnings.append(f"{Where}: https ist aus – Benutzername und Passwort gehen unverschlüsselt durchs Netz")
        try:
            Port = int(Entry.get("port") or 8697)
        except (TypeError, ValueError):
            Errors.append(f"{Where}: port ist keine Zahl")
            continue
        Config.Pcs[Name] = PcConfig(Name, Host, Port, User, Password, Https,
                                    NormalizeFingerprint(Fingerprint) if Fingerprint else "")

    PcLookup = {K.lower(): K for K in Config.Pcs}
    for Index, Entry in enumerate(Raw.get("vms") or [], start=1):
        Where = f"VM-Eintrag {Index}"
        Name = str(Entry.get("name") or "").strip()
        if not NamePattern.match(Name):
            Errors.append(f"{Where}: name '{Name}' ungültig (Buchstabe am Anfang, dann Buchstaben, Ziffern, _)")
            continue
        Where = f"VM '{Name}'"
        if Name.lower() in (K.lower() for K in Config.Vms):
            Errors.append(f"{Where}: name ist doppelt (auch nur Groß/Klein verschieden)")
            continue
        PcName = PcLookup.get(str(Entry.get("pc") or "").strip().lower())
        if not PcName:
            Errors.append(f"{Where}: pc '{Entry.get('pc')}' steht nicht in der Liste pcs")
        VmxPath = str(Entry.get("vmx_path") or "").strip().strip('"')
        if not VmxPath.lower().endswith(".vmx"):
            Errors.append(f"{Where}: vmx_path muss auf die .vmx-Datei zeigen (z. B. C:\\01_VM\\Name\\Name.vmx)")
        PingHost = str(Entry.get("ping_host") or "").strip()
        if not HostPattern.match(PingHost):
            Errors.append(f"{Where}: ping_host '{PingHost}' ungültig (DNS-Name oder IP-Adresse der VM)")
        try:
            ReadyTimeout = int(Entry.get("ready_timeout_minutes") or DefaultReadyTimeoutMinutes)
        except (TypeError, ValueError):
            Errors.append(f"{Where}: ready_timeout_minutes ist keine Zahl")
            continue
        Config.Vms[Name] = VmConfig(Name, str(Entry.get("description") or "").strip(), PcName or "",
                                    VmxPath, PingHost, ReadyTimeout)

    if not Config.Vms:
        Warnings.append("Keine VMs eingetragen – das Add-on läuft, hat aber nichts zu steuern.")
    Unused = set(Config.Pcs) - {V.Pc for V in Config.Vms.values()}
    for PcName in sorted(Unused):
        Warnings.append(f"PC '{PcName}' wird von keiner VM verwendet")
    return (None if Errors else Config), Errors, Warnings


# ── Zertifikat festhalten ────────────────────────────────────────────────────

class CertificateMismatch(Exception):
    pass


async def FetchPeerCertificate(Host: str, Port: int) -> bytes:
    """Liest das Zertifikat der Gegenstelle ohne Prüfung (nur zum Festhalten bzw. Melden)."""
    Context = ssl.create_default_context()
    Context.check_hostname = False
    Context.verify_mode = ssl.CERT_NONE
    Reader, Writer = await asyncio.wait_for(asyncio.open_connection(Host, Port, ssl=Context), RequestTimeoutSeconds)
    try:
        return Writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
    finally:
        Writer.close()


def FingerprintOf(Der: bytes) -> str:
    return NormalizeFingerprint(hashlib.sha256(Der).hexdigest())


class PinnedCertificate:
    """Hält das Zertifikat eines PCs fest; Verbindungen prüfen danach gegen genau dieses Zertifikat."""

    def __init__(self, Pc: PcConfig):
        self.Pc = Pc
        self.File = CertDir / f"{Pc.Name.lower()}.der"
        self.Context: ssl.SSLContext | None = None
        self.Lock = asyncio.Lock()  # gleichzeitige Erstzugriffe übernehmen das Zertifikat nur einmal

    def BuildContext(self, Der: bytes) -> ssl.SSLContext:
        Context = ssl.create_default_context(cadata=ssl.DER_cert_to_PEM_cert(Der))
        # Hostname wird nicht geprüft: das festgehaltene Zertifikat selbst ist der Vertrauensanker.
        Context.check_hostname = False
        Context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        return Context

    async def GetContext(self) -> ssl.SSLContext:
        if self.Context:
            return self.Context
        async with self.Lock:
            if not self.Context:
                self.Context = await self.LoadOrPin()
        return self.Context

    async def LoadOrPin(self) -> ssl.SSLContext:
        Der = self.File.read_bytes() if self.File.exists() else None
        if Der and self.Pc.CertFingerprint and FingerprintOf(Der) != self.Pc.CertFingerprint:
            # In der Konfiguration wurde ein neuer Fingerabdruck eingetragen: gespeicherten verwerfen
            Der = None
        if Der is None:
            Der = await FetchPeerCertificate(self.Pc.Host, self.Pc.Port)
            Fingerprint = FingerprintOf(Der)
            if self.Pc.CertFingerprint and Fingerprint != self.Pc.CertFingerprint:
                raise CertificateMismatch(
                    f"Zertifikat von PC '{self.Pc.Name}' passt nicht zu cert_fingerprint. "
                    f"Erwartet {self.Pc.CertFingerprint}, erhalten {Fingerprint}.")
            CertDir.mkdir(parents=True, exist_ok=True)
            self.File.write_bytes(Der)
            Log.info("[%s] Zertifikat festgehalten, Fingerabdruck %s", self.Pc.Name, Fingerprint)
        return self.BuildContext(Der)

    async def DescribeMismatch(self) -> str:
        """Nach einem fehlgeschlagenen Handshake: neues Zertifikat lesen und Unterschied melden."""
        Expected = FingerprintOf(self.File.read_bytes()) if self.File.exists() else self.Pc.CertFingerprint
        try:
            Actual = FingerprintOf(await FetchPeerCertificate(self.Pc.Host, self.Pc.Port))
        except Exception as Error:
            return f"Zertifikat von PC '{self.Pc.Name}' nicht lesbar: {Error}"
        if Actual == Expected:
            return ""
        return (f"Zertifikat von PC '{self.Pc.Name}' hat sich geändert – Verbindung abgelehnt. "
                f"Erwartet {Expected}, erhalten {Actual}. Ist der Wechsel gewollt (neues Zertifikat für vmrest), "
                f"den neuen Wert in cert_fingerprint eintragen und das Add-on neu starten.")


# ── vmrest-Zugriff je PC ─────────────────────────────────────────────────────

class VmrestError(Exception):
    pass


class PcClient:
    def __init__(self, Pc: PcConfig):
        self.Pc = Pc
        self.Pin = PinnedCertificate(Pc) if Pc.Https else None
        self.Library: dict[str, str] = {}   # normalisierter Pfad -> VM-ID
        self.LibraryPaths: dict[str, str] = {}  # normalisierter Pfad -> Pfad wie von vmrest geliefert
        self.LibraryAt = 0.0

    @property
    def BaseUrl(self) -> str:
        return f"{'https' if self.Pc.Https else 'http'}://{self.Pc.Host}:{self.Pc.Port}/api"

    async def Request(self, Method: str, Path_: str, Body: str | None = None, Timeout: float = RequestTimeoutSeconds):
        Verify: ssl.SSLContext | bool = False
        try:
            if self.Pin:
                Verify = await self.Pin.GetContext()
            Headers = {"Accept": ContentType}
            if Body is not None:
                Headers["Content-Type"] = ContentType
            async with httpx.AsyncClient(verify=Verify, timeout=Timeout,
                                         auth=(self.Pc.User, self.Pc.Password)) as Client:
                Resp = await Client.request(Method, self.BaseUrl + Path_, headers=Headers, content=Body)
        except CertificateMismatch as Error:
            raise VmrestError(str(Error)) from Error
        except ssl.SSLError as Error:
            Detail = await self.Pin.DescribeMismatch() if self.Pin else ""
            raise VmrestError(Detail or f"TLS-Fehler zu PC '{self.Pc.Name}': {Error}") from Error
        except httpx.ConnectError as Error:
            if self.Pin and isinstance(Error.__cause__, ssl.SSLError) or "CERTIFICATE_VERIFY_FAILED" in str(Error):
                Detail = await self.Pin.DescribeMismatch() if self.Pin else ""
                if Detail:
                    raise VmrestError(Detail) from Error
            raise VmrestError(
                f"PC '{self.Pc.Name}' ({self.Pc.Host}:{self.Pc.Port}) nicht erreichbar – PC aus, vmrest läuft nicht "
                f"(Benutzer nach Neustart nicht angemeldet?) oder Firewall. Detail: {Error}") from Error
        except (httpx.TimeoutException, asyncio.TimeoutError) as Error:
            raise VmrestError(f"PC '{self.Pc.Name}': vmrest antwortet nicht innerhalb von {Timeout:.0f} s") from Error
        except (OSError, httpx.HTTPError) as Error:
            raise VmrestError(
                f"PC '{self.Pc.Name}' ({self.Pc.Host}:{self.Pc.Port}) nicht erreichbar – PC aus, vmrest läuft nicht "
                f"(Benutzer nach Neustart nicht angemeldet?) oder Firewall. Detail: {Error}") from Error

        if Resp.status_code == 401:
            raise VmrestError(f"Zugangsdaten für PC '{self.Pc.Name}' falsch (vmrest meldet 401). "
                              f"user/password müssen zu 'vmrest -C' passen.")
        try:
            Data = Resp.json() if Resp.content else None
        except ValueError:
            Data = None
        if Resp.status_code >= 300:
            Message = Data.get("Message") or Data.get("message") if isinstance(Data, dict) else None
            raise VmrestError(f"vmrest auf PC '{self.Pc.Name}' meldet HTTP {Resp.status_code}: "
                              f"{Message or Resp.text[:300] or 'ohne Text'}")
        if Data is None and Resp.content:
            raise VmrestError(f"vmrest auf PC '{self.Pc.Name}' lieferte keine lesbare Antwort: {Resp.text[:200]}")
        return Data

    async def LoadLibrary(self, Force: bool = False) -> dict[str, str]:
        if not Force and self.Library and time.time() - self.LibraryAt < LibraryCacheSeconds:
            return self.Library
        Data = await self.Request("GET", "/vms")
        if not isinstance(Data, list) or not all(isinstance(E, dict) and "id" in E and "path" in E for E in Data):
            raise VmrestError(f"vmrest auf PC '{self.Pc.Name}': unerwartetes Format der VM-Liste: {str(Data)[:200]}")
        self.Library = {NormalizePath(E["path"]): str(E["id"]) for E in Data}
        self.LibraryPaths = {NormalizePath(E["path"]): str(E["path"]) for E in Data}
        self.LibraryAt = time.time()
        return self.Library

    async def VmId(self, VmxPath: str) -> str:
        Key = NormalizePath(VmxPath)
        Library = await self.LoadLibrary()
        if Key not in Library:
            Library = await self.LoadLibrary(Force=True)
        if Key not in Library:
            raise VmrestError(
                f"VMware auf PC '{self.Pc.Name}' kennt die VM '{VmxPath}' nicht. Pfad prüfen oder die VM einmal in "
                f"Workstation öffnen (Datei → Öffnen), damit sie in der Bibliothek steht.")
        return Library[Key]

    async def PowerState(self, VmxPath: str) -> str:
        Data = await self.Request("GET", f"/vms/{await self.VmId(VmxPath)}/power")
        State = Data.get("power_state") if isinstance(Data, dict) else None
        if not isinstance(State, str):
            raise VmrestError(f"vmrest auf PC '{self.Pc.Name}': unerwartete Antwort zum Einschaltzustand: {str(Data)[:200]}")
        return State

    async def SetPower(self, VmxPath: str, Operation: str) -> str:
        Data = await self.Request("PUT", f"/vms/{await self.VmId(VmxPath)}/power", Body=Operation, Timeout=PowerTimeoutSeconds)
        return Data.get("power_state", "") if isinstance(Data, dict) else ""


# ── Ping ─────────────────────────────────────────────────────────────────────

async def Ping(Host: str) -> bool:
    try:
        Process = await asyncio.create_subprocess_exec(
            "ping", "-c", "1", "-W", str(PingTimeoutSeconds), Host,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _, Err = await asyncio.wait_for(Process.communicate(), PingTimeoutSeconds + 3)
        if Process.returncode not in (0, 1) and Err:
            Log.warning("Ping %s: %s", Host, Err.decode(errors="replace").strip()[:200])
        return Process.returncode == 0
    except Exception as Error:
        Log.warning("Ping %s nicht ausführbar: %s", Host, Error)
        return False


# ── Zustand je VM ────────────────────────────────────────────────────────────

class VmRuntime:
    def __init__(self, Vm: VmConfig, Client: PcClient, App: "VmwareApp"):
        self.Vm = Vm
        self.Client = Client
        self.App = App
        self.Lock = asyncio.Lock()
        self.Status = "unknown"
        self.PowerState = ""
        self.PingOk = False
        self.Error = ""
        self.CheckedAt = ""
        self.OnSince = 0.0              # seit wann an, ohne pingbar zu sein
        self.ShutdownRequestedAt = 0.0
        self.ReadyNotified = False
        self.ShutdownNotified = False
        self.LastSensor: tuple | None = None

    @property
    def EntityId(self) -> str:
        return f"sensor.vmware_{self.Vm.Name.lower()}"

    async def Refresh(self) -> None:
        """Liest den Zustand aus vmrest und per Ping und leitet daraus off/starting/running ab."""
        try:
            Power = await self.Client.PowerState(self.Vm.VmxPath)
        except VmrestError as Error:
            self.Status, self.PowerState, self.PingOk, self.Error = "unavailable", "", False, str(Error)
            self.CheckedAt = Now()
            return
        self.PowerState, self.Error, self.CheckedAt = Power, "", Now()
        if Power != "poweredOn":
            # aus, angehalten (suspended) oder pausiert zählen als „off“
            self.Status, self.PingOk = "off", False
            self.OnSince = 0.0
            self.ShutdownRequestedAt = 0.0
            self.ReadyNotified = self.ShutdownNotified = False
            await self.App.Dismiss(self, "ready")
            await self.App.Dismiss(self, "shutdown")
            return
        self.PingOk = await Ping(self.Vm.PingHost)
        if self.PingOk:
            self.Status, self.OnSince = "running", 0.0
            if self.ReadyNotified:
                self.ReadyNotified = False
                await self.App.Dismiss(self, "ready")
        else:
            self.Status = "starting"
            self.OnSince = self.OnSince or time.time()

    async def CheckTimeouts(self) -> None:
        if self.Status == "starting" and self.OnSince and not self.ReadyNotified:
            if time.time() - self.OnSince > self.Vm.ReadyTimeoutMinutes * 60:
                self.ReadyNotified = True
                await self.App.Notify(self, "ready",
                    f"VM {self.Vm.Name} startet nicht fertig",
                    f"Die VM {self.Vm.Name} ist seit über {self.Vm.ReadyTimeoutMinutes} min an, antwortet aber nicht auf "
                    f"Ping an {self.Vm.PingHost}. Hängt der Start, oder blockt die Firewall der VM den Ping?")
        if self.ShutdownRequestedAt and self.PowerState == "poweredOn" and not self.ShutdownNotified:
            if time.time() - self.ShutdownRequestedAt > self.App.Config.ShutdownTimeoutMinutes * 60:
                self.ShutdownNotified = True
                await self.App.Notify(self, "shutdown",
                    f"VM {self.Vm.Name} fährt nicht herunter",
                    f"Die VM {self.Vm.Name} läuft {self.App.Config.ShutdownTimeoutMinutes} min nach dem Herunterfahren noch. "
                    f"Vermutlich wartet ein Programm auf eine Eingabe (z. B. „Änderungen speichern?“). "
                    f"Die VM wird nicht hart ausgeschaltet.")

    def Snapshot(self) -> dict:
        Result = {
            "name": self.Vm.Name,
            "description": self.Vm.Description,
            "pc": self.Vm.Pc,
            "status": self.Status,
            "power_state": self.PowerState or None,
            "ping_ok": self.PingOk,
            "checked_at": self.CheckedAt,
            "sensor": self.EntityId,
        }
        if self.Error:
            Result["error"] = self.Error
        if self.Status == "starting" and self.OnSince:
            Result["starting_for_seconds"] = int(time.time() - self.OnSince)
        if self.ShutdownRequestedAt and self.PowerState == "poweredOn":
            Result["shutdown_requested_seconds_ago"] = int(time.time() - self.ShutdownRequestedAt)
            Result["shutdown_hanging"] = self.ShutdownNotified
        return Result

    async def Start(self) -> dict:
        async with self.Lock:
            await self.Refresh()
            if self.Status == "unavailable":
                raise ToolError(self.Error)
            if self.PowerState == "poweredOn":
                Result = self.Snapshot()
                Result["action"] = "none (already on)"
                return Result
            Operation = "unpause" if self.PowerState == "paused" else "on"
            Log.info("[%s] Start (%s, vorher %s)", self.Vm.Name, Operation, self.PowerState)
            try:
                await self.Client.SetPower(self.Vm.VmxPath, Operation)
            except VmrestError as Error:
                await self.Refresh()
                await self.App.PublishSensor(self)
                raise ToolError(f"Start der VM {self.Vm.Name} fehlgeschlagen: {Error}") from Error
            self.ShutdownRequestedAt = 0.0
            await self.Refresh()
            await self.App.PublishSensor(self)
            Result = self.Snapshot()
            Result["action"] = f"power {Operation} sent"
            return Result

    async def Stop(self) -> dict:
        async with self.Lock:
            await self.Refresh()
            if self.Status == "unavailable":
                raise ToolError(self.Error)
            if self.PowerState != "poweredOn":
                Result = self.Snapshot()
                Result["action"] = "none (already off)"
                return Result
            if self.ShutdownRequestedAt and time.time() - self.ShutdownRequestedAt < 60:
                Result = self.Snapshot()
                Result["action"] = "none (shutdown already requested, still running)"
                return Result
            Log.info("[%s] Herunterfahren angefordert", self.Vm.Name)
            try:
                await self.Client.SetPower(self.Vm.VmxPath, "shutdown")
            except VmrestError as Error:
                raise ToolError(
                    f"Herunterfahren der VM {self.Vm.Name} fehlgeschlagen: {Error}. Weiches Herunterfahren braucht "
                    f"laufende VMware Tools in der VM. Hart ausschalten nur von Hand im Workstation-Fenster.") from Error
            if not self.ShutdownRequestedAt:
                self.ShutdownRequestedAt = time.time()
            self.ShutdownNotified = False
            await self.Refresh()
            await self.App.PublishSensor(self)
            Result = self.Snapshot()
            Result["action"] = "shutdown sent"
            return Result


# ── Anwendung ────────────────────────────────────────────────────────────────

class VmwareApp:
    def __init__(self, Config: AppConfig):
        self.Config = Config
        self.Clients = {Name: PcClient(Pc) for Name, Pc in Config.Pcs.items()}
        self.Vms = {Name: VmRuntime(Vm, self.Clients[Vm.Pc], self) for Name, Vm in Config.Vms.items()}
        self.ActiveNotifications: set[str] = set()

    def Find(self, VmName: str) -> VmRuntime:
        for Name, Runtime in self.Vms.items():
            if Name.lower() == (VmName or "").strip().lower():
                return Runtime
        raise ToolError(f"Unbekannte VM '{VmName}'. Eingetragen sind: {', '.join(self.Vms) or 'keine'}.")

    async def CallHa(self, Method: str, Path_: str, Payload: dict) -> bool:
        if not SupervisorToken:
            return False
        try:
            async with httpx.AsyncClient(timeout=15) as Client:
                Resp = await Client.request(Method, f"{SupervisorUrl}/core/api{Path_}",
                                            headers={"Authorization": f"Bearer {SupervisorToken}"}, json=Payload)
            if Resp.status_code >= 300:
                Log.warning("Home Assistant %s %s: HTTP %s %s", Method, Path_, Resp.status_code, Resp.text[:200])
                return False
            return True
        except Exception as Error:
            Log.warning("Home Assistant %s %s nicht erreichbar: %s", Method, Path_, Error)
            return False

    async def Notify(self, Runtime: VmRuntime, Kind: str, Title: str, Message: str) -> None:
        NotificationId = f"mcp_vmware_{Runtime.Vm.Name.lower()}_{Kind}"
        Log.warning("[%s] %s", Runtime.Vm.Name, Message)
        if await self.CallHa("POST", "/services/persistent_notification/create",
                             {"notification_id": NotificationId, "title": Title, "message": Message}):
            self.ActiveNotifications.add(NotificationId)

    async def Dismiss(self, Runtime: VmRuntime, Kind: str) -> None:
        NotificationId = f"mcp_vmware_{Runtime.Vm.Name.lower()}_{Kind}"
        if NotificationId in self.ActiveNotifications:
            if await self.CallHa("POST", "/services/persistent_notification/dismiss", {"notification_id": NotificationId}):
                self.ActiveNotifications.discard(NotificationId)

    async def PublishSensor(self, Runtime: VmRuntime, Force: bool = False) -> None:
        Attributes = {
            "friendly_name": f"VMware {Runtime.Vm.Name}",
            "icon": {"running": "mdi:server", "starting": "mdi:server-network", "off": "mdi:server-off"}
                    .get(Runtime.Status, "mdi:server-remove"),
            "pc": Runtime.Vm.Pc,
            "power_state": Runtime.PowerState or None,
            "ping_ok": Runtime.PingOk,
            "error": Runtime.Error or None,
        }
        Key = (Runtime.Status, tuple(sorted((K, str(V)) for K, V in Attributes.items())))
        if not Force and Key == Runtime.LastSensor:
            return
        if await self.CallHa("POST", f"/states/{Runtime.EntityId}", {"state": Runtime.Status, "attributes": Attributes}):
            Runtime.LastSensor = Key

    async def PollOnce(self, Force: bool) -> None:
        async def One(Runtime: VmRuntime):
            if Runtime.Lock.locked():
                return  # Start/Stopp läuft gerade und aktualisiert selbst
            await Runtime.Refresh()
            await Runtime.CheckTimeouts()
            await self.PublishSensor(Runtime, Force=Force)
        await asyncio.gather(*(One(R) for R in self.Vms.values()), return_exceptions=False)

    async def PollLoop(self) -> None:
        Round = 0
        while True:
            try:
                # Alle 10 Runden den Sensor auch ohne Änderung neu setzen (z. B. nach HA-Neustart)
                await self.PollOnce(Force=(Round % 10 == 0))
            except Exception as Error:
                Log.exception("Abfrage fehlgeschlagen: %s", Error)
            Round += 1
            await asyncio.sleep(self.Config.PollSeconds)


def VisibleErrors(Function):
    @functools.wraps(Function)
    async def Wrapper(*Args, **Kwargs):
        try:
            return await Function(*Args, **Kwargs)
        except (ToolError, MCPError):
            raise
        except Exception as Error:
            raise ToolError(str(Error) or type(Error).__name__) from Error
    return Wrapper


def RegisterTools(Server: MCPServer, App: VmwareApp) -> None:
    VmList = "; ".join(f"{V.Name} ({V.Description or 'ohne Beschreibung'}, PC {V.Pc})" for V in App.Config.Vms.values())

    async def ListVms() -> dict:
        Runtimes = list(App.Vms.values())
        await asyncio.gather(*(R.Refresh() for R in Runtimes if not R.Lock.locked()))
        Unconfigured: dict[str, list[str]] = {}
        LibraryErrors: dict[str, str] = {}
        for Name, Client in App.Clients.items():
            try:
                Library = await Client.LoadLibrary(Force=True)
            except VmrestError as Error:
                LibraryErrors[Name] = str(Error)
                continue
            Known = {NormalizePath(V.VmxPath) for V in App.Config.Vms.values() if V.Pc == Name}
            Extra = sorted(Client.LibraryPaths.get(P, P) for P in Library if P not in Known)
            if Extra:
                Unconfigured[Name] = Extra
        Result: dict = {"success": True, "vms": [R.Snapshot() for R in Runtimes]}
        if Unconfigured:
            Result["not_configured_in_vmware_library"] = Unconfigured
        if LibraryErrors:
            Result["library_errors"] = LibraryErrors
        return Result

    async def StartVm(VmName: str) -> dict:
        return {"success": True, **(await App.Find(VmName).Start())}

    async def StopVm(VmName: str) -> dict:
        return {"success": True, **(await App.Find(VmName).Stop())}

    async def GetVmStatus(VmName: str) -> dict:
        Runtime = App.Find(VmName)
        if not Runtime.Lock.locked():
            await Runtime.Refresh()
            await App.PublishSensor(Runtime)
        return {"success": Runtime.Status != "unavailable", **Runtime.Snapshot()}

    States = ("status is 'off' (powered off, suspended or paused), 'starting' (powered on but not yet answering ping), "
              "'running' (powered on and answering ping) or 'unavailable' (PC or vmrest not reachable, see error).")
    Definitions = [
        (ListVms, f"List all configured VMware VMs with their current state. {States} "
                  f"Configured VMs: {VmList or 'none'}."),
        (StartVm, "Start a VM by VmName (see ListVms). Safe to call repeatedly: only powers on (or resumes a suspended/paused VM) "
                  "if it is off; otherwise just reports the state. After starting, call GetVmStatus until status is 'running'. "
                  + States),
        (StopVm, "Shut a VM down gracefully (guest OS shutdown via VMware Tools) by VmName. Safe to call repeatedly. "
                 "The status stays 'running' until VMware reports the VM off. Never forces power off; if the shutdown hangs "
                 "longer than the configured timeout, shutdown_hanging=true and Home Assistant shows a notification. " + States),
        (GetVmStatus, "Current state of one VM by VmName. " + States),
    ]
    for Function, Description in Definitions:
        Server.add_tool(VisibleErrors(Function), name=Function.__name__, description=Description)


class TokenAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if not Token:
            return await call_next(request)
        AuthHeader = request.headers.get("Authorization", "")
        TokenParam = request.query_params.get("token", "")
        if AuthHeader == f"Bearer {Token}" or TokenParam == Token:
            return await call_next(request)
        Log.warning("Unauthorized request from %s", request.client)
        return Response("Unauthorized", status_code=401)


def LoadAndValidate() -> AppConfig | None:
    try:
        Raw = json.loads(OptionsFile.read_text())
    except Exception as Error:
        Log.error("Konfiguration %s nicht lesbar: %s", OptionsFile, Error)
        return None
    Config, Errors, Warnings = ValidateOptions(Raw)
    for Warning_ in Warnings:
        Log.warning(Warning_)
    if Errors:
        Log.error("Konfiguration fehlerhaft – das Add-on startet NICHT. Bitte in der Konfiguration korrigieren:")
        for Error in Errors:
            Log.error("  - %s", Error)
        return None
    return Config


async def Main(Config: AppConfig) -> None:
    App = VmwareApp(Config)
    Server = MCPServer(
        version=Version,
        name=ServerName,
        instructions=(
            "Starts, stops and monitors VMware Workstation VMs on the owner's Windows PCs (via vmrest). "
            "Use ListVms first to see the configured VM names, then StartVm / StopVm / GetVmStatus with VmName. "
            "After StartVm poll GetVmStatus (every ~15 s) until status is 'running'."
        ),
    )
    RegisterTools(Server, App)
    for Pc in Config.Pcs.values():
        Log.info("PC %s: %s://%s:%s, Benutzer %s, Zertifikat %s", Pc.Name, "https" if Pc.Https else "http",
                 Pc.Host, Pc.Port, Pc.User, Pc.CertFingerprint or ("wird beim ersten Verbinden übernommen" if Pc.Https else "–"))
    for Vm in Config.Vms.values():
        Log.info("VM %s auf PC %s: %s, Ping %s, Sensor sensor.vmware_%s", Vm.Name, Vm.Pc, Vm.VmxPath, Vm.PingHost, Vm.Name.lower())

    AppAsgi = Server.streamable_http_app(
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False), host="0.0.0.0")
    AppAsgi.add_middleware(TokenAuthMiddleware)
    Log.info("%s v%s auf Port %s, Token-Prüfung %s, Abfrage alle %s s", ServerName, Version, ListenPort,
             "an" if Token else "aus", Config.PollSeconds)
    PollTask = asyncio.create_task(App.PollLoop())
    try:
        await uvicorn.Server(uvicorn.Config(AppAsgi, host="0.0.0.0", port=ListenPort, log_level="warning")).serve()
    finally:
        PollTask.cancel()


if __name__ == "__main__":
    LoadedConfig = LoadAndValidate()
    if LoadedConfig is None:
        sys.exit(1)
    try:
        asyncio.run(Main(LoadedConfig))
    except Exception as FatalError:
        Log.error("Start fehlgeschlagen: %s", FatalError)
        sys.exit(1)
