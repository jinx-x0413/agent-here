"""호스트 네트워크 자동 감지 — 사용자 수동 설정 없이 직접 A2A 주소 결정.

OS를 검사해 광고할 LAN 주소와 바인딩 주소를 자동으로 정한다:

- Mac/Windows/Linux 네이티브: 자기 LAN IP가 바인딩=광고 주소다.
- WSL mirrored 모드: WSL이 Windows 인터페이스를 공유하므로 lan_ip가
  곧 Windows LAN IP다. 포워딩이 필요 없다.
- WSL NAT 모드: lan_ip는 WSL 내부 주소라 LAN 상대가 닿지 못한다.
  Windows 호스트 LAN IP를 interop(powershell.exe, 관리자 권한 불필요)
  으로 자동 획득하고, 직접 리스너를 열 때 Windows 쪽 사용자 모드
  TCP 포워더를 자동으로 띄워 Windows IP:포트로 온 연결을 WSL
  리스너로 넘긴다. presence/등록에는 Windows IP 기반 https
  node_url과 그 서브넷 network_id를 공개하고, 인증서 SAN에
  Windows IP를 포함한다 (mTLS는 포워더를 그대로 통과한다).

수동 포트 포워딩(netsh 등)을 사용자에게 시키지 않는다. 포워더가
관리자 권한/방화벽 때문에 실패하면 호출자가 relay로 폴백하고
이유를 direct_error에 남긴다. AGENT_HERE_LAN_IP 수동 오버라이드는
남아 있지만 필수가 아니며, 기본 경로는 전부 자동이다.
"""
from __future__ import annotations

import ipaddress
import os
import platform
import re
import shutil
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

# Windows LAN IP 조회: 기본 게이트웨이가 있는 인터페이스만.
# 관리자 권한 없이 되는 읽기 전용 조회다.
_POWERSHELL_QUERY = (
    "Get-NetIPConfiguration | "
    "Where-Object { $_.IPv4DefaultGateway -ne $null } | "
    "ForEach-Object { $_.InterfaceAlias + '|' + "
    "($_.IPv4Address.IPAddress -join ',') }"
)
_POWERSHELL_CANDIDATES = (
    "powershell.exe",
    "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe",
)
_EXCLUDED_INTERFACE_HINTS = (
    "wsl", "vethernet", "hyper-v", "default switch", "loopback",
    "docker", "vmware", "virtualbox", "tailscale", "zerotier",
)
_DISCOVERY_CACHE_S = 30.0


@dataclass(frozen=True)
class HostNetwork:
    """직접 리스너 바인딩/광고 주소 결정 결과."""

    kind: str  # native | wsl-mirrored | wsl-nat | manual
    local_ip: Optional[str]       # 이 프로세스가 바인딩할 주소
    advertised_ip: Optional[str]  # 상대에게 공개할 주소
    windows_ip: Optional[str] = None
    error: Optional[str] = None

    @property
    def needs_forwarder(self) -> bool:
        return bool(
            self.kind == "wsl-nat" and self.windows_ip
            and self.local_ip and self.windows_ip != self.local_ip)


def is_wsl(env: Optional[Mapping[str, str]] = None,
           osrelease: Optional[str] = None,
           proc_version: Optional[str] = None) -> bool:
    """WSL 안에서 실행 중인가 (env 마커 + 커널 문자열)."""
    environ: Mapping[str, str] = env if env is not None else os.environ
    if environ.get("WSL_DISTRO_NAME") or environ.get("WSL_INTEROP"):
        return True
    if platform.system() != "Linux":
        return False
    texts = []
    for value, path in ((osrelease, "/proc/sys/kernel/osrelease"),
                        (proc_version, "/proc/version")):
        if value is not None:
            texts.append(value)
        else:
            try:
                texts.append(Path(path).read_text(
                    encoding="utf-8", errors="replace"))
            except Exception:
                pass
    joined = " ".join(texts).lower()
    return "microsoft" in joined or "wsl" in joined


def _usable_ipv4(value: str) -> Optional[str]:
    try:
        addr = ipaddress.ip_address(str(value).strip())
    except ValueError:
        return None
    if addr.version != 4 or addr.is_loopback or addr.is_link_local \
            or addr.is_unspecified or addr.is_multicast:
        return None
    return str(addr)


def parse_windows_lan_ips(output: str) -> list[str]:
    """powershell 조회 출력('인터페이스|IP,...' 줄들)에서 LAN IP 후보.

    WSL/vEthernet 등 가상 인터페이스와 링크로컬/루프백은 제외한다.
    '|' 없는 줄(ipconfig 류)은 IPv4 토큰만 건져 같은 필터를 적용한다.
    """
    candidates: list[str] = []
    for line in str(output or "").splitlines():
        text = line.strip()
        if not text:
            continue
        if "|" in text:
            alias, _, rest = text.partition("|")
            if any(hint in alias.lower()
                   for hint in _EXCLUDED_INTERFACE_HINTS):
                continue
            tokens = re.split(r"[,\s]+", rest)
        else:
            tokens = re.findall(r"\d+\.\d+\.\d+\.\d+", text)
        for token in tokens:
            ip = _usable_ipv4(token)
            if ip and ip not in candidates:
                candidates.append(ip)
    return candidates


def _default_runner(argv: list[str], timeout: float) -> str:
    completed = subprocess.run(
        argv, capture_output=True, text=True, timeout=timeout,
        stdin=subprocess.DEVNULL)
    if completed.returncode != 0:
        raise RuntimeError(
            f"{argv[0]} exited {completed.returncode}: "
            f"{(completed.stderr or '').strip()[:200]}")
    return completed.stdout or ""


_discovery_lock = threading.Lock()
_discovery_cache: dict[str, Any] = {"at": 0.0, "ip": None, "error": None}


def clear_discovery_cache() -> None:
    with _discovery_lock:
        _discovery_cache.update({"at": 0.0, "ip": None, "error": None})


def windows_host_lan_ip(
    runner: Optional[Callable[[list[str], float], str]] = None,
    *, timeout: float = 10.0, use_cache: bool = True,
) -> "tuple[Optional[str], Optional[str]]":
    """Windows 호스트 LAN IP를 interop으로 자동 획득한다. (ip, error)

    관리자 권한이 필요 없는 읽기 전용 PowerShell 조회만 쓴다.
    결과(실패 포함)는 짧게 캐시해 watcher 주기마다 powershell을
    띄우지 않는다.
    """
    now = time.monotonic()
    if use_cache and runner is None:
        with _discovery_lock:
            if now - float(_discovery_cache["at"]) < _DISCOVERY_CACHE_S:
                return _discovery_cache["ip"], _discovery_cache["error"]
    run = runner or _default_runner
    ip: Optional[str] = None
    error: Optional[str] = None
    exe = None
    for candidate in _POWERSHELL_CANDIDATES:
        if "/" in candidate:
            if Path(candidate).exists():
                exe = candidate
                break
        elif shutil.which(candidate):
            exe = candidate
            break
    if exe is None and runner is None:
        error = "powershell.exe interop을 찾을 수 없어 Windows LAN IP를 못 구했다"
    else:
        try:
            output = run(
                [exe or "powershell.exe", "-NoProfile", "-NonInteractive",
                 "-Command", _POWERSHELL_QUERY], timeout)
            candidates = parse_windows_lan_ips(output)
            if candidates:
                ip = candidates[0]
            else:
                error = "Windows LAN IP 후보가 없다 (게이트웨이 인터페이스 없음)"
        except Exception as exc:
            error = f"Windows LAN IP 조회 실패: {exc}"[:300]
    if use_cache and runner is None:
        with _discovery_lock:
            _discovery_cache.update(
                {"at": time.monotonic(), "ip": ip, "error": error})
    return ip, error



def cached_windows_ip() -> Optional[str]:
    """캐시가 신선할 때만 Windows IP (조회로 블로킹하지 않는다).

    /node/status처럼 짧은 타임아웃으로 조회되는 경로는 이걸 쓴다 —
    powershell 조회가 probe를 막아 노드가 죽은 것처럼 보이면 안 된다.
    """
    with _discovery_lock:
        if time.monotonic() - float(_discovery_cache["at"]) \
                < _DISCOVERY_CACHE_S:
            return _discovery_cache["ip"]
    return None


def detect_host_network(
    local_ip: Optional[str],
    env: Optional[Mapping[str, str]] = None,
    *, windows_ip: Any = ...,
    runner: Optional[Callable[[list[str], float], str]] = None,
) -> HostNetwork:
    """OS 검사로 바인딩/광고 주소를 정한다. 수동 설정은 필요 없다.

    local_ip는 sessions.lan_ip() 결과(수동 오버라이드 포함)다.
    windows_ip를 주입하면 조회 없이 그 값을 쓴다 (테스트용).
    """
    environ: Mapping[str, str] = env if env is not None else os.environ
    if (environ.get("AGENT_HERE_LAN_IP") or "").strip():
        # 수동 오버라이드는 escape hatch일 뿐, 기본 경로는 자동이다.
        return HostNetwork("manual", local_ip, local_ip)
    if not is_wsl(environ):
        return HostNetwork("native", local_ip, local_ip)
    if windows_ip is ...:
        win_ip, error = windows_host_lan_ip(runner=runner)
    else:
        win_ip, error = windows_ip, None
    if not win_ip:
        # Windows IP를 모르면 WSL 내부 주소를 광고해 봐야 상대가
        # 닿지 못한다. 광고 없이 relay로 떨어지게 한다.
        return HostNetwork("wsl-nat", local_ip, None,
                           error=error or "Windows LAN IP를 구하지 못했다")
    if local_ip and win_ip == local_ip:
        return HostNetwork("wsl-mirrored", local_ip, local_ip,
                           windows_ip=win_ip)
    return HostNetwork("wsl-nat", local_ip, win_ip, windows_ip=win_ip)


# --- Windows 사용자 모드 TCP 포워더 ---------------------------------------
#
# netsh portproxy는 관리자 권한이 필요해 쓰지 않는다. powershell.exe
# interop으로 .NET TcpListener 포워더를 사용자 권한으로 띄운다.
# 방화벽이 막으면 연결이 닿지 않으며, 호출자는 probe 실패를
# direct_error로 남기고 relay로 폴백한다 (수동 설정 요구 없음).
# 포워더는 stdin EOF(부모 종료)를 감시해 스스로 종료하므로 WSL
# 노드가 죽어도 Windows 쪽에 고아 리스너가 남지 않는다.

_FORWARDER_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$listenIp = [System.Net.IPAddress]::Parse($args[0])
$listenPort = [int]$args[1]
$targetIp = $args[2]
$targetPort = [int]$args[3]
$listener = [System.Net.Sockets.TcpListener]::new($listenIp, $listenPort)
$listener.Start()
$stdin = [Console]::OpenStandardInput()
$stdinBuf = New-Object byte[] 1
$stdinTask = $stdin.ReadAsync($stdinBuf, 0, 1)
$pairs = [System.Collections.ArrayList]::new()
try {
  while ($true) {
    if ($stdinTask.IsCompleted) { break }
    if (-not $listener.Pending()) {
      Start-Sleep -Milliseconds 100
      continue
    }
    $client = $listener.AcceptTcpClient()
    try {
      $target = [System.Net.Sockets.TcpClient]::new()
      $target.Connect($targetIp, $targetPort)
      $cs = $client.GetStream()
      $ts = $target.GetStream()
      $t1 = $cs.CopyToAsync($ts)
      $t2 = $ts.CopyToAsync($cs)
      [void]$pairs.Add(@($client, $target, $t1, $t2))
    } catch {
      try { $client.Close() } catch {}
    }
    for ($i = $pairs.Count - 1; $i -ge 0; $i--) {
      $p = $pairs[$i]
      if ($p[2].IsCompleted -and $p[3].IsCompleted) {
        try { $p[0].Close() } catch {}
        try { $p[1].Close() } catch {}
        $pairs.RemoveAt($i)
      }
    }
  }
} finally {
  try { $listener.Stop() } catch {}
}
"""


def forwarder_command(listen_ip: str, listen_port: int,
                      target_ip: str, target_port: int,
                      exe: Optional[str] = None) -> list[str]:
    """포워더 실행 argv. netsh/관리자 권한 경로를 쓰지 않는다."""
    if exe is None:
        exe = "powershell.exe"
        for candidate in _POWERSHELL_CANDIDATES:
            if "/" in candidate:
                if Path(candidate).exists():
                    exe = candidate
                    break
            elif shutil.which(candidate):
                exe = candidate
                break
    return [exe, "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-Command", _FORWARDER_SCRIPT,
            str(listen_ip), str(int(listen_port)),
            str(target_ip), str(int(target_port))]


class WindowsForwarder:
    """Windows IP:포트 -> WSL 리스너 TCP 포워더 프로세스 수명 관리."""

    def __init__(self, listen_ip: str, listen_port: int,
                 target_ip: str, target_port: int, *,
                 popen: Optional[Callable[..., Any]] = None) -> None:
        self.listen_ip = listen_ip
        self.listen_port = int(listen_port)
        self.target_ip = target_ip
        self.target_port = int(target_port)
        self._popen = popen or subprocess.Popen
        self.proc: Any = None
        self.error: Optional[str] = None

    @property
    def key(self) -> tuple:
        return (self.listen_ip, self.listen_port,
                self.target_ip, self.target_port)

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, *, grace_s: float = 2.0) -> bool:
        """포워더를 띄우고 바인딩 성공을 짧게 확인한다.

        이미 떠 있으면 중복 실행하지 않는다. 바인딩/방화벽 문제로
        곧바로 죽으면 error를 남기고 False (호출자는 relay 폴백).
        """
        if self.running():
            return True
        self.error = None
        try:
            self.proc = self._popen(
                forwarder_command(self.listen_ip, self.listen_port,
                                  self.target_ip, self.target_port),
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, text=True)
        except Exception as exc:
            self.error = f"Windows 포워더 실행 실패: {exc}"[:300]
            self.proc = None
            return False
        deadline = time.monotonic() + grace_s
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                detail = ""
                try:
                    detail = (self.proc.stderr.read() or "").strip()
                except Exception:
                    pass
                self.error = (
                    "Windows 포워더가 시작 직후 종료됐다 "
                    f"(exit {self.proc.returncode})"
                    + (f": {detail[:200]}" if detail else "")
                    + " — 방화벽/포트 점유 가능성, relay로 폴백한다")
                self.proc = None
                return False
            # 실제로 받아주는지 probe한다 (TCP 연결만, TLS 아님).
            try:
                with socket.create_connection(
                        (self.listen_ip, self.listen_port), timeout=0.5):
                    return True
            except OSError:
                time.sleep(0.1)
        self.error = (
            "Windows 포워더가 연결을 받지 못한다 (방화벽 차단 가능성) "
            "— relay로 폴백한다")
        self.stop()
        return False

    def stop(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()  # 포워더가 EOF를 보고 스스로 종료
        except Exception:
            pass
        try:
            proc.wait(timeout=2.0)
            return
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
