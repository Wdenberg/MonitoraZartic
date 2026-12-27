# -*- coding: utf-8 -*-
"""
Configuracao centralizada do Monitor de Rede.

Todos os scripts (agente, API, CLI e exportador) leem a configuracao daqui,
para que um valor (ex.: LIMITE_LATENCIA) seja alterado em um unico lugar.

Ordem de precedencia (da menor para a maior):
    valor padrao < config.json < variavel de ambiente / .env < ajustes.json (painel)
    < argumento de CLI

Nenhum segredo (token do Telegram, senha do dashboard) tem valor padrao no
codigo: eles DEVEM vir do .env (ou do ambiente do systemd).
"""

import ipaddress
import json
import os
import re
import urllib.parse
from dataclasses import dataclass, field, fields
from typing import Dict, List, Optional, Tuple

from . import plataforma
from .geo import extrair_coordenadas

# Raiz do projeto = pasta acima deste pacote (ex.: /opt/monitor-rede)
RAIZ_PROJETO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Protecao contra varrer redes enormes por engano (ex.: /16 = 65 mil IPs)
MAX_IPS_VARREDURA = 4096


# ---------------------------------------------------------------------------
# Carregamento do .env
# ---------------------------------------------------------------------------

def _carregar_dotenv_simples(caminho):
    """Carrega KEY=VALOR de um arquivo .env sem dependencias externas.

    Nao sobrescreve variaveis que ja existem no ambiente (ex.: definidas pelo
    systemd via EnvironmentFile).
    """
    try:
        with open(caminho, "r", encoding="utf-8") as arquivo:
            for linha in arquivo:
                linha = linha.strip()
                if not linha or linha.startswith("#") or "=" not in linha:
                    continue
                if linha.startswith("export "):
                    linha = linha[len("export "):]
                chave, valor = linha.split("=", 1)
                valor = valor.strip()
                if len(valor) >= 2 and valor[0] == valor[-1] and valor[0] in "\"'":
                    valor = valor[1:-1]
                os.environ.setdefault(chave.strip(), valor)
    except FileNotFoundError:
        pass


def carregar_dotenv(caminho=None):
    """Carrega o .env da raiz do projeto (independe do diretorio atual)."""
    caminho = caminho or os.environ.get("MONITOR_ENV_FILE") or os.path.join(RAIZ_PROJETO, ".env")
    try:
        from dotenv import load_dotenv  # opcional
        load_dotenv(dotenv_path=caminho, override=False)
    except ImportError:
        _carregar_dotenv_simples(caminho)


# ---------------------------------------------------------------------------
# Conversores
# ---------------------------------------------------------------------------

def _lista(valor):
    if isinstance(valor, (list, tuple)):
        return [str(v).strip() for v in valor if str(v).strip()]
    return [item.strip() for item in str(valor or "").split(",") if item.strip()]


def parse_dispositivos(valor):
    """Converte 'IP=Nome,IP2=Nome2' (ou dict) em dict {ip: nome}."""
    if isinstance(valor, dict):
        return {str(k).strip(): str(v).strip() for k, v in valor.items()}
    resultado = {}
    for item in _lista(valor):
        if "=" not in item:
            continue
        ip, nome = item.split("=", 1)
        resultado[ip.strip()] = nome.strip()
    return resultado


def _alvos(valor):
    """Hosts/IPs para testar a internet; '0', 'nao' ou 'off' desliga."""
    itens = _lista(valor)
    if [i.lower() for i in itens] in (["0"], ["nao"], ["off"], ["false"]):
        return []
    for item in itens:
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9.-]*$", item):   # vira argumento do ping
            raise ValueError("alvo invalido: %s" % item)
    return itens


def _ips_proxy(valor):
    return [str(ipaddress.ip_address(item)) for item in _lista(valor)]


def _bool(valor):
    return str(valor).strip().lower() in ("1", "true", "sim", "yes", "on")


def _zoom_max(valor):
    numero = int(valor)
    if not 1 <= numero <= 22:
        raise ValueError("zoom maximo deve estar entre 1 e 22")
    return numero


def _url_tiles(valor):
    """Modelo de URL de tiles: precisa de {z}, {x} e {y}; http(s):// ou caminho local."""
    url = str(valor).strip()
    if not all(marcador in url for marcador in ("{z}", "{x}", "{y}")):
        raise ValueError("MAPA_TILE_URL precisa conter {z}, {x} e {y}")
    if not (re.match(r"^https?://[^/]+/", url, re.IGNORECASE) or url.startswith("/")):
        raise ValueError("MAPA_TILE_URL deve comecar com http://, https:// ou /")
    return url


def _url_http(valor):
    url = str(valor).strip()
    partes = urllib.parse.urlsplit(url)
    if partes.scheme not in ("http", "https") or not partes.netloc:
        raise ValueError("URL deve comecar com http:// ou https://")
    return url


def parse_centro(valor):
    """'lat,lng' (ou link do Google Maps, ou [lat, lng] no config.json) -> (lat, lng)."""
    if isinstance(valor, (list, tuple)) and len(valor) == 2:
        valor = "%s,%s" % tuple(valor)
    coordenadas = extrair_coordenadas(valor)
    if coordenadas is None:
        raise ValueError("use o formato lat,lng (ex.: -8.2861218,-34.9487207)")
    return coordenadas


# Chave (como aparece no .env / config.json) -> (atributo, conversor)
CAMPOS = {
    "BASE_DIR": ("base_dir", str),
    "DB_PATH": ("db_path", str),
    "REDES": ("redes", _lista),
    "GATEWAY": ("gateway", str),
    "SERVIDOR": ("servidor", str),
    "INTERNET_ALVOS": ("internet_alvos", _alvos),
    "INTERVALO": ("intervalo", int),
    "MAX_WORKERS": ("max_workers", int),
    "SEGUIR_MAC": ("seguir_mac", _bool),
    "LIMITE_LATENCIA": ("limite_latencia", float),
    "FALHAS_PARA_OFFLINE": ("falhas_para_offline", int),
    "LEITURAS_INSTABILIDADE": ("leituras_instabilidade", int),
    "SMART_INTERVALO": ("smart_intervalo", int),
    "SMART_TEMP_MAX": ("smart_temp_max", float),
    "SMART_ALERTA_COOLDOWN": ("smart_alerta_cooldown", float),
    "RETENCAO_DIAS": ("retencao_dias", int),
    "RETENCAO_SMART_DIAS": ("retencao_smart_dias", int),
    "RETENCAO_EVENTOS_DIAS": ("retencao_eventos_dias", int),
    "BOT_TOKEN": ("bot_token", str),
    "CHAT_ID": ("chat_id", str),
    "TELEGRAM_ATIVO": ("telegram_ativo", _bool),
    "DISPOSITIVOS_CONHECIDOS": ("dispositivos_conhecidos", parse_dispositivos),
    "HOST_BIND": ("host_bind", str),
    "PORTA": ("porta", int),
    "PROXY_CONFIAVEL": ("proxy_confiavel", _ips_proxy),
    "DASH_USER": ("dash_user", str),
    "DASH_PASS": ("dash_pass", str),
    "PARTICOES": ("particoes", _lista),
    "CAMERA_USER": ("camera_user", str),
    "CAMERA_PASS": ("camera_pass", str),
    "SNAPSHOT_URL_PADRAO": ("snapshot_url_padrao", str),
    "DADOS_DIR": ("dados_dir", str),
    "MAPA_TILE_URL": ("mapa_tile_url", _url_tiles),
    "MAPA_TILE_ATRIBUICAO": ("mapa_tile_atribuicao", str),
    "MAPA_ZOOM_MAX": ("mapa_zoom_max", _zoom_max),
    "MAPA_CENTRO_PADRAO": ("mapa_centro_padrao", parse_centro),
    "NOMINATIM_URL": ("nominatim_url", _url_http),
    "NOMINATIM_ATIVO": ("nominatim_ativo", _bool),
    "NOMINATIM_CONTATO": ("nominatim_contato", str),
}


@dataclass
class Config:
    base_dir: str = RAIZ_PROJETO
    db_path: str = ""                      # vazio = <base_dir>/rede_monitor.db
    redes: List[str] = field(default_factory=lambda: ["192.168.1.0/24"])
    gateway: str = "192.168.1.1"
    servidor: str = "192.168.1.3"
    # Internet "no ar" = pelo menos um destes responde (ping ou TCP 443/53)
    internet_alvos: List[str] = field(default_factory=lambda: ["1.1.1.1", "8.8.8.8"])
    intervalo: int = 60
    max_workers: int = 50
    seguir_mac: bool = True                # DHCP: o cadastro acompanha o MAC para o IP novo
    limite_latencia: float = 200.0
    # Histerese: quantas leituras seguidas antes de mudar o estado/alertar
    falhas_para_offline: int = 3
    leituras_instabilidade: int = 3
    smart_intervalo: int = 600
    smart_temp_max: float = 70.0
    smart_alerta_cooldown: float = 3600.0
    retencao_dias: int = 7
    retencao_smart_dias: int = 30
    retencao_eventos_dias: int = 180
    bot_token: str = ""
    chat_id: str = ""
    telegram_ativo: bool = True
    dispositivos_conhecidos: Dict[str, str] = field(default_factory=dict)
    host_bind: str = "0.0.0.0"
    porta: int = 8081
    # Proxies cujo X-Forwarded-For e aceito para identificar o cliente
    proxy_confiavel: List[str] = field(default_factory=list)
    dash_user: str = "admin"
    dash_pass: str = ""
    particoes: List[str] = field(default_factory=plataforma.particoes_padrao)
    # Cameras (snapshot). {ip} e substituido pelo IP do dispositivo.
    camera_user: str = ""
    camera_pass: str = ""
    snapshot_url_padrao: str = "http://{ip}/ISAPI/Streaming/channels/101/picture"
    dados_dir: str = ""                    # vazio = <base_dir>/dados (plantas do mapa)
    # Mapa geografico (OpenStreetMap). A atribuicao e obrigatoria pela licenca (ODbL).
    mapa_tile_url: str = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
    mapa_tile_atribuicao: str = ('&copy; <a href="https://www.openstreetmap.org/copyright">'
                                 'OpenStreetMap</a> contributors')
    mapa_zoom_max: int = 19
    mapa_centro_padrao: Optional[Tuple[float, float]] = None   # (lat, lng) ou None
    nominatim_url: str = "https://nominatim.openstreetmap.org/search"
    nominatim_ativo: bool = True
    nominatim_contato: str = ""            # e-mail/URL no User-Agent (recomendado)
    avisos: List[str] = field(default_factory=list)
    origem: tuple = field(default=(None, None, True), repr=False)   # argumentos de carregar_config

    # ------------------------------------------------------------------
    @property
    def caminho_banco(self):
        return self.db_path or os.path.join(self.base_dir, "rede_monitor.db")

    @property
    def caminho_ajustes(self):
        return os.path.join(self.base_dir, "ajustes.json")

    def versao_ajustes(self):
        """Muda quando o painel salva; None se nada foi salvo."""
        try:
            info = os.stat(self.caminho_ajustes)
            return info.st_mtime_ns, info.st_ino
        except OSError:
            return None

    def recarregar(self):
        """Le tudo de novo e atualiza ESTE objeto (as threads guardam referencia a ele)."""
        nova = carregar_config(*self.origem)
        for campo in fields(self):
            setattr(self, campo.name, getattr(nova, campo.name))

    @property
    def pasta_dados(self):
        return self.dados_dir or os.path.join(self.base_dir, "dados")

    @property
    def telegram_configurado(self):
        return bool(self.telegram_ativo and self.bot_token and self.chat_id)

    def aplicar(self, valores, origem, vazio_limpa=False):
        """Aplica um dict {CHAVE: valor} validando tipos.

        Valor vazio e ignorado, ou volta ao padrao se vazio_limpa (o painel precisa
        poder apagar algo que esta no .env).
        """
        for chave, valor in (valores or {}).items():
            chave = str(chave).upper()
            if vazio_limpa and valor == "" and chave in CAMPOS:
                setattr(self, CAMPOS[chave][0], getattr(Config(), CAMPOS[chave][0]))
                continue
            if chave not in CAMPOS or valor is None or valor == "":
                continue
            atributo, conversor = CAMPOS[chave]
            try:
                setattr(self, atributo, conversor(valor))
            except (TypeError, ValueError):
                self.avisos.append("%s: valor invalido para %s (%r) - ignorado" % (origem, chave, valor))

    def _avisar(self, texto):
        if texto not in self.avisos:   # ips_monitorados() roda a cada varredura
            self.avisos.append(texto)

    def ips_monitorados(self):
        """Lista de IPs (str) de todas as redes configuradas, sem duplicatas."""
        ips = []
        vistos = set()
        for rede in self.redes:
            try:
                net = ipaddress.ip_network(rede, strict=False)
            except ValueError:
                self._avisar("Rede invalida ignorada: %s" % rede)
                continue
            hosts = [net.network_address] if net.num_addresses == 1 else net.hosts()
            for ip in hosts:
                texto = str(ip)
                if texto not in vistos:
                    vistos.add(texto)
                    ips.append(texto)
                if len(ips) >= MAX_IPS_VARREDURA:
                    self._avisar(
                        "Limite de %d IPs atingido; redes restantes ignoradas" % MAX_IPS_VARREDURA)
                    return ips
        return ips


def _legado(ambiente):
    """Compatibilidade com o .env antigo (REDE / PREFIXO / IP_INICIO / IP_FIM)."""
    valores = {}
    if ambiente.get("REDES"):
        return valores
    if ambiente.get("PREFIXO") and (ambiente.get("IP_INICIO") or ambiente.get("IP_FIM")):
        # Converte a faixa antiga em uma lista de /32 apenas se nao for a rede inteira
        prefixo = ambiente["PREFIXO"]
        try:
            inicio = int(ambiente.get("IP_INICIO") or 1)
            fim = int(ambiente.get("IP_FIM") or 254)
        except ValueError:
            inicio, fim = 1, 254
        if (inicio, fim) != (1, 254):
            valores["REDES"] = ["%s%d/32" % (prefixo, i) for i in range(inicio, fim + 1)]
            return valores
    if ambiente.get("REDE"):
        valores["REDES"] = ambiente["REDE"]
    return valores


# Caminhos nunca vem do ajustes.json: ele e gravado pela API, e o agente roda como root
SO_NO_ENV = ("BASE_DIR", "DB_PATH", "DADOS_DIR")


def ler_ajustes(caminho):
    """({CHAVE: valor}, aviso ou None) do arquivo gravado pelo painel."""
    try:
        with plataforma.tentar_arquivo(lambda: open(caminho, "r", encoding="utf-8")) as arquivo:
            dados = json.load(arquivo)
        if not isinstance(dados, dict):
            raise ValueError("formato inesperado")
        return {k: v for k, v in dados.items() if k in CAMPOS and k not in SO_NO_ENV}, None
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError) as erro:
        return {}, "ajustes.json ignorado (%s)" % erro


def carregar_config(cli=None, caminho_json=None, ler_env=True):
    """Monta a Config final respeitando a ordem de precedencia."""
    if ler_env:
        carregar_dotenv()
    cfg = Config()
    cfg.origem = (cli, caminho_json, ler_env)

    base_dir = os.environ.get("BASE_DIR") or (cli or {}).get("BASE_DIR") or cfg.base_dir
    caminho_json = caminho_json or os.path.join(base_dir, "config.json")
    try:
        with open(caminho_json, "r", encoding="utf-8") as arquivo:
            dados_json = json.load(arquivo)
        if "REDE" in dados_json and "REDES" not in dados_json:
            dados_json["REDES"] = dados_json["REDE"]
        cfg.aplicar(dados_json, "config.json")
    except FileNotFoundError:
        pass
    except json.JSONDecodeError as erro:
        cfg.avisos.append("config.json invalido (%s) - ignorado" % erro)

    ambiente = dict(os.environ)
    cfg.aplicar(_legado(ambiente), ".env (legado)")
    cfg.aplicar({k: v for k, v in ambiente.items() if k in CAMPOS}, "ambiente")
    cfg.aplicar({"BASE_DIR": (cli or {}).get("BASE_DIR")}, "linha de comando")   # onde esta o ajustes.json
    ajustes, aviso = ler_ajustes(cfg.caminho_ajustes)
    if aviso:
        cfg.avisos.append(aviso)
    cfg.aplicar(ajustes, "ajustes.json", vazio_limpa=True)
    cfg.aplicar(cli or {}, "linha de comando")
    if not cfg.ips_monitorados():   # tambem gera os avisos de rede invalida ja na partida
        cfg._avisar("Nenhuma rede valida em REDES: a varredura nao vai descobrir dispositivos")
    return cfg
