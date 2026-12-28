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
    _iphlpapi.ConvertInterfaceIndexToLuid.argtypes = [wintypes.ULONG, ctypes.POINTER(ctypes.c_ulonglong)]
    _iphlpapi.ConvertInterfaceIndexToLuid.restype = wintypes.DWORD
    _iphlpapi.ConvertInterfaceLuidToAlias.argtypes = [ctypes.POINTER(ctypes.c_ulonglong), wintypes.LPWSTR,
                                                      ctypes.c_size_t]
    _iphlpapi.ConvertInterfaceLuidToAlias.restype = wintypes.DWORD
    _kernel32.GetTickCount64.restype = ctypes.c_ulonglong
    _kernel32.GetLogicalDrives.restype = wintypes.DWORD
    _kernel32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    _kernel32.GetDriveTypeW.restype = wintypes.UINT
    _kernel32.SetThreadErrorMode.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.SetThreadErrorMode.restype = wintypes.BOOL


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


def porta_livre(endereco, porta):
    """True se um servidor conseguiria escutar em endereco:porta agora."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as teste:
        # No Windows, SO_REUSEADDR dividiria uma porta em uso; a exclusiva e a mesma que o painel pede
        teste.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE if WINDOWS else socket.SO_REUSEADDR, 1)
        try:
            teste.bind((endereco, porta))
        except OSError:
            return False
    return True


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
    """(ip, prefixo, gateway) da interface que leva a internet, ou None."""
    for endereco in enderecos_locais():
        if endereco["principal"] and endereco["gateway"]:
            return endereco["ip"], str(endereco["prefixo"]), endereco["gateway"]
    return None


def enderecos_locais():
    """Todos os IPv4 deste computador, um por item (a mesma placa pode ter varios):

    {"ip", "prefixo" (int), "rede", "adaptador", "gateway" (o da rede do IP, ou ""),
     "principal" (placa da rota padrao)}. A placa principal vem primeiro e, nela, o IP
    da rede do gateway. Fica de fora loopback e 169.254. Lista vazia se nao der para ler.
    """
    try:
        return montar_enderecos(_adaptadores_windows() if WINDOWS else _adaptadores_linux())
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
        return []


def montar_enderecos(adaptadores):
    """[{"nome", "ips": [(ip, prefixo ou mascara)], "gateways": [ip], "principal": bool}] -> enderecos.

    Sem placa marcada como principal, vale a primeira que tem gateway numa das suas redes.
    """
    import ipaddress
    enderecos = []
    for ordem, adaptador in enumerate(adaptadores):
        for ip, prefixo in adaptador["ips"]:
            try:
                interface = ipaddress.IPv4Interface("%s/%s" % (ip, prefixo))
            except ValueError:
                continue
            if interface.ip.is_loopback or interface.ip.is_link_local or interface.ip.is_unspecified:
                continue
            gateway = ""
            for candidato in adaptador["gateways"]:
                try:
                    if ipaddress.IPv4Address(candidato) in interface.network and candidato != str(interface.ip):
                        gateway = candidato
                        break
                except ValueError:
                    continue
            enderecos.append({"ip": str(interface.ip), "prefixo": interface.network.prefixlen,
                              "rede": str(interface.network), "adaptador": adaptador["nome"],
                              "gateway": gateway, "principal": bool(adaptador.get("principal")), "_ordem": ordem})
    if not any(e["principal"] for e in enderecos):
        primeira = next((e["_ordem"] for e in enderecos if e["gateway"]), None)
        for endereco in enderecos:
            endereco["principal"] = endereco["_ordem"] == primeira
    enderecos.sort(key=lambda e: (not e["principal"], e["_ordem"], not e["gateway"]))
    for endereco in enderecos:
        del endereco["_ordem"]
    return enderecos


def _adaptadores_linux():
    import json

    def consultar(*args):
        return json.loads(executar(["ip", "-j", "-4"] + list(args), 10).stdout or b"[]")
    gateways = {}
    for rota in consultar("route", "show", "default"):
        if rota.get("gateway") and rota.get("dev"):
            gateways.setdefault(rota["dev"], []).append(rota["gateway"])
    principal = next(iter(gateways), None)   # a primeira rota padrao e a de menor metrica
    adaptadores = []
    for interface in consultar("addr", "show"):
        nome = interface.get("ifname", "")
        if interface.get("link_type") == "loopback" or "LOOPBACK" in interface.get("flags", []):
            continue
        ips = [(e["local"], e["prefixlen"]) for e in interface.get("addr_info", [])
               if e.get("family", "inet") == "inet" and "local" in e]
        if ips:
            adaptadores.append({"nome": nome, "ips": ips, "gateways": gateways.get(nome, []),
                                "principal": nome == principal})
    return adaptadores


def _apelido_windows(indice):
    """Nome da placa como aparece no Windows ("Ethernet", "Wi-Fi"), ou "" se nao der."""
    luid = ctypes.c_ulonglong(0)
    if _iphlpapi.ConvertInterfaceIndexToLuid(indice, ctypes.byref(luid)) != 0:
        return ""
    nome = ctypes.create_unicode_buffer(257)
    if _iphlpapi.ConvertInterfaceLuidToAlias(ctypes.byref(luid), nome, len(nome)) != 0:
        return ""
    return nome.value


def _adaptadores_windows():
    """GetAdaptersInfo: cada placa com todos os seus IPv4 (os adicionais tambem)."""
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
    for _ in range(5):   # a lista pode crescer entre uma chamada e outra
        buffer = ctypes.create_string_buffer(max(tamanho.value, 1))
        codigo = _iphlpapi.GetAdaptersInfo(buffer if tamanho.value else None, ctypes.byref(tamanho))
        if codigo == 0 and tamanho.value:
            break
        if codigo == 232:   # ERROR_NO_DATA: nenhuma placa
            return []
        if codigo != 111:   # ERROR_BUFFER_OVERFLOW: tenta de novo com o tamanho pedido
            raise OSError("GetAdaptersInfo falhou (codigo %d)" % codigo)
    else:
        raise OSError("GetAdaptersInfo: a lista de placas nao parou de mudar")
    melhor = wintypes.DWORD(0)
    if _iphlpapi.GetBestInterface(struct.unpack("<L", socket.inet_aton("8.8.8.8"))[0], ctypes.byref(melhor)):
        melhor.value = 0   # sem rota para a internet: montar_enderecos escolhe pela placa com gateway
    adaptadores = []
    no = ctypes.cast(buffer, ctypes.POINTER(Adaptador))
    while no:
        adaptador = no.contents
        nome = _apelido_windows(adaptador.indice) or adaptador.descricao.decode("mbcs", "replace")
        adaptadores.append({
            "nome": nome, "ips": list(textos(adaptador.ips)),
            "gateways": [g for g, _ in textos(adaptador.gateways) if g and g != "0.0.0.0"],
            "principal": bool(melhor.value) and adaptador.indice == melhor.value})
        no = adaptador.proximo
    return adaptadores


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
    if not WINDOWS:
        uso = shutil.disk_usage(particao)
        return uso.total, uso.used, uso.free
    # Leitor de cartao vazio: sem isto o Windows pode abrir a janela "insira um disco"
    anterior = wintypes.DWORD(0)
    _kernel32.SetThreadErrorMode(0x0001, ctypes.byref(anterior))   # SEM_FAILCRITICALERRORS
    try:
        uso = shutil.disk_usage(particao)
    finally:
        _kernel32.SetThreadErrorMode(anterior.value, None)
    return uso.total, uso.used, uso.free


# Sistemas de arquivos de disco de verdade (fora: proc, tmpfs, overlay, squashfs dos snaps...)
_FS_DE_DISCO = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "jfs", "reiserfs", "vfat", "exfat",
                "ntfs", "ntfs3", "fuseblk", "hfsplus", "nfs", "nfs4", "cifs", "smb3"}


def interpretar_montagens(texto):
    """/proc/mounts -> pontos de montagem de discos, sem os de servico e um por dispositivo.

    O mesmo dispositivo montado em mais de um lugar (bind, subvolume) tem o mesmo espaco: fica o primeiro.
    """
    pontos, vistos = [], set()
    for linha in texto.splitlines():
        partes = linha.split()
        if len(partes) < 3 or partes[2] not in _FS_DE_DISCO or partes[0].startswith("/dev/loop"):
            continue
        ponto = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), partes[1])   # \040 = espaco
        if ponto.startswith(("/snap/", "/run/", "/var/lib/docker/", "/boot/efi")) or partes[0] in vistos:
            continue
        vistos.add(partes[0])
        pontos.append(ponto)
    return pontos


def unidades_disco():
    """[(unidade ou ponto de montagem, total em bytes)] que da para ler agora, sem limite de quantidade."""
    if WINDOWS:
        mascara = _kernel32.GetLogicalDrives()
        # 2 removivel, 3 fixa, 4 de rede, 6 RAM disk (fora: 5 CD/DVD e 1 sem raiz)
        candidatas = ["%s:\\" % chr(65 + i) for i in range(26)
                      if mascara & (1 << i) and _kernel32.GetDriveTypeW("%s:\\" % chr(65 + i)) in (2, 3, 4, 6)]
    else:
        try:
            with open("/proc/mounts", "r", encoding="utf-8", errors="replace") as arquivo:
                candidatas = interpretar_montagens(arquivo.read())
        except OSError:
            candidatas = particoes_padrao()
    unidades = []
    for unidade in candidatas:
        try:
            total = uso_disco(unidade)[0]
        except OSError:
            continue   # sem midia, desmontada ou sem permissao
        if total:
            unidades.append((unidade, total))
    return unidades
