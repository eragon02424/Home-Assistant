"""
MCP Claude Code Sitzungen für Home Assistant v0.2.4

Ein MCP-Server für alle Claude-Code-Rechner im eigenen Netz. Ersetzt auf
Dauer die Add-ons mcp_claude_code (Linux-VM) und mcp_VisualStudioConector
(Windows-VM) und übernimmt deren Abläufe.

Konfiguration: Liste „sessions“ in den Add-on-Optionen. Pro aktivem Eintrag
entsteht eine fest verdrahtete Werkzeuggruppe mit dem Präfix des Eintrags:
  <Prefix>_StartTask, <Prefix>_GetJobStatus, <Prefix>_GetJobLog,
  <Prefix>_ListJobs, <Prefix>_StopTask, <Prefix>_CheckLogin, <Prefix>_Login
Es gibt bewusst keinen Ziel-Parameter und keine Auswahl-Liste: Host, Port,
Benutzer, Schlüssel und Arbeitsordner stehen nur in der Konfiguration.

Ablauf pro Job (je nach Betriebssystem):
  Linux (aus mcp_claude_code):
    Job-Verzeichnis ~/mcp_claude_code_sessions_jobs/<job_id>/ mit prompt.txt,
    run.sh und status.txt (per SFTP). run.sh läuft per setsid/nohup als eigene
    Sitzung und übersteht das Ende der SSH-Verbindung.
  Windows (aus mcp_VisualStudioConector):
    Job-Verzeichnis %USERPROFILE%\\mcp_claude_code_sessions_jobs\\<job_id>\\
    mit prompt.txt, run.ps1, launcher.cmd und launch.ps1. launch.ps1 legt eine
    geplante Windows-Aufgabe an, startet sie und deaktiviert sie sofort wieder
    (Zweitlauf-Schutz: /SC ONCE braucht eine Startzeit, sonst liefe der Job
    um 23:59 ein zweites Mal). Aufgaben beendeter Jobs werden entfernt.
  Für beide:
    status.txt enthält RUNNING, DONE:<exit_code> oder STOPPED. Ist der
    Prozess ohne Abschluss verschwunden (z. B. VM-Neustart), meldet
    GetJobStatus LOST statt ewig RUNNING. Die Session-ID für das Fortsetzen
    wird aus output.jsonl (stream-json) gelesen.

Anmeldeüberwachung: Je Sitzung wird regelmäßig `claude auth status` abgefragt.
Ist Claude Code nicht angemeldet (oder endet ein Job mit Anmeldefehler),
erscheint in Home Assistant eine Benachrichtigung je Sitzung.

Sicherheit zu den VMs:
  - Nur SSH-Schlüssel. Ist key_path leer, erzeugt das Add-on pro Sitzung ein
    ed25519-Paar unter /data/keys/ und schreibt den öffentlichen Schlüssel ins
    Log. Ein Passwort ist nur eine Notlösung.
  - Host-Schlüssel festhalten: Bei leerem host_fingerprint wird der
    Fingerabdruck beim ersten Verbinden übernommen, unter
    /data/host_fingerprints.json gespeichert und ins Log geschrieben. Danach
    wird nur bei passendem Abdruck verbunden (Prüfung vor der Anmeldung).
  - Jede Sitzung hat eine eigene Verbindung und eigene Sperre; eine nicht
    erreichbare VM blockiert die anderen Sitzungen nicht.

Startprüfung: Doppelte Präfixe, fehlende Pflichtfelder, falsche Werte und
fehlende Schlüsseldateien führen dazu, dass das Add-on nicht startet. Die
Gründe stehen im Klartext im Log.
"""

import asyncio
import base64
import functools
import inspect
import json
import logging
import os
import re
import shlex
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import asyncssh
import httpx
import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

Version = "0.2.4"
ListenPort = 8777
ServerName = "MCP Claude Code Sitzungen"

DataDir = Path(os.environ.get("DATA_DIR", "/data"))
OptionsFile = DataDir / "options.json"
JobsFile = DataDir / "jobs.json"
FingerprintFile = DataDir / "host_fingerprints.json"
KeyDir = DataDir / "keys"

Token = os.environ.get("MCP_TOKEN", "")
SupervisorToken = os.environ.get("SUPERVISOR_TOKEN", "")

RenotifySeconds = 6 * 3600
ConnectTimeoutSeconds = 15
LostGraceSeconds = {"linux": 30, "windows": 60}
LinuxJobsDirName = "mcp_claude_code_sessions_jobs"
WindowsJobsDirName = "mcp_claude_code_sessions_jobs"
WindowsTaskPrefix = "mcpccs_"

SessionIdPattern = re.compile(r'"session_id"\s*:\s*"([a-f0-9-]+)"')
PrefixPattern = re.compile(r"^[A-Za-z][A-Za-z0-9]*$")
FingerprintPattern = re.compile(r"^(SHA256:)?[A-Za-z0-9+/]{43}=?$")
ModelPattern = re.compile(r"^[A-Za-z0-9._\-\[\]]+$")
ResumePattern = re.compile(r"^[a-f0-9-]{8,64}$")
PermissionModes = {"default", "acceptEdits", "bypassPermissions", "plan"}
LoginErrorPattern = "OAuth session expired|Failed to authenticate|Please run /login|authentication_error"
MaxPrefixLength = 40  # Werkzeugnamen dürfen höchstens 64 Zeichen lang sein
LoginTimeoutSeconds = 300  # so lange wartet ein Anmeldevorgang auf den Code (Vorgabe Jonathan: 5 min)
LoginLinkWaitSeconds = 45  # so lange wird auf den Anmelde-Link in der Ausgabe gewartet
LoginCodeWaitSeconds = 60  # so lange wird nach der Code-Eingabe auf das Ende von claude gewartet
LoginUrlPattern = re.compile(r"https://\S+/oauth/authorize\?[^\s\x07\x1b]+")
LoginCodePattern = re.compile(r"^[A-Za-z0-9_\-#.~+/=]{8,512}$")
TerminalControlPattern = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?]*[A-Za-z]|\x1b[=>]")

# ── Logging ──────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
Log = logging.getLogger("mcp_claude_code_sessions")

for NoisyLogger in ("uvicorn.access", "uvicorn.error", "asyncssh", "httpx", "mcp", "mcp.server"):
    logging.getLogger(NoisyLogger).setLevel(logging.WARNING)


def Now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def ShellQuote(Value: str) -> str:
    return shlex.quote(Value)


def PsQuote(Value: str) -> str:
    """Setzt einen Wert als PowerShell-Literal in einfache Anführungszeichen."""
    return "'" + str(Value).replace("'", "''") + "'"


def AtomicWriteJson(Path_: Path, Data) -> None:
    TempPath = Path_.with_suffix(Path_.suffix + ".tmp")
    TempPath.write_text(json.dumps(Data, indent=2, ensure_ascii=False))
    os.replace(TempPath, Path_)


# ── Konfiguration und Startprüfung ───────────────────────────────────────────

@dataclass
class SessionConfig:
    Prefix: str
    Description: str
    Enabled: bool
    Os: str
    Host: str
    Port: int
    User: str
    WorkspacePath: str
    ClaudeBinary: str
    Ide: bool
    KeyPath: str
    Password: str
    HostFingerprint: str
    LoginCheckMinutes: int


RequiredFields = ("prefix", "description", "enabled", "os", "host", "port", "user", "workspace_path", "claude_binary")


def ValidateOptions(Raw: dict) -> tuple[list[SessionConfig], list[str], list[str]]:
    """Prüft die Sitzungsliste. Liefert (Sitzungen, Fehler, Warnungen)."""
    Errors: list[str] = []
    Warnings: list[str] = []
    Sessions: list[SessionConfig] = []
    RawSessions = Raw.get("sessions")
    if not isinstance(RawSessions, list) or not RawSessions:
        return [], ["Die Liste „sessions“ fehlt oder ist leer."], []

    SeenPrefixes: dict[str, int] = {}
    for Index, Entry in enumerate(RawSessions, start=1):
        Where = f"Eintrag {Index}"
        if not isinstance(Entry, dict):
            Errors.append(f"{Where}: ist kein Objekt mit Feldern.")
            continue
        Prefix = str(Entry.get("prefix") or "").strip()
        if Prefix:
            Where = f"Eintrag {Index} ({Prefix})"
        EntryErrors: list[str] = []
        for Field in RequiredFields:
            Value = Entry.get(Field)
            if Value is None or (isinstance(Value, str) and not Value.strip()):
                EntryErrors.append(f"{Where}: Pflichtfeld „{Field}“ fehlt oder ist leer.")
        if Prefix:
            if not PrefixPattern.match(Prefix):
                EntryErrors.append(f"{Where}: prefix darf nur Buchstaben und Ziffern enthalten und muss mit einem Buchstaben beginnen.")
            if len(Prefix) > MaxPrefixLength:
                EntryErrors.append(f"{Where}: prefix ist länger als {MaxPrefixLength} Zeichen.")
            Key = Prefix.lower()
            if Key in SeenPrefixes:
                EntryErrors.append(f"{Where}: prefix „{Prefix}“ ist doppelt (auch Eintrag {SeenPrefixes[Key]}; Groß/Klein zählt nicht).")
            else:
                SeenPrefixes[Key] = Index
        Os = str(Entry.get("os") or "").strip().lower()
        if Os and Os not in ("linux", "windows"):
            EntryErrors.append(f"{Where}: os muss linux oder windows sein, nicht „{Os}“.")
        Port = Entry.get("port")
        if Port is not None and (not isinstance(Port, int) or isinstance(Port, bool) or not 1 <= Port <= 65535):
            EntryErrors.append(f"{Where}: port muss eine Zahl von 1 bis 65535 sein.")
        LoginMinutes = Entry.get("login_check_minutes")
        if LoginMinutes is None:
            LoginMinutes = 10
        if not isinstance(LoginMinutes, int) or isinstance(LoginMinutes, bool) or not 1 <= LoginMinutes <= 1440:
            EntryErrors.append(f"{Where}: login_check_minutes muss eine Zahl von 1 bis 1440 sein.")
        Fingerprint = str(Entry.get("host_fingerprint") or "").strip()
        if Fingerprint and not FingerprintPattern.match(Fingerprint):
            EntryErrors.append(f"{Where}: host_fingerprint hat nicht das Format SHA256:<43 Zeichen Base64>.")
        Enabled = Entry.get("enabled")
        if Enabled is not None and not isinstance(Enabled, bool):
            EntryErrors.append(f"{Where}: enabled muss true oder false sein.")
        KeyPath = str(Entry.get("key_path") or "").strip()
        Ide = bool(Entry.get("ide") or False)

        if Enabled is True and not EntryErrors:
            if KeyPath and not os.path.isfile(KeyPath):
                EntryErrors.append(f"{Where}: Schlüsseldatei key_path={KeyPath} existiert nicht (Feld leeren, damit das Add-on selbst einen Schlüssel erzeugt).")
            if Ide and Os == "linux":
                Warnings.append(f"{Where}: ide gilt nur für Windows und wird bei Linux ignoriert.")
            if str(Entry.get("password") or ""):
                Warnings.append(f"{Where}: Passwort gesetzt – nur als Notlösung gedacht, besser einen SSH-Schlüssel verwenden.")

        Errors.extend(EntryErrors)
        if EntryErrors:
            continue
        Sessions.append(SessionConfig(
            Prefix=Prefix,
            Description=str(Entry["description"]).strip(),
            Enabled=bool(Enabled),
            Os=Os,
            Host=str(Entry["host"]).strip(),
            Port=int(Port),
            User=str(Entry["user"]).strip(),
            WorkspacePath=str(Entry["workspace_path"]).strip(),
            ClaudeBinary=str(Entry["claude_binary"]).strip(),
            Ide=Ide and Os == "windows",
            KeyPath=KeyPath,
            Password=str(Entry.get("password") or ""),
            HostFingerprint=Fingerprint,
            LoginCheckMinutes=int(LoginMinutes),
        ))

    if not Errors and not any(S.Enabled for S in Sessions):
        Errors.append("Keine Sitzung ist aktiviert (enabled: true) – der Server hätte keine Werkzeuge.")
    return Sessions, Errors, Warnings


def EnsureKey(Session: SessionConfig) -> str:
    """Liefert den Pfad des privaten Schlüssels; erzeugt ihn bei leerem key_path unter /data/keys."""
    if Session.KeyPath:
        return Session.KeyPath
    KeyDir.mkdir(parents=True, exist_ok=True)
    PrivatePath = KeyDir / f"{Session.Prefix}_ed25519"
    PublicPath = KeyDir / f"{Session.Prefix}_ed25519.pub"
    Comment = f"mcp_claude_code_sessions_{Session.Prefix}"
    if not PrivatePath.exists():
        PrivateKey = asyncssh.generate_private_key("ssh-ed25519", comment=Comment)
        PrivateKey.write_private_key(str(PrivatePath))
        os.chmod(PrivatePath, 0o600)
        PrivateKey.write_public_key(str(PublicPath))
        Log.info("[%s] Neuer SSH-Schlüssel erzeugt: %s", Session.Prefix, PrivatePath)
    PublicKey = asyncssh.read_private_key(str(PrivatePath)).export_public_key().decode().strip()
    Target = (
        "C:\\ProgramData\\ssh\\administrators_authorized_keys (Administrator) bzw. %USERPROFILE%\\.ssh\\authorized_keys"
        if Session.Os == "windows" else "~/.ssh/authorized_keys"
    )
    Log.info("[%s] Öffentlicher Schlüssel (einmal auf der VM in %s eintragen): %s", Session.Prefix, Target, PublicKey)
    return str(PrivatePath)


# ── Fingerabdrücke der Host-Schlüssel ───────────────────────────────────────

class FingerprintStore:
    def __init__(self, FilePath: Path):
        self.FilePath = FilePath
        self.Data: dict = {}
        if FilePath.exists():
            try:
                self.Data = json.loads(FilePath.read_text())
            except Exception as Error:
                Log.warning("host_fingerprints.json nicht lesbar (%s) – wird neu angelegt.", Error)

    def Get(self, Prefix: str, Host: str, Port: int) -> str | None:
        Entry = self.Data.get(Prefix)
        if Entry and Entry.get("Host") == Host and Entry.get("Port") == Port:
            return Entry.get("Fingerprint")
        return None

    def Set(self, Prefix: str, Host: str, Port: int, Fingerprint: str) -> None:
        self.Data[Prefix] = {"Host": Host, "Port": Port, "Fingerprint": Fingerprint, "Since": Now()}
        try:
            AtomicWriteJson(self.FilePath, self.Data)
        except Exception as Error:
            Log.warning("Konnte host_fingerprints.json nicht schreiben: %s", Error)


def NormalizeFingerprint(Value: str) -> str:
    Value = Value.strip()
    if Value and not Value.startswith("SHA256:"):
        Value = "SHA256:" + Value
    return Value.rstrip("=")


Fingerprints = FingerprintStore(FingerprintFile)


# ── SSH-Verbindung je Sitzung ────────────────────────────────────────────────

class PinningClient(asyncssh.SSHClient):
    """Prüft den Host-Schlüssel vor der Anmeldung gegen den festgehaltenen Fingerabdruck."""

    def __init__(self, Target: "SshTarget"):
        self.Target = Target

    def validate_host_public_key(self, host, addr, port, key) -> bool:
        return self.Target.CheckHostKey(key)


class SshTarget:
    def __init__(self, Session: SessionConfig, KeyFile: str):
        self.Session = Session
        self.KeyFile = KeyFile
        self.Connection: asyncssh.SSHClientConnection | None = None
        self.Lock = asyncio.Lock()
        self.LastHostKeyError = ""

    def CheckHostKey(self, Key) -> bool:
        S = self.Session
        Received = NormalizeFingerprint(Key.get_fingerprint("sha256"))
        Configured = NormalizeFingerprint(S.HostFingerprint) if S.HostFingerprint else ""
        Stored = Fingerprints.Get(S.Prefix, S.Host, S.Port)
        Expected = Configured or Stored
        if not Expected:
            Fingerprints.Set(S.Prefix, S.Host, S.Port, Received)
            Log.info("[%s] Host-Fingerabdruck von %s:%s übernommen und gespeichert: %s", S.Prefix, S.Host, S.Port, Received)
            return True
        if Received == Expected:
            if Configured and Stored != Configured:
                Fingerprints.Set(S.Prefix, S.Host, S.Port, Configured)
            return True
        Source = "Feld host_fingerprint" if Configured else "gespeicherter Wert in /data/host_fingerprints.json"
        self.LastHostKeyError = (
            f"[{S.Prefix}] Host-Schlüssel von {S.Host}:{S.Port} passt NICHT: erwartet {Expected} ({Source}), "
            f"erhalten {Received}. Verbindung abgelehnt. Wurde die VM neu installiert oder bekam sie neue "
            f"SSH-Schlüssel, den neuen Wert {Received} in host_fingerprint eintragen und das Add-on neu starten."
        )
        Log.error(self.LastHostKeyError)
        return False

    async def OpenConnection(self) -> asyncssh.SSHClientConnection:
        """Baut eine neue SSH-Verbindung mit Fingerabdruck-Prüfung auf (ohne sie zu merken)."""
        S = self.Session
        self.LastHostKeyError = ""
        Log.info("[%s] SSH: Verbindungsaufbau zu %s@%s:%s ...", S.Prefix, S.User, S.Host, S.Port)
        Options = dict(
            host=S.Host,
            port=S.Port,
            username=S.User,
            client_keys=[self.KeyFile],
            password=S.Password or None,
            agent_path=None,
            known_hosts=([], [], []),
            client_factory=lambda: PinningClient(self),
            connect_timeout=ConnectTimeoutSeconds,
            login_timeout=ConnectTimeoutSeconds,
        )
        try:
            Connection = await asyncssh.connect(**Options)
        except asyncssh.HostKeyNotVerifiable as Error:
            raise RuntimeError(self.LastHostKeyError or f"[{S.Prefix}] Host-Schlüssel nicht vertrauenswürdig: {Error}") from Error
        except asyncssh.PermissionDenied as Error:
            raise RuntimeError(
                f"[{S.Prefix}] Anmeldung an {S.User}@{S.Host} abgelehnt: Schlüssel {self.KeyFile} ist auf der VM nicht eingetragen ({Error})."
            ) from Error
        except (asyncio.TimeoutError, OSError, asyncssh.Error) as Error:
            raise RuntimeError(
                f"[{S.Prefix}] VM {S.Host}:{S.Port} nicht erreichbar ({type(Error).__name__}: {Error}). Läuft die VM?"
            ) from Error
        Log.info("[%s] SSH: verbunden", S.Prefix)
        return Connection

    async def Connect(self) -> asyncssh.SSHClientConnection:
        async with self.Lock:
            if self.Connection is not None and not self.Connection.is_closed():
                return self.Connection
            self.Connection = await self.OpenConnection()
            return self.Connection

    async def Run(self, Command: str, Timeout: int = 30) -> asyncssh.SSHCompletedProcess:
        """Führt einen Befehl aus; bei abgerissener Verbindung genau ein Neuversuch."""
        for Attempt in (1, 2):
            Connection = await self.Connect()
            try:
                return await asyncio.wait_for(Connection.run(Command, check=False), timeout=Timeout)
            except asyncio.TimeoutError as Error:
                # Verbindung schließen: unter Windows endet damit auch der hängende Prozess dieser Verbindung.
                self.Connection = None
                Connection.close()
                raise RuntimeError(f"[{self.Session.Prefix}] Zeitüberschreitung ({Timeout} s) beim Befehl auf der VM.") from Error
            except (asyncssh.Error, ConnectionError, OSError):
                self.Connection = None
                if Attempt == 2:
                    raise

    async def WriteFiles(self, Files: dict[str, str]) -> None:
        Connection = await self.Connect()
        try:
            async with Connection.start_sftp_client() as Sftp:
                for RemotePath, Content in Files.items():
                    async with Sftp.open(RemotePath, "w", encoding="utf-8") as Handle:
                        await Handle.write(Content)
        except Exception as Error:
            self.Connection = None
            raise RuntimeError(f"[{self.Session.Prefix}] SFTP-Fehler beim Anlegen der Job-Dateien: {Error}") from Error


# ── Betriebssystem-Bausteine ─────────────────────────────────────────────────

class LinuxBackend:
    """Ablauf aus mcp_claude_code: bash, setsid/nohup, Prozessgruppe."""

    def __init__(self, Target: SshTarget):
        self.Target = Target
        self.Session = Target.Session

    async def StartJob(self, JobId: str, Prompt: str, Args: list[str]) -> str:
        R = await self.Target.Run('printf %s "$HOME"', 15)
        Home = (R.stdout or "").strip()
        if not Home:
            raise RuntimeError(f"Konnte $HOME auf der VM nicht ermitteln: {R.stderr}")
        JobDir = f"{Home}/{LinuxJobsDirName}/{JobId}"
        Q = ShellQuote
        R = await self.Target.Run(f"mkdir -p {Q(JobDir)} {Q(self.Session.WorkspacePath)}", 20)
        if R.exit_status != 0:
            raise RuntimeError(f"Konnte Job- oder Arbeitsverzeichnis nicht anlegen: {R.stderr}")
        ArgsText = " ".join(Q(A) for A in Args)
        Script = (
            "#!/bin/bash\n"
            f"JOB_DIR={Q(JobDir)}\n"
            f"cd {Q(self.Session.WorkspacePath)} || {{ echo 'FEHLER: Arbeitsverzeichnis nicht erreichbar' > \"$JOB_DIR/output.jsonl\"; "
            "echo 'DONE:1' > \"$JOB_DIR/status.txt\"; exit 1; }\n"
            "echo $$ > \"$JOB_DIR/pid\"\n"
            # Wurde der Job schon vor dem Start abgebrochen, nicht mehr loslaufen.
            "if grep -q '^STOPPED' \"$JOB_DIR/status.txt\"; then exit 0; fi\n"
            f"{Q(self.Session.ClaudeBinary)} -p {ArgsText} < \"$JOB_DIR/prompt.txt\" > \"$JOB_DIR/output.jsonl\" 2>&1\n"
            "echo \"DONE:$?\" > \"$JOB_DIR/status.txt\"\n"
        )
        await self.Target.WriteFiles({
            f"{JobDir}/prompt.txt": Prompt,
            f"{JobDir}/run.sh": Script,
            f"{JobDir}/status.txt": "RUNNING\n",
        })
        # setsid -f startet run.sh als eigene Sitzung; sie überlebt das Ende der SSH-Verbindung.
        R = await self.Target.Run(f"cd {Q(JobDir)} && setsid -f nohup bash run.sh </dev/null >/dev/null 2>&1", 30)
        if R.exit_status != 0:
            raise RuntimeError(f"Konnte Job nicht starten: {R.stderr}")
        return JobDir

    async def ReadState(self, JobDir: str) -> tuple[str, str]:
        D = ShellQuote(JobDir)
        R = await self.Target.Run(
            f"cat {D}/status.txt 2>/dev/null; echo; echo ---PID---; "
            f"if [ -f {D}/pid ]; then if kill -0 \"$(cat {D}/pid)\" 2>/dev/null; then echo alive; else echo dead; fi; "
            f"else echo nopid; fi",
            20,
        )
        StatusPart, _, PidPart = (R.stdout or "").partition("---PID---")
        return StatusPart.strip(), PidPart.strip()

    async def SessionId(self, JobDir: str) -> str | None:
        R = await self.Target.Run(
            f"grep -oE '\"session_id\" *: *\"[a-f0-9-]+\"' {ShellQuote(JobDir)}/output.jsonl 2>/dev/null | tail -1", 20)
        Match = SessionIdPattern.search(R.stdout or "")
        return Match.group(1) if Match else None

    async def HasLoginError(self, JobDir: str) -> bool:
        R = await self.Target.Run(
            f"grep -qE {ShellQuote(LoginErrorPattern)} {ShellQuote(JobDir)}/output.jsonl 2>/dev/null; echo $?", 20)
        return (R.stdout or "").strip() == "0"

    async def ReadLog(self, JobDir: str, TailLines: int) -> str:
        D = ShellQuote(JobDir)
        if TailLines > 0:
            Command = f"tail -n {int(TailLines)} {D}/output.jsonl 2>/dev/null | tail -c 200000"
        else:
            Command = f"tail -c 200000 {D}/output.jsonl 2>/dev/null"
        R = await self.Target.Run(Command, 30)
        return R.stdout or ""

    async def StopJob(self, JobDir: str) -> str:
        D = ShellQuote(JobDir)
        R = await self.Target.Run(
            f"if [ -f {D}/pid ]; then kill -TERM -- -\"$(cat {D}/pid)\" 2>&1 && echo stopped || echo 'kill fehlgeschlagen'; "
            f"else echo 'keine pid-Datei'; fi; "
            f"if ! grep -q '^DONE' {D}/status.txt 2>/dev/null; then echo STOPPED > {D}/status.txt; fi",
            20,
        )
        return (R.stdout or "").strip()

    async def Cleanup(self, JobId: str) -> None:
        return None

    async def LoginStatusText(self) -> str:
        # timeout auf der VM selbst, damit ein hängender Aufruf dort nicht liegen bleibt.
        R = await self.Target.Run(f"timeout -k 5 40 {ShellQuote(self.Session.ClaudeBinary)} auth status < /dev/null 2>&1", 50)
        return (R.stdout or "").strip()

    def LoginCommand(self) -> str:
        return f"{ShellQuote(self.Session.ClaudeBinary)} auth login --claudeai"

    def LoginHint(self) -> str:
        S = self.Session
        return (f"per SSH auf die VM verbinden (ssh {S.User}@{S.Host}), dort `claude` starten und /login ausführen, "
                "den Link im Browser öffnen, anmelden und den angezeigten Code zurück ins Terminal kopieren.")


class WindowsBackend:
    """Ablauf aus mcp_VisualStudioConector: PowerShell, geplante Windows-Aufgabe, --ide."""

    def __init__(self, Target: SshTarget):
        self.Target = Target
        self.Session = Target.Session

    async def RunPs(self, Script: str, Timeout: int = 30) -> asyncssh.SSHCompletedProcess:
        # -EncodedCommand umgeht alle Anführungszeichen-Ebenen (cmd.exe -> PowerShell).
        Full = (
            "$ProgressPreference = 'SilentlyContinue'\n"
            "[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false\n"
            + Script
        )
        Encoded = base64.b64encode(Full.encode("utf-16-le")).decode()
        R = await self.Target.Run(f"powershell -NoProfile -NonInteractive -EncodedCommand {Encoded}", Timeout)
        R.stdout = (R.stdout or "").replace("\r\n", "\n")
        return R

    async def StartJob(self, JobId: str, Prompt: str, Args: list[str]) -> str:
        R = await self.RunPs("Write-Output $env:USERPROFILE", 15)
        Base = (R.stdout or "").strip()
        if not Base:
            raise RuntimeError(f"Konnte $env:USERPROFILE nicht ermitteln: {R.stderr}")
        JobDir = f"{Base}\\{WindowsJobsDirName}\\{JobId}"
        TaskName = f"{WindowsTaskPrefix}{JobId}"
        R = await self.RunPs(f"New-Item -ItemType Directory -Force -Path {PsQuote(JobDir)} | Out-Null")
        if R.exit_status != 0:
            raise RuntimeError(f"Konnte Job-Verzeichnis nicht anlegen: {R.stderr}")
        P = PsQuote
        Output = P(f"{JobDir}\\output.jsonl")
        ArgsText = " ".join(P(A) for A in Args)
        RunScript = (
            "$Utf8 = New-Object System.Text.UTF8Encoding $false\n"
            "$OutputEncoding = $Utf8\n"
            "[Console]::InputEncoding = $Utf8\n"
            "[Console]::OutputEncoding = $Utf8\n"
            "try {\n"
            f"  $PID | Out-File -Encoding ascii -LiteralPath {P(JobDir + chr(92) + 'launcher_pid.txt')}\n"
            f"  'STEP: script started, pid=' + $PID | Out-File -Append -Encoding utf8 -LiteralPath {Output}\n"
            f"  if ((Get-Content -Raw -LiteralPath {P(JobDir + chr(92) + 'status.txt')}) -like 'STOPPED*') {{ exit 0 }}\n"
            f"  Set-Location -LiteralPath {P(self.Session.WorkspacePath)}\n"
            f"  $ClaudeCommand = Get-Command {P(self.Session.ClaudeBinary)} -ErrorAction Stop\n"
            f"  Get-Content -Raw -Encoding UTF8 -LiteralPath {P(JobDir + chr(92) + 'prompt.txt')} "
            f"| & $ClaudeCommand.Source -p {ArgsText} 2>&1 | Out-File -Append -Encoding utf8 -LiteralPath {Output}\n"
            f"  \"DONE:$LASTEXITCODE\" | Out-File -Encoding utf8 -LiteralPath {P(JobDir + chr(92) + 'status.txt')}\n"
            "} catch {\n"
            f"  ('FEHLER: ' + $_.Exception.Message) | Out-File -Append -Encoding utf8 -LiteralPath {Output}\n"
            f"  'DONE:1' | Out-File -Encoding utf8 -LiteralPath {P(JobDir + chr(92) + 'status.txt')}\n"
            "}\n"
        )
        Launcher = (
            "@echo off\r\n"
            f'powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{JobDir}\\run.ps1"\r\n'
        )
        # Geplante Aufgabe: einzige verlässliche Art, einen Prozess zu starten, der das Ende der
        # SSH-Sitzung übersteht (OpenSSH für Windows beendet das Job-Objekt der Sitzung).
        # Zweitlauf-Schutz: nach dem Start deaktivieren; Aufgaben beendeter Jobs entfernen.
        LaunchScript = (
            f"Get-ScheduledTask -TaskName '{WindowsTaskPrefix}*' -ErrorAction SilentlyContinue | ForEach-Object {{\n"
            f"  $Dir = Join-Path $env:USERPROFILE ('{WindowsJobsDirName}\\' + $_.TaskName.Substring({len(WindowsTaskPrefix)}))\n"
            "  $St = Join-Path $Dir 'status.txt'\n"
            "  if ((Test-Path -LiteralPath $St) -and ((Get-Content -Raw -LiteralPath $St) -match '^(DONE|STOPPED)')) {\n"
            "    Unregister-ScheduledTask -TaskName $_.TaskName -Confirm:$false -ErrorAction SilentlyContinue\n"
            "  }\n"
            "}\n"
            f'schtasks /Create /TN {TaskName} /TR "`"{JobDir}\\launcher.cmd`"" /SC ONCE /ST 23:59 /F | Out-Null\n'
            f"schtasks /Run /TN {TaskName} | Out-Null\n"
            f"for ($i = 0; $i -lt 30; $i++) {{ if (Test-Path -LiteralPath {P(JobDir + chr(92) + 'launcher_pid.txt')}) {{ break }}; Start-Sleep -Milliseconds 500 }}\n"
            f"schtasks /Change /TN {TaskName} /DISABLE | Out-Null\n"
        )
        await self.Target.WriteFiles({
            f"{JobDir}\\prompt.txt": Prompt,
            f"{JobDir}\\run.ps1": RunScript,
            f"{JobDir}\\launcher.cmd": Launcher,
            f"{JobDir}\\launch.ps1": LaunchScript,
        })
        R = await self.RunPs(f"'RUNNING' | Out-File -Encoding utf8 -LiteralPath {P(JobDir + chr(92) + 'status.txt')}")
        if R.exit_status != 0:
            raise RuntimeError(f"Konnte status.txt nicht anlegen: {R.stderr}")
        R = await self.RunPs(f"powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File {P(JobDir + chr(92) + 'launch.ps1')}", 45)
        if R.exit_status != 0:
            raise RuntimeError(f"Konnte die geplante Aufgabe nicht starten: {R.stderr or R.stdout}")
        return JobDir

    async def ReadState(self, JobDir: str) -> tuple[str, str]:
        P = PsQuote
        R = await self.RunPs(
            f"$St = {P(JobDir + chr(92) + 'status.txt')}\n"
            f"$Pf = {P(JobDir + chr(92) + 'launcher_pid.txt')}\n"
            "if (Test-Path -LiteralPath $St) { (Get-Content -Raw -LiteralPath $St).Trim() } else { 'RUNNING' }\n"
            "'---PID---'\n"
            "if (Test-Path -LiteralPath $Pf) {\n"
            "  $ProcessId = [int]((Get-Content -Raw -LiteralPath $Pf).Trim())\n"
            "  $Process = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue\n"
            "  if ($Process -and $Process.ProcessName -eq 'powershell') { 'alive' } else { 'dead' }\n"
            "} else { 'nopid' }\n",
            20,
        )
        StatusPart, _, PidPart = (R.stdout or "").partition("---PID---")
        return StatusPart.strip(), PidPart.strip()

    async def SessionId(self, JobDir: str) -> str | None:
        R = await self.RunPs(
            f"$Of = {PsQuote(JobDir + chr(92) + 'output.jsonl')}\n"
            "if (Test-Path -LiteralPath $Of) { Select-String -LiteralPath $Of -Pattern '\"session_id\"\\s*:\\s*\"[a-f0-9-]+\"' "
            "| Select-Object -Last 1 | ForEach-Object { $_.Matches[0].Value } }\n",
            20,
        )
        Match = SessionIdPattern.search(R.stdout or "")
        return Match.group(1) if Match else None

    async def HasLoginError(self, JobDir: str) -> bool:
        R = await self.RunPs(
            f"$Of = {PsQuote(JobDir + chr(92) + 'output.jsonl')}\n"
            f"if ((Test-Path -LiteralPath $Of) -and (Select-String -LiteralPath $Of -Pattern {PsQuote(LoginErrorPattern)} -Quiet)) {{ 'yes' }} else {{ 'no' }}\n",
            20,
        )
        return (R.stdout or "").strip() == "yes"

    async def ReadLog(self, JobDir: str, TailLines: int) -> str:
        Of = PsQuote(JobDir + "\\output.jsonl")
        Tail = f"-Tail {int(TailLines)} " if TailLines > 0 else ""
        R = await self.RunPs(
            f"if (Test-Path -LiteralPath {Of}) {{ Get-Content {Tail}-Encoding UTF8 -LiteralPath {Of} }}", 30)
        return (R.stdout or "")[-200000:]

    async def StopJob(self, JobDir: str) -> str:
        P = PsQuote
        R = await self.RunPs(
            f"$Pf = {P(JobDir + chr(92) + 'launcher_pid.txt')}\n"
            f"$St = {P(JobDir + chr(92) + 'status.txt')}\n"
            "if (Test-Path -LiteralPath $Pf) { $ProcessId = (Get-Content -Raw -LiteralPath $Pf).Trim(); (taskkill /PID $ProcessId /T /F 2>&1 | ForEach-Object { \"$_\" }) -join \"`n\" } "
            "else { 'keine pid-Datei' }\n"
            "if (-not ((Test-Path -LiteralPath $St) -and ((Get-Content -Raw -LiteralPath $St) -like 'DONE*'))) "
            "{ 'STOPPED' | Out-File -Encoding utf8 -LiteralPath $St }\n",
            30,
        )
        return (R.stdout or "").strip()

    async def Cleanup(self, JobId: str) -> None:
        """Löscht die geplante Aufgabe über die (erhöhte) SSH-Sitzung – Zweitlauf-Schutz."""
        try:
            await self.RunPs(f"schtasks /Delete /TN {WindowsTaskPrefix}{JobId} /F 2>$null | Out-Null", 15)
        except Exception as Error:
            Log.warning("[%s] Konnte Aufgabe %s%s nicht löschen: %s", self.Session.Prefix, WindowsTaskPrefix, JobId, Error)

    async def LoginStatusText(self) -> str:
        R = await self.RunPs(
            f"$ClaudeCommand = Get-Command {PsQuote(self.Session.ClaudeBinary)} -ErrorAction Stop\n"
            "$null | & $ClaudeCommand.Source auth status 2>&1 | Out-String\n",
            45,
        )
        return (R.stdout or "").strip() or (R.stderr or "").strip()

    def LoginCommand(self) -> str:
        Binary = self.Session.ClaudeBinary
        if " " in Binary:
            Binary = f'"{Binary}"'
        return f"{Binary} auth login --claudeai"

    def LoginHint(self) -> str:
        S = self.Session
        return (f"auf der Windows-VM ({S.Host}) als {S.User} ein Terminal öffnen, `claude` starten und /login ausführen, "
                "im Browser anmelden und den angezeigten Code zurück ins Terminal kopieren.")


# ── Job-Registry (übersteht Neustarts des Add-ons) ───────────────────────────

class JobRegistry:
    def __init__(self, FilePath: Path):
        self.FilePath = FilePath
        self.Lock = asyncio.Lock()
        self.Jobs: dict[str, dict] = {}
        if FilePath.exists():
            try:
                self.Jobs = json.loads(FilePath.read_text())
            except Exception as Error:
                Log.warning("jobs.json nicht lesbar (%s) – starte mit leerer Liste.", Error)

    async def Add(self, JobId: str, Entry: dict) -> None:
        async with self.Lock:
            self.Jobs[JobId] = Entry
            self.Save()

    async def Update(self, JobId: str, **Fields) -> None:
        async with self.Lock:
            if JobId in self.Jobs:
                self.Jobs[JobId].update(Fields)
                self.Save()

    async def Get(self, Prefix: str, JobId: str) -> dict:
        async with self.Lock:
            Job = self.Jobs.get(JobId)
        if not Job:
            raise ValueError(f"JobId nicht bekannt: {JobId}")
        if Job.get("Session") != Prefix:
            raise ValueError(f"JobId {JobId} gehört zur Sitzung {Job.get('Session')}, nicht zu {Prefix}.")
        return Job

    async def ListFor(self, Prefix: str) -> dict:
        async with self.Lock:
            return {K: V for K, V in self.Jobs.items() if V.get("Session") == Prefix}

    def Save(self) -> None:
        try:
            AtomicWriteJson(self.FilePath, self.Jobs)
        except Exception as Error:
            Log.warning("Konnte jobs.json nicht schreiben: %s", Error)


Registry: JobRegistry | None = None


# ── Sitzung zur Laufzeit ─────────────────────────────────────────────────────

class SessionRuntime:
    def __init__(self, Session: SessionConfig, KeyFile: str):
        self.Session = Session
        self.Target = SshTarget(Session, KeyFile)
        self.Backend = WindowsBackend(self.Target) if Session.Os == "windows" else LinuxBackend(self.Target)
        self.LoginState: dict = {"LoggedIn": None, "CheckedAt": None, "Detail": "noch nicht geprüft"}
        self.NotifiedAt = 0.0
        self.JobLoginError = ""
        self.NotificationId = f"mcp_claude_code_sessions_login_{Session.Prefix.lower()}"
        self.Login = LoginFlow(self)

    # Anmeldung ----------------------------------------------------------------

    async def Notify(self, Create: bool) -> None:
        if not SupervisorToken:
            Log.warning("SUPERVISOR_TOKEN fehlt – keine Benachrichtigung in Home Assistant möglich.")
            return
        S = self.Session
        Service = "create" if Create else "dismiss"
        Payload: dict = {"notification_id": self.NotificationId}
        if Create:
            Payload["title"] = f"Claude Code neu anmelden ({S.Prefix})"
            Payload["message"] = (
                f"MCP Claude Code Sitzungen hat erkannt: Claude Code der Sitzung {S.Prefix} "
                f"({S.Os}, {S.Host}) ist nicht angemeldet. Aufträge dieser Sitzung schlagen fehl, "
                f"bis die Anmeldung erneuert ist. Bitte neu anmelden: {self.Backend.LoginHint()}"
            )
        try:
            async with httpx.AsyncClient(timeout=15) as Client:
                Resp = await Client.post(
                    f"http://supervisor/core/api/services/persistent_notification/{Service}",
                    headers={"Authorization": f"Bearer {SupervisorToken}"},
                    json=Payload,
                )
            if Resp.status_code >= 300:
                Log.warning("[%s] Benachrichtigung (%s) fehlgeschlagen: HTTP %s", S.Prefix, Service, Resp.status_code)
            else:
                Log.info("[%s] Benachrichtigung in Home Assistant: %s", S.Prefix, Service)
        except Exception as Error:
            Log.warning("[%s] Benachrichtigung (%s) fehlgeschlagen: %s", S.Prefix, Service, Error)

    async def ApplyLoginState(self, LoggedIn, Detail: str) -> None:
        self.LoginState.update(LoggedIn=LoggedIn, CheckedAt=Now(), Detail=Detail)
        if LoggedIn is False:
            if time.time() - self.NotifiedAt > RenotifySeconds:
                await self.Notify(True)
                self.NotifiedAt = time.time()
        elif LoggedIn is True and self.NotifiedAt:
            await self.Notify(False)
            self.NotifiedAt = 0.0

    async def CheckLogin(self) -> dict:
        try:
            Output = await self.Backend.LoginStatusText()
            Start, End = Output.find("{"), Output.rfind("}")
            if Start < 0 or End < Start:
                await self.ApplyLoginState(None, f"Antwort nicht lesbar: {Output[:300]}")
            else:
                Data = json.loads(Output[Start:End + 1])
                LoggedIn = bool(Data.get("loggedIn"))
                if LoggedIn and self.JobLoginError:
                    # `claude auth status` prüft nur, ob Zugangsdaten vorliegen, nicht ob sie noch gültig sind.
                    await self.ApplyLoginState(False, f"auth status meldet angemeldet, aber {self.JobLoginError}")
                else:
                    await self.ApplyLoginState(LoggedIn, f"authMethod={Data.get('authMethod')}")
        except Exception as Error:
            await self.ApplyLoginState(None, f"Prüfung fehlgeschlagen: {Error}")
        return dict(self.LoginState)

    async def LoginLoop(self, InitialDelay: float) -> None:
        await asyncio.sleep(InitialDelay)
        while True:
            try:
                State = await self.CheckLogin()
                Log.info("[%s] Anmeldeprüfung: LoggedIn=%s (%s)", self.Session.Prefix, State["LoggedIn"], State["Detail"])
            except Exception as Error:
                Log.warning("[%s] Anmeldeprüfung abgebrochen: %s", self.Session.Prefix, Error)
            await asyncio.sleep(max(60, self.Session.LoginCheckMinutes * 60))

    # Jobs ---------------------------------------------------------------------

    async def StartTask(self, Prompt: str, Model: str, ResumeSessionId: str, AllowedTools: str, PermissionMode: str) -> dict:
        S = self.Session
        if not Prompt.strip():
            raise ValueError("Prompt ist leer.")
        if PermissionMode not in PermissionModes:
            raise ValueError(f"PermissionMode muss einer von {sorted(PermissionModes)} sein.")
        if ResumeSessionId and not ResumePattern.match(ResumeSessionId):
            raise ValueError("ResumeSessionId hat kein gültiges Format.")
        if Model and not ModelPattern.match(Model):
            raise ValueError("Model hat kein gültiges Format.")
        if AllowedTools and ("\n" in AllowedTools or "\r" in AllowedTools):
            raise ValueError("AllowedTools darf keine Zeilenumbrüche enthalten.")

        Args = ["--output-format", "stream-json", "--verbose"]
        if S.Ide:
            Args.append("--ide")
        Args += ["--permission-mode", PermissionMode]
        if ResumeSessionId:
            Args += ["--resume", ResumeSessionId]
        if AllowedTools:
            Args += ["--allowedTools", AllowedTools]
        if Model:
            Args += ["--model", Model]

        JobId = uuid.uuid4().hex[:12]
        Log.info("[%s] StartTask job=%s resume=%s model=%s prompt=%s", S.Prefix, JobId, ResumeSessionId or "-",
                 Model or "-", Prompt[:120].replace("\n", " "))
        JobDir = await self.Backend.StartJob(JobId, Prompt, Args)
        await Registry.Add(JobId, {
            "Session": S.Prefix,
            "RemoteDir": JobDir,
            "Workspace": S.WorkspacePath,
            "PromptPreview": Prompt[:200],
            "Model": Model or None,
            "ResumeOf": ResumeSessionId or None,
            "Started": time.time(),
            "StartedAt": Now(),
            "LastStatus": "RUNNING",
        })
        return {"success": True, "session": S.Prefix, "job_id": JobId}

    async def GetJobStatus(self, JobId: str) -> dict:
        Job = await Registry.Get(self.Session.Prefix, JobId)
        JobDir = Job["RemoteDir"]
        StatusRaw, PidState = await self.Backend.ReadState(JobDir)
        Result: dict = {"success": True, "session": self.Session.Prefix, "job_id": JobId}
        if StatusRaw.startswith("DONE:"):
            try:
                ExitCode = int(StatusRaw.split(":", 1)[1].strip())
            except ValueError:
                ExitCode = -1
            Result.update(status="DONE", exit_code=ExitCode)
            if ExitCode != 0 and await self.Backend.HasLoginError(JobDir):
                Result["login_error"] = True
                Result["hint"] = "Claude Code ist in dieser Sitzung nicht (mehr) angemeldet – neu anmelden (siehe CheckLogin)."
                self.JobLoginError = f"Job {JobId} scheiterte mit Anmeldefehler ({Now()})"
                await self.ApplyLoginState(False, self.JobLoginError)
            elif ExitCode == 0 and self.JobLoginError:
                # Ein erfolgreicher Job beweist, dass die Anmeldung wieder funktioniert.
                self.JobLoginError = ""
                await self.ApplyLoginState(True, f"Job {JobId} erfolgreich")
        elif StatusRaw.startswith("STOPPED"):
            Result["status"] = "STOPPED"
        else:
            Age = time.time() - float(Job.get("Started", 0) or 0)
            if PidState == "alive" or (PidState == "nopid" and Age < LostGraceSeconds[self.Session.Os]):
                Result["status"] = "RUNNING"
                Result["running_seconds"] = int(Age)
            else:
                Result["status"] = "LOST"
                Result["hint"] = (
                    "Der Prozess auf der VM läuft nicht mehr und hat keinen Abschluss gemeldet "
                    "(vermutlich VM- oder Prozessabbruch). Log mit GetJobLog prüfen, ggf. mit "
                    "ResumeSessionId neu starten."
                )
        if Result["status"] in ("DONE", "LOST", "STOPPED"):
            await self.Backend.Cleanup(JobId)
        if Result["status"] in ("DONE", "LOST"):
            SessionId = await self.Backend.SessionId(JobDir)
            if SessionId:
                Result["session_id"] = SessionId
        await Registry.Update(JobId, LastStatus=Result["status"])
        return Result

    async def GetJobLog(self, JobId: str, TailLines: int) -> dict:
        Job = await Registry.Get(self.Session.Prefix, JobId)
        Text = await self.Backend.ReadLog(Job["RemoteDir"], max(0, int(TailLines)))
        return {"success": True, "session": self.Session.Prefix, "job_id": JobId, "log": Text}

    async def StopTask(self, JobId: str) -> dict:
        Job = await Registry.Get(self.Session.Prefix, JobId)
        StatusRaw, PidState = await self.Backend.ReadState(Job["RemoteDir"])
        if StatusRaw.startswith(("DONE", "STOPPED")) or PidState == "dead":
            # Bereits beendet (oder LOST): nichts abbrechen und den Endzustand nicht überschreiben.
            Status = StatusRaw.split(":", 1)[0] if StatusRaw.startswith(("DONE", "STOPPED")) else "LOST"
            await self.Backend.Cleanup(JobId)
            return {"success": True, "session": self.Session.Prefix, "job_id": JobId,
                    "already_finished": True, "status": Status}
        Output = await self.Backend.StopJob(Job["RemoteDir"])
        await self.Backend.Cleanup(JobId)
        await Registry.Update(JobId, LastStatus="STOPPED")
        return {"success": True, "session": self.Session.Prefix, "job_id": JobId, "output": Output}

    async def ListJobs(self) -> dict:
        Jobs = await Registry.ListFor(self.Session.Prefix)
        Ordered = dict(sorted(Jobs.items(), key=lambda Item: Item[1].get("Started", 0), reverse=True))
        return {"success": True, "session": self.Session.Prefix, "jobs": Ordered}


# ── Anmeldung über das Werkzeug <Prefix>_Login ───────────────────────────────
# Streng nach Vorgabe: erst ohne Code aufrufen (liefert den Link), dann genau einmal mit Code.
# Zweimal ohne Code, Code ohne offenen Vorgang oder ein zweiter Code werden abgelehnt.
# Ohne Code innerhalb von LoginTimeoutSeconds wird der Vorgang abgebrochen.
# Der Vorgang hat eine eigene SSH-Verbindung mit Terminal; wird sie geschlossen, endet auch
# `claude auth login` auf der VM.

def CleanTerminalText(Text: str) -> str:
    return TerminalControlPattern.sub("", Text).replace("\r", "")


class LoginFlow:
    def __init__(self, Runtime: "SessionRuntime"):
        self.Runtime = Runtime
        self.Lock = asyncio.Lock()
        self.Connection: asyncssh.SSHClientConnection | None = None
        self.Process = None
        self.Output = ""
        self.ReaderTask: asyncio.Task | None = None
        self.TimeoutTask: asyncio.Task | None = None
        self.StartedAt = 0.0

    @property
    def Prefix(self) -> str:
        return self.Runtime.Session.Prefix

    def IsOpen(self) -> bool:
        return self.Process is not None

    async def ReadOutput(self) -> None:
        try:
            while True:
                Chunk = await self.Process.stdout.read(4096)
                if not Chunk:
                    break
                self.Output += Chunk
        except Exception:
            pass

    async def Close(self, Reason: str) -> None:
        """Schließt den Vorgang vollständig (Zeitgrenze, Leser, SSH-Verbindung)."""
        if self.TimeoutTask and self.TimeoutTask is not asyncio.current_task():
            self.TimeoutTask.cancel()
        if self.ReaderTask:
            self.ReaderTask.cancel()
        if self.Process is not None:
            # Erst Abbruchsignal und Kanal schließen: unter Windows bleibt sonst der unsichtbare
            # Terminal-Host (conhost.exe) des Vorgangs zurück, auch wenn claude selbst endet.
            try:
                self.Process.terminate()
            except Exception:
                pass
            try:
                self.Process.close()
                await asyncio.wait_for(self.Process.wait_closed(), timeout=5)
            except Exception:
                pass
        if self.Connection is not None:
            try:
                self.Connection.close()
                await asyncio.wait_for(self.Connection.wait_closed(), timeout=10)
            except Exception:
                pass
        if self.Process is not None:
            Log.info("[%s] Anmeldevorgang geschlossen: %s", self.Prefix, Reason)
        self.Connection = None
        self.Process = None
        self.ReaderTask = None
        self.TimeoutTask = None
        self.Output = ""
        self.StartedAt = 0.0

    async def ExpireAfterTimeout(self) -> None:
        await asyncio.sleep(LoginTimeoutSeconds)
        async with self.Lock:
            if self.IsOpen():
                await self.Close(f"kein Code innerhalb von {LoginTimeoutSeconds} s – abgebrochen")

    async def Handle(self, Code: str) -> dict:
        async with self.Lock:
            if not Code.strip():
                return await self.Begin()
            return await self.Finish(Code)

    async def Begin(self) -> dict:
        if self.IsOpen():
            Remaining = max(0, int(LoginTimeoutSeconds - (time.time() - self.StartedAt)))
            raise ValueError(
                f"Es läuft bereits ein Anmeldevorgang für {self.Prefix} (noch {Remaining} s gültig). "
                "Ein zweiter Link wird nicht ausgegeben: jetzt den Code mit dem Parameter Code übergeben "
                "oder warten, bis der Vorgang abläuft, und dann neu ohne Code aufrufen."
            )
        Command = self.Runtime.Backend.LoginCommand()
        Log.info("[%s] Anmeldevorgang wird gestartet: %s", self.Prefix, Command)
        self.Connection = await self.Runtime.Target.OpenConnection()
        try:
            self.Process = await self.Connection.create_process(Command, term_type="xterm", term_size=(2000, 50))
            self.Output = ""
            self.StartedAt = time.time()
            self.ReaderTask = asyncio.create_task(self.ReadOutput())
            Url = None
            Deadline = time.time() + LoginLinkWaitSeconds
            while time.time() < Deadline:
                Text = CleanTerminalText(self.Output)
                Match = LoginUrlPattern.search(Text)
                if Match and "Paste code" in Text:
                    Url = Match.group(0)
                    break
                if self.ReaderTask.done():
                    break
                await asyncio.sleep(0.5)
            if not Url:
                Excerpt = CleanTerminalText(self.Output)[-800:].strip() or "(keine Ausgabe)"
                raise RuntimeError(
                    f"[{self.Prefix}] Claude Code hat innerhalb von {LoginLinkWaitSeconds} s keinen Anmelde-Link "
                    f"mit Code-Abfrage ausgegeben. Ausgabe: {Excerpt}"
                )
        except Exception:
            await self.Close("Start fehlgeschlagen")
            raise
        self.TimeoutTask = asyncio.create_task(self.ExpireAfterTimeout())
        Log.info("[%s] Anmelde-Link ausgegeben, wartet bis zu %s s auf den Code.", self.Prefix, LoginTimeoutSeconds)
        return {
            "success": True,
            "session": self.Prefix,
            "login_url": Url,
            "expires_in_seconds": LoginTimeoutSeconds,
            "next_step": (
                f"Open login_url, sign in, copy the code shown on the page and call {self.Prefix}_Login "
                "again with Code=<that code>. The code can be passed only once; the process is closed afterwards."
            ),
        }

    async def Finish(self, Code: str) -> dict:
        if not self.IsOpen():
            raise ValueError(
                f"Kein Anmeldevorgang für {self.Prefix} offen (nie gestartet, abgelaufen oder bereits mit einem "
                "Code abgeschlossen). Zuerst ohne Code aufrufen, um einen neuen Link zu bekommen."
            )
        CleanCode = re.sub(r"\s+", "", Code)
        if not LoginCodePattern.match(CleanCode):
            await self.Close("Code mit ungültigem Format übergeben")
            raise ValueError(
                "Der Code hat kein gültiges Format (erlaubt: Buchstaben, Ziffern und _-#.~+/=, 8–512 Zeichen). "
                "Der Anmeldevorgang ist geschlossen; neu ohne Code aufrufen."
            )
        Log.info("[%s] Code erhalten (%s Zeichen), wird an Claude Code übergeben.", self.Prefix, len(CleanCode))
        Before = len(self.Output)
        try:
            self.Process.stdin.write(CleanCode + "\r")
            Deadline = time.time() + LoginCodeWaitSeconds
            while time.time() < Deadline and not self.ReaderTask.done():
                After = CleanTerminalText(self.Output[Before:])
                # Fragt Claude Code erneut nach dem Code, war er falsch: nicht bis zur Zeitgrenze warten.
                if re.search(r"(?i)paste code|invalid|error|failed", After) and time.time() - Deadline + LoginCodeWaitSeconds > 3:
                    break
                await asyncio.sleep(0.5)
            await asyncio.sleep(1)
            Answer = CleanTerminalText(self.Output[Before:]).replace(CleanCode, "<Code>").strip()
            ExitStatus = self.Process.exit_status if self.ReaderTask.done() else None
        finally:
            await self.Close("Code übergeben")
        State = await self.Runtime.CheckLogin()
        LoggedIn = State.get("LoggedIn") is True
        if LoggedIn:
            # Erfolgreich angemeldet: alten Anmeldefehler aus Jobs vergessen und Meldung in HA entfernen.
            self.Runtime.JobLoginError = ""
            await self.Runtime.ApplyLoginState(True, "nach Anmeldung über Login-Werkzeug")
        return {
            "success": LoggedIn,
            "session": self.Prefix,
            "logged_in": State.get("LoggedIn"),
            "detail": State.get("Detail"),
            "claude_exit_status": ExitStatus,
            "claude_output": Answer[-1000:],
            "hint": (
                "Angemeldet. Ein kurzer Testjob bestätigt, dass Aufträge wieder laufen."
                if LoggedIn else
                f"Anmeldung nicht bestätigt. Der Vorgang ist geschlossen; für einen neuen Versuch {self.Prefix}_Login ohne Code aufrufen."
            ),
        }


# ── MCP SDK 2.x: Fehlermeldungen sichtbar machen ─────────────────────────────
# Ohne diesen Wrapper sieht das Modell bei normalen Ausnahmen nur
# "Error executing tool <name>" statt der eigentlichen Ursache.

def VisibleErrors(Function):
    if inspect.iscoroutinefunction(Function):
        @functools.wraps(Function)
        async def Wrapper(*Args, **Kwargs):
            try:
                return await Function(*Args, **Kwargs)
            except (ToolError, MCPError):
                raise
            except Exception as Error:
                raise ToolError(str(Error) or type(Error).__name__) from Error
    else:
        @functools.wraps(Function)
        def Wrapper(*Args, **Kwargs):
            try:
                return Function(*Args, **Kwargs)
            except (ToolError, MCPError):
                raise
            except Exception as Error:
                raise ToolError(str(Error) or type(Error).__name__) from Error
    return Wrapper


# ── Werkzeuge je Sitzung ─────────────────────────────────────────────────────

def RegisterSessionTools(Server: MCPServer, Runtime: SessionRuntime) -> list[str]:
    S = Runtime.Session
    Machine = (
        f"Session '{S.Prefix}': {S.Description} "
        f"({'Windows' if S.Os == 'windows' else 'Linux'} machine"
        f"{', Visual Studio IDE bridge via --ide' if S.Ide else ''})."
    )

    async def StartTask(Prompt: str, Model: str = "", ResumeSessionId: str = "", AllowedTools: str = "",
                        PermissionMode: str = "bypassPermissions") -> dict:
        return await Runtime.StartTask(Prompt, Model, ResumeSessionId, AllowedTools, PermissionMode)

    async def GetJobStatus(JobId: str) -> dict:
        return await Runtime.GetJobStatus(JobId)

    async def GetJobLog(JobId: str, TailLines: int = 200) -> dict:
        return await Runtime.GetJobLog(JobId, TailLines)

    async def ListJobs() -> dict:
        return await Runtime.ListJobs()

    async def StopTask(JobId: str) -> dict:
        return await Runtime.StopTask(JobId)

    async def Login(Code: str = "") -> dict:
        return await Runtime.Login.Handle(Code)

    async def CheckLogin() -> dict:
        State = await Runtime.CheckLogin()
        return {"success": True, "session": S.Prefix, "logged_in": State["LoggedIn"],
                "checked_at": State["CheckedAt"], "detail": State["Detail"]}

    Definitions = [
        ("StartTask", StartTask,
         f"{Machine} Start a headless Claude Code job (claude -p) on this machine. "
         "Prompt: the task for Claude Code (sent via stdin). "
         "Model: optional --model value (e.g. 'sonnet', 'opus', 'claude-haiku-4-5'); empty = default model of the account. "
         "ResumeSessionId: optional session_id from GetJobStatus of a finished job to continue that conversation. "
         "AllowedTools: optional comma-separated allowlist for --allowedTools. "
         "PermissionMode: default 'bypassPermissions' because headless jobs cannot answer permission prompts. "
         f"Returns job_id; then poll {S.Prefix}_GetJobStatus until DONE, LOST or STOPPED."),
        ("GetJobStatus", GetJobStatus,
         f"{Machine} State of a job: RUNNING, DONE (exit_code, session_id for resume), STOPPED, or LOST "
         "(process vanished without result, e.g. VM restart). login_error=true means Claude Code is not logged in."),
        ("GetJobLog", GetJobLog,
         f"{Machine} Read the stream-json output of a job. TailLines: last N lines (default 200, 0 = whole log, max 200000 bytes)."),
        ("ListJobs", ListJobs,
         f"{Machine} List the jobs of this session (newest first; survives add-on restarts)."),
        ("StopTask", StopTask,
         f"{Machine} Stop a running job (kills its process tree) and mark it STOPPED."),
        ("CheckLogin", CheckLogin,
         f"{Machine} Check now whether Claude Code on this machine is logged in. logged_in is true, false or null "
         "(null = unknown, e.g. machine unreachable; see detail). If false, Home Assistant shows a notification."),
        ("Login", Login,
         f"{Machine} Log Claude Code on this machine in to the owner's Claude account, strictly in two steps. "
         "Step 1: call WITHOUT Code -> returns login_url (valid 5 minutes); give it to the user. "
         "Step 2: the user opens the link, signs in and copies the code shown; call again ONCE with Code=<that code>. "
         "Rejected: a second call without Code while a login is pending, a Code without a pending login, and a second Code. "
         "Without a Code within 5 minutes the login is aborted and must be requested again."),
    ]
    Names = []
    for Suffix, Function, Description in Definitions:
        Name = f"{S.Prefix}_{Suffix}"
        Server.add_tool(VisibleErrors(Function), name=Name, description=Description)
        Names.append(Name)
    return Names


# ── Token-Prüfung ────────────────────────────────────────────────────────────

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


# ── Start ────────────────────────────────────────────────────────────────────

def LoadAndValidate() -> list[SessionConfig]:
    try:
        Raw = json.loads(OptionsFile.read_text())
    except Exception as Error:
        Log.error("Konfiguration %s nicht lesbar: %s", OptionsFile, Error)
        return []
    Sessions, Errors, Warnings = ValidateOptions(Raw)
    for Warning_ in Warnings:
        Log.warning(Warning_)
    if Errors:
        Log.error("Konfiguration fehlerhaft – das Add-on startet NICHT. Bitte in der Konfiguration korrigieren:")
        for Error in Errors:
            Log.error("  - %s", Error)
        return []
    return Sessions


class GracefulServer(uvicorn.Server):
    """Schließt beim Herunterfahren offene Anmeldevorgänge.

    uvicorn löst nach dem eigenen Herunterfahren das Beenden-Signal erneut aus; Code nach
    serve() läuft dann nicht mehr. Deshalb geschieht das Aufräumen hier in shutdown().
    """

    def __init__(self, Config: uvicorn.Config, Runtimes: list[SessionRuntime]):
        super().__init__(Config)
        self.Runtimes = Runtimes

    async def shutdown(self, sockets=None) -> None:
        # Offene Anmeldevorgänge sauber schließen, sonst bleibt unter Windows conhost.exe zurück.
        Closing = [R.Login.Close("Add-on wird beendet") for R in self.Runtimes if R.Login.IsOpen()]
        if Closing:
            try:
                await asyncio.wait_for(asyncio.gather(*Closing, return_exceptions=True), timeout=8)
            except Exception as Error:
                Log.warning("Anmeldevorgänge beim Beenden nicht vollständig geschlossen: %s", Error)
        await super().shutdown(sockets=sockets)


async def Main(Sessions: list[SessionConfig]) -> None:
    global Registry
    Registry = JobRegistry(JobsFile)
    Server = MCPServer(
        version=Version,
        name=ServerName,
        instructions=(
            "Starts and monitors headless Claude Code jobs (claude -p) on the owner's machines. "
            "Each machine has its own fixed tool group named <Session>_StartTask, _GetJobStatus, _GetJobLog, "
            "_ListJobs, _StopTask, _CheckLogin and _Login. Pick the group by its description; there is no target parameter. "
            "Sessions: " + "; ".join(f"{S.Prefix} = {S.Description}" for S in Sessions if S.Enabled)
        ),
    )
    Runtimes: list[SessionRuntime] = []
    for S in Sessions:
        if not S.Enabled:
            Log.info("[%s] deaktiviert – keine Werkzeuge.", S.Prefix)
            continue
        KeyFile = EnsureKey(S)
        Runtime = SessionRuntime(S, KeyFile)
        Names = RegisterSessionTools(Server, Runtime)
        Runtimes.append(Runtime)
        Pinned = NormalizeFingerprint(S.HostFingerprint) if S.HostFingerprint else Fingerprints.Get(S.Prefix, S.Host, S.Port)
        Log.info("[%s] %s %s@%s:%s, Arbeitsordner %s, Schlüssel %s, ide=%s, Host-Fingerabdruck: %s",
                 S.Prefix, S.Os, S.User, S.Host, S.Port, S.WorkspacePath, KeyFile, S.Ide,
                 Pinned or "noch keiner (wird beim ersten Verbinden übernommen)")
        Log.info("[%s] Werkzeuge: %s", S.Prefix, ", ".join(Names))

    App = Server.streamable_http_app(
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        host="0.0.0.0",
    )
    App.add_middleware(TokenAuthMiddleware)
    Log.info("%s v%s auf Port %s, Token-Prüfung %s", ServerName, Version, ListenPort, "an" if Token else "aus")

    UvicornServer = GracefulServer(uvicorn.Config(App, host="0.0.0.0", port=ListenPort, log_level="warning"), Runtimes)
    # Jede Sitzung prüft unabhängig; versetzter Start, damit nicht alle VMs gleichzeitig angefragt werden.
    LoginTasks = [asyncio.create_task(R.LoginLoop(15 + 5 * Index)) for Index, R in enumerate(Runtimes)]
    try:
        await UvicornServer.serve()
    finally:
        for Task in LoginTasks:
            Task.cancel()


if __name__ == "__main__":
    ValidSessions = LoadAndValidate()
    if not ValidSessions:
        sys.exit(1)
    try:
        asyncio.run(Main(ValidSessions))
    except Exception as FatalError:
        Log.error("Start fehlgeschlagen: %s", FatalError)
        sys.exit(1)
