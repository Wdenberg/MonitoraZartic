# -*- coding: utf-8 -*-
"""O que muda entre Linux e Windows: ping, tabela ARP, metricas, discos e pastas.

No Windows usa a API do sistema (ctypes) em vez de ler a saida de comandos, que vem
traduzida conforme o idioma e custaria um processo por IP.
"""
import glob
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import time

WINDOWS = os.name == "nt"

if WINDOWS:
    import ctypes
    from ctypes import wintypes

    _iphlpapi = ctypes.WinDLL("iphlpapi", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _iphlpapi.IcmpCreateFile.restype = wintypes.HANDLE
    _iphlpapi.IcmpCloseHandle.argtypes = [wintypes.HANDLE]
    _iphlpapi.IcmpSendEcho.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_char_p, wintypes.WORD,
                                       ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
    _iphlpapi.IcmpSendEcho.restype = wintypes.DWORD
    _kernel32.GetTickCount64.restype = ctypes.c_ulonglong


# ---------------------------------------------------------------------------
# Pastas e processos
# ---------------------------------------------------------------------------

def pasta_programa():
    """Raiz dos arquivos do programa (dentro do .exe gerado pelo PyInstaller, a pasta dele)."""
    return getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def particoes_padrao():
    return [os.environ.get("SystemDrive", "C:") + "\\"] if WINDOWS else ["/"]


def executar(comando, timeout):
    """subprocess.run capturando a saida, sem abrir janela de console no Windows."""
    opcoes = {"creationflags": subprocess.CREATE_NO_WINDOW} if WINDOWS else {}
    return subprocess.run(comando, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, **opcoes)


def tentar_arquivo(funcao, tentativas=20, espera=0.05):
    """No Windows, abrir/trocar um arquivo falha se outro processo o usa naquele instante."""
    for restantes in range(tentativas - 1, -1, -1):
        try:
            return funcao()
        except PermissionError:
            if not WINDOWS or not restantes:
                raise
            time.sleep(espera)


# ---------------------------------------------------------------------------
# Rede
# ---------------------------------------------------------------------------

_RE_PING = re.compile(r"time[=<>]\s*([0-9]+(?:\.[0-9]+)?)\s*ms")
_RE_ARP = re.compile(r"^(\d{1,3}(?:\.\d{1,3}){3})\s+dev\s+\S+\s+lladdr\s+"
                     r"([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})")


def ping(ip):
    """(online, latencia_ms). Uma tentativa, com 1 s de espera."""
    return _ping_windows(ip) if WINDOWS else _ping_linux(ip)


def _ping_linux(ip):
    try:
        processo = executar(["ping", "-c", "1", "-W", "1", "-n", ip], 5)
    except Exception:
        return False, 0.0
    if processo.returncode != 0:
        return False, 0.0
    encontrado = _RE_PING.search(processo.stdout.decode("utf-8", errors="replace"))
    return True, float(encontrado.group(1)) if encontrado else 0.0


def _ping_windows(ip):
    try:
        destino = struct.unpack("<L", socket.inet_aton(socket.gethostbyname(ip)))[0]
    except OSError:
        return False, 0.0
    canal = _iphlpapi.IcmpCreateFile()
    if canal in (None, wintypes.HANDLE(-1).value):
        return False, 0.0
    try:
        resposta = ctypes.create_string_buffer(256)
        dados = b"monitor-rede"
        inicio = time.perf_counter()
        recebidas = _iphlpapi.IcmpSendEcho(canal, destino, dados, len(dados), None, resposta, len(resposta), 1000)
        medido = (time.perf_counter() - inicio) * 1000.0
    finally:
        _iphlpapi.IcmpCloseHandle(canal)
    if not recebidas:
        return False, 0.0
    # ICMP_ECHO_REPLY: endereco, status, tempo em ms. Status != 0 e, por exemplo, o
    # roteador avisando que o destino nao existe: nao conta como resposta.
    _, status, tempo = struct.unpack_from("<LLL", resposta.raw)
    if status != 0:
        return False, 0.0
    return True, float(tempo) if tempo else round(min(medido, 0.9), 3)


def tabela_arp():
    """{ip: MAC}. Lanca excecao se nao conseguir ler."""
    if WINDOWS:
        return _arp_windows()
    macs = {}
    for linha in executar(["ip", "neigh"], 10).stdout.decode("utf-8", errors="replace").splitlines():
        encontrado = _RE_ARP.match(linha.strip())
        if encontrado:
            macs[encontrado.group(1)] = encontrado.group(2).upper()
    return macs


def interpretar_tabela_ip(bruto):
    """MIB_IPNETTABLE (GetIpNetTable) -> {ip: MAC}, sem entradas invalidas, multicast e broadcast."""
    macs = {}
    for i in range(struct.unpack_from("<L", bruto)[0]):
        _, tamanho, fisico, ip, tipo = struct.unpack_from("<LL8s4sL", bruto, 4 + i * 24)
        if tipo == 2 or tamanho != 6 or fisico[0] & 1 or not any(fisico[:6]):
            continue
        macs[socket.inet_ntoa(ip)] = ":".join("%02X" % b for b in fisico[:6])
    return macs


def _arp_windows():
    tamanho = wintypes.ULONG(0)
    codigo = _iphlpapi.GetIpNetTable(None, ctypes.byref(tamanho), False)
    for _ in range(5):   # a tabela pode crescer entre uma chamada e outra
        if codigo == 232:   # ERROR_NO_DATA
            return {}
        if codigo not in (0, 122):   # 122 = ERROR_INSUFFICIENT_BUFFER
            break
        buffer = ctypes.create_string_buffer(max(tamanho.value, 4))
        codigo = _iphlpapi.GetIpNetTable(buffer, ctypes.byref(tamanho), False)
        if codigo == 0:
            return interpretar_tabela_ip(buffer.raw)
    raise OSError("GetIpNetTable falhou (codigo %d)" % codigo)


def interface_principal():
    """(ip, prefixo ou mascara, gateway) da interface que leva a internet, ou None."""
    return _interface_windows() if WINDOWS else _interface_linux()


def _interface_linux():
    import json

    def consultar(*args):
        return json.loads(executar(["ip", "-j", "-4"] + list(args), 10).stdout or b"[]")
    try:
        rota = next(r for r in consultar("route", "show", "default") if r.get("gateway"))
        enderecos = consultar("addr", "show", "dev", rota["dev"])[0]["addr_info"]
        return escolher_endereco([(e["local"], str(e["prefixlen"])) for e in enderecos], rota["gateway"])
    except (OSError, subprocess.SubprocessError, StopIteration, ValueError, KeyError, IndexError):
        return None


def escolher_endereco(enderecos, gateway):
    """O endereco (ip, prefixo/mascara) que esta na mesma rede do gateway."""
    import ipaddress
    for ip, prefixo in enderecos:
        try:
            if ipaddress.ip_address(gateway) in ipaddress.ip_interface("%s/%s" % (ip, prefixo)).network:
                return ip, prefixo, gateway
        except ValueError:
            continue
    return None


def _interface_windows():
    class Endereco(ctypes.Structure):
        pass
    Endereco._fields_ = [("proximo", ctypes.POINTER(Endereco)), ("ip", ctypes.c_char * 16),
                         ("mascara", ctypes.c_char * 16), ("contexto", wintypes.DWORD)]

    class Adaptador(ctypes.Structure):   # IP_ADAPTER_INFO
        pass
    Adaptador._fields_ = [
        ("proximo", ctypes.POINTER(Adaptador)), ("combo", wintypes.DWORD), ("nome", ctypes.c_char * 260),
        ("descricao", ctypes.c_char * 132), ("tam_mac", wintypes.UINT), ("mac", ctypes.c_ubyte * 8),
        ("indice", wintypes.DWORD), ("tipo", wintypes.UINT), ("dhcp", wintypes.UINT),
        ("ip_atual", ctypes.POINTER(Endereco)), ("ips", Endereco), ("gateways", Endereco)]

    def textos(no):
        while True:
            yield no.ip.decode("ascii", "replace"), no.mascara.decode("ascii", "replace")
            if not no.proximo:
                return
            no = no.proximo.contents

    tamanho = wintypes.ULONG(0)
    if _iphlpapi.GetAdaptersInfo(None, ctypes.byref(tamanho)) != 111 or not tamanho.value:
        return None
    buffer = ctypes.create_string_buffer(tamanho.value)
    if _iphlpapi.GetAdaptersInfo(buffer, ctypes.byref(tamanho)) != 0:
        return None
    melhor = wintypes.DWORD(0)
    _iphlpapi.GetBestInterface(struct.unpack("<L", socket.inet_aton("8.8.8.8"))[0], ctypes.byref(melhor))
    achados = []
    no = ctypes.cast(buffer, ctypes.POINTER(Adaptador))
    while no:
        adaptador = no.contents
        for gateway, _ in textos(adaptador.gateways):
            if gateway and gateway != "0.0.0.0":
                achado = escolher_endereco(list(textos(adaptador.ips)), gateway)
                if achado:
                    achados.append((adaptador.indice != melhor.value, achado))
        no = adaptador.proximo
    return min(achados)[1] if achados else None


# ---------------------------------------------------------------------------
# Metricas do servidor
# ---------------------------------------------------------------------------

def tempos_cpu():
    """(total, ocioso) acumulados, em qualquer unidade: so a diferenca interessa."""
    if WINDOWS:
        ocioso, kernel, usuario = (ctypes.c_ulonglong() for _ in range(3))
        if not _kernel32.GetSystemTimes(ctypes.byref(ocioso), ctypes.byref(kernel), ctypes.byref(usuario)):
            raise OSError("GetSystemTimes falhou")
        return kernel.value + usuario.value, ocioso.value   # kernel ja inclui o ocioso
    with open("/proc/stat", "r", encoding="utf-8") as arquivo:
        numeros = [int(x) for x in arquivo.readline().split()[1:8]]
    return sum(numeros), numeros[3] + numeros[4]


def memoria():
    """(total, livre, disponivel) em bytes; zeros se nao der para ler."""
    if WINDOWS:
        class Estado(ctypes.Structure):   # MEMORYSTATUSEX
            _fields_ = [("tamanho", wintypes.DWORD), ("carga", wintypes.DWORD)] + [
                (nome, ctypes.c_ulonglong) for nome in
                ("total", "disponivel", "pag_total", "pag_livre", "virt_total", "virt_livre", "virt_ext")]
        estado = Estado(tamanho=ctypes.sizeof(Estado))
        if not _kernel32.GlobalMemoryStatusEx(ctypes.byref(estado)):
            return 0, 0, 0
        return estado.total, estado.disponivel, estado.disponivel
    dados = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as arquivo:
            for linha in arquivo:
                chave, _, valor = linha.partition(":")
                partes = valor.split()
                if partes:
                    dados[chave] = int(partes[0]) * 1024
    except (OSError, ValueError):
        pass
    livre = dados.get("MemFree", 0)
    return dados.get("MemTotal", 0), livre, dados.get("MemAvailable", livre)


def uptime():
    if WINDOWS:
        return int(_kernel32.GetTickCount64() // 1000)
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as arquivo:
            return int(float(arquivo.read().split()[0]))
    except (OSError, ValueError):
        return 0


# ---------------------------------------------------------------------------
# Discos (S.M.A.R.T.)
# ---------------------------------------------------------------------------

def caminho_smartctl():
    """No Windows so aceita o smartctl instalado em Arquivos de Programas: o agente roda como SYSTEM."""
    if not WINDOWS:
        return "smartctl"
    for variavel in ("ProgramW6432", "ProgramFiles"):
        base = os.environ.get(variavel)
        if base:
            caminho = os.path.join(base, "smartmontools", "bin", "smartctl.exe")
            if os.path.isfile(caminho):
                return caminho
    return None


def listar_discos():
    if not WINDOWS:
        return sorted(set(glob.glob("/dev/sd[a-z]") + glob.glob("/dev/nvme[0-9]")
                          + glob.glob("/dev/nvme[0-9][0-9]")))
    smartctl = caminho_smartctl()
    if not smartctl:
        return []
    import json
    try:
        dados = json.loads(executar([smartctl, "--scan", "-j"], 30).stdout.decode("utf-8", errors="replace"))
        return sorted({d["name"] for d in dados.get("devices", [])})
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return []


def uso_disco(particao):
    """(total, usada, livre) em bytes. Lanca OSError se nao estiver montada."""
    uso = shutil.disk_usage(particao)
    return uso.total, uso.used, uso.free
