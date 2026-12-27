#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
API JSON + servidor de arquivos estaticos do dashboard (somente stdlib).

Autenticacao: HTTP Basic com DASH_USER / DASH_PASS do .env (obrigatorio).
Requisicoes que alteram dados (POST/PUT/DELETE) exigem o cabecalho
"X-Monitor: 1" (protecao contra CSRF: outro site nao consegue envia-lo).

Endpoints (GET):
    /api/config                    parametros uteis ao frontend
    /api/dispositivos              lista de dispositivos
    /api/dispositivos/<ip>         um dispositivo
    /api/eventos?limite=N          ultimos eventos (padrao 50, max 1000)
    /api/agente                    sinal de vida do agente (ultima varredura)
    /api/metricas                  CPU, memoria, armazenamento, uptime
    /api/discos                    ultimo estado S.M.A.R.T. por disco
    /api/latencia?ip=&horas=       serie de latencia (1 a 168 h)
    /api/export/<tipo>?formato=    tipo: dispositivos|eventos|discos|latencia
    /api/export/pontos?formato=kml|csv|json&mapa_id=N   pontos dos mapas geograficos
    /api/mapas                     mapas (plantas e geograficos) + pontos posicionados
    /api/mapas/<id>/imagem         imagem da planta (404 para mapa geografico)
    /api/camera/<ip>/snapshot      JPEG ao vivo da camera (proxy)
    /api/geocodificar?q=texto      endereco -> coordenadas (proxy do Nominatim, com cache)
    /api/configuracoes             configuracoes editaveis (senhas nunca sao devolvidas)
Alteracao:
    PUT    /api/configuracoes              {valores: {CHAVE: valor}, senha_atual}
    POST   /api/dispositivos               cria dispositivo manual
    PUT    /api/dispositivos/<ip>          edita dispositivo
    DELETE /api/dispositivos/<ip>          remove dispositivo
    POST   /api/mapas?nome=...             envia planta (corpo = imagem)
    POST   /api/mapas  (application/json)  {"tipo":"osm","nome","centro_lat","centro_lng","zoom","endereco"}
    PUT    /api/mapas/<id>                 nome/ordem; no osm tambem centro_lat/centro_lng/zoom/endereco
    DELETE /api/mapas/<id>                 remove o mapa (e seus pontos)
    PUT    /api/pontos/<ip>                planta: {mapa_id, x, y} | osm: {mapa_id, lat, lng}
    DELETE /api/pontos/<ip>[?mapa_id=N]    tira do mapa N (sem mapa_id: de todos)
"""

import base64
import hmac
import ipaddress
import json
import math
import os
import platform
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Permite importar o pacote "monitor" da pasta acima
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from monitor import config as mconfig  # noqa: E402
from monitor import ajustes, db, exportacao, geo, plataforma  # noqa: E402

PASTA_ESTATICA = os.path.join(plataforma.pasta_programa(), "dashboard")
# Explicito: no Windows o mimetypes le o registro, que pode dizer que .js e texto
# puro, e com "nosniff" o navegador se recusaria a executa-lo
TIPOS_ARQUIVO = {".html": "text/html", ".css": "text/css", ".js": "application/javascript",
                 ".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp", ".svg": "image/svg+xml"}
RE_ESTATICO = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]*(/[A-Za-z0-9_-][A-Za-z0-9._-]*)*$")
CFG = mconfig.carregar_config()

MAX_CORPO_JSON = 64 * 1024
SENHAS_DE_EXEMPLO = ("troque-por-uma-senha-forte",)   # publicada no .env.example antigo
MAX_IMAGEM_PLANTA = 15 * 1024 * 1024
MAX_SNAPSHOT = 8 * 1024 * 1024
RE_MAC = re.compile(r"^([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$")


def montar_cabecalhos_seguranca(cfg):
    """Cabecalhos enviados em todas as respostas.

    - Referrer-Policy: a politica de tiles do OSM proibe esconder o Referer;
      strict-origin-when-cross-origin envia so a origem (nunca o caminho/consulta).
    - CSP: img-src libera o host dos tiles (derivado de MAPA_TILE_URL). O Leaflet
      usa estilos inline, por isso style-src continua com 'unsafe-inline'.
    """
    tiles = geo.origem_csp(cfg.mapa_tile_url)
    return {
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "strict-origin-when-cross-origin",
        "Content-Security-Policy": (
            "default-src 'self'; img-src 'self' data: blob:%s; style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
            "form-action 'self'" % ((" " + tiles) if tiles else "")),
    }


CABECALHOS_SEGURANCA = montar_cabecalhos_seguranca(CFG)


class ErroHttp(Exception):
    def __init__(self, codigo, mensagem):
        super().__init__(mensagem)
        self.codigo = codigo
        self.mensagem = mensagem


# ---------------------------------------------------------------------------
# Autenticacao + bloqueio de forca bruta
# ---------------------------------------------------------------------------

class ControleLogin:
    MAX_FALHAS = 10
    JANELA = 300      # segundos
    BLOQUEIO = 600    # segundos

    def __init__(self):
        self._falhas = {}
        self._bloqueados = {}
        self._trava = threading.Lock()

    def bloqueado(self, ip):
        with self._trava:
            ate = self._bloqueados.get(ip, 0)
            if ate and ate > time.time():
                return True
            self._bloqueados.pop(ip, None)
            return False

    def falhou(self, ip):
        agora = time.time()
        with self._trava:
            lista = [t for t in self._falhas.get(ip, []) if agora - t < self.JANELA]
            lista.append(agora)
            self._falhas[ip] = lista
            if len(lista) >= self.MAX_FALHAS:
                self._bloqueados[ip] = agora + self.BLOQUEIO
                self._falhas.pop(ip, None)
                return True
        return False

    def sucesso(self, ip):
        with self._trava:
            self._falhas.pop(ip, None)


CONTROLE_LOGIN = ControleLogin()


def ip_do_cliente(ip_conexao, encaminhado, proxies):
    """IP real do cliente. X-Forwarded-For so vale se a conexao vier de um proxy
    confiavel; usa o ultimo endereco (o que o proxy acrescentou), pois os
    anteriores podem ter sido forjados pelo cliente."""
    if ip_conexao not in proxies or not encaminhado:
        return ip_conexao
    try:
        return str(ipaddress.ip_address(encaminhado.split(",")[-1].strip()))
    except ValueError:
        return ip_conexao


def erro_senha(senha):
    """Motivo para recusar a DASH_PASS, ou None se for aceitavel."""
    if not senha or len(senha) < 8:
        return "Defina DASH_PASS no .env (minimo 8 caracteres) antes de iniciar a API."
    if senha in SENHAS_DE_EXEMPLO:
        return "DASH_PASS ainda e a senha de exemplo (publica). Troque-a no .env."
    return None


def credenciais_validas(cabecalho):
    if not cabecalho or not cabecalho.startswith("Basic "):
        return False
    try:
        usuario, _, senha = base64.b64decode(cabecalho[6:].strip()).decode("utf-8").partition(":")
    except (ValueError, UnicodeDecodeError):
        return False
    ok_usuario = hmac.compare_digest(usuario.encode(), CFG.dash_user.encode())
    ok_senha = hmac.compare_digest(senha.encode(), CFG.dash_pass.encode())
    return ok_usuario and ok_senha


# ---------------------------------------------------------------------------
# Metricas do servidor
# ---------------------------------------------------------------------------

def fmt_bytes(valor):
    valor = float(valor or 0)
    for unidade in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(valor) < 1024 or unidade == "TiB":
            return "%d B" % int(valor) if unidade == "B" else "%.1f %s" % (valor, unidade)
        valor /= 1024.0
    return "%.1f TiB" % valor


def ler_cpu():
    try:
        total1, ocioso1 = plataforma.tempos_cpu()
        time.sleep(0.25)
        total2, ocioso2 = plataforma.tempos_cpu()
        delta = total2 - total1
        percentual = 0.0 if delta <= 0 else (1.0 - (ocioso2 - ocioso1) / delta) * 100.0
        percentual = round(max(0.0, min(100.0, percentual)), 1)
    except (OSError, ValueError, IndexError):
        percentual = 0.0
    return {"percentual": percentual, "rotulo": "%.1f%%" % percentual}


def ler_memoria():
    total, livre, disponivel = plataforma.memoria()
    usada = max(0, total - disponivel)
    percentual = round(usada / total * 100.0, 1) if total else 0.0
    return {"total": total, "usada": usada, "livre": livre,
            "disponivel": disponivel, "percentual": percentual,
            "total_fmt": fmt_bytes(total), "usada_fmt": fmt_bytes(usada),
            "livre_fmt": fmt_bytes(livre), "rotulo": "%.1f%%" % percentual}


def ler_armazenamento(particao):
    total, usada, livre = plataforma.uso_disco(particao)
    percentual = round(usada / total * 100.0, 1) if total else 0.0
    return {"particao": particao, "total": total, "usada": usada, "livre": livre,
            "percentual": percentual, "total_fmt": fmt_bytes(total),
            "usada_fmt": fmt_bytes(usada), "livre_fmt": fmt_bytes(livre),
            "rotulo": "%.1f%%" % percentual}


def obter_metricas():
    armazenamento = []
    for particao in CFG.particoes:
        try:
            armazenamento.append(ler_armazenamento(particao))
        except OSError:
            continue  # particao nao montada
    return {"status": "online", "timestamp": db.agora(), "hostname": platform.node(),
            "ip_servidor": CFG.servidor, "uptime_segundos": plataforma.uptime(), "cpu": ler_cpu(),
            "memoria": ler_memoria(), "armazenamento": armazenamento}


# ---------------------------------------------------------------------------
# Snapshot de cameras (Hikvision ISAPI por padrao; Digest ou Basic)
# ---------------------------------------------------------------------------

_cache_snapshot = {}
_trava_snapshot = threading.Lock()


def url_snapshot(dispositivo):
    modelo = (dispositivo.get("snapshot_url") or CFG.snapshot_url_padrao or "").strip()
    url = modelo.replace("{ip}", dispositivo["ip"])
    partes = urllib.parse.urlsplit(url)
    if partes.scheme not in ("http", "https") or not partes.hostname:
        raise ErroHttp(400, "URL de snapshot invalida para este dispositivo")
    return url


def buscar_snapshot(dispositivo, usuario, senha):
    """Retorna (bytes, content_type). Cache de 1 s para varios espectadores."""
    ip = dispositivo["ip"]
    with _trava_snapshot:
        em_cache = _cache_snapshot.get(ip)
        if em_cache and time.time() - em_cache[0] < 1.0:
            return em_cache[1], em_cache[2]

    url = url_snapshot(dispositivo)
    gerenciador = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    if usuario:
        gerenciador.add_password(None, url, usuario, senha)
    abridor = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),  # cameras estao na LAN: nunca usar proxy do sistema
        urllib.request.HTTPDigestAuthHandler(gerenciador),
        urllib.request.HTTPBasicAuthHandler(gerenciador))
    try:
        with abridor.open(url, timeout=6) as resposta:
            tipo = (resposta.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            corpo = resposta.read(MAX_SNAPSHOT + 1)
    except urllib.error.HTTPError as erro:
        if erro.code == 401:
            raise ErroHttp(502, "Camera recusou usuario/senha (401)")
        raise ErroHttp(502, "Camera respondeu HTTP %d" % erro.code)
    except (urllib.error.URLError, OSError) as erro:
        raise ErroHttp(504, "Camera nao respondeu: %s" % getattr(erro, "reason", erro))
    if len(corpo) > MAX_SNAPSHOT:
        raise ErroHttp(502, "Imagem da camera muito grande")
    if not tipo.startswith("image/"):
        if corpo[:3] == b"\xff\xd8\xff":
            tipo = "image/jpeg"
        else:
            raise ErroHttp(502, "Camera nao devolveu uma imagem (verifique a URL de snapshot)")
    with _trava_snapshot:
        _cache_snapshot[ip] = (time.time(), corpo, tipo)
    return corpo, tipo


# ---------------------------------------------------------------------------
# Validacao de entrada
# ---------------------------------------------------------------------------

def validar_ip(texto):
    try:
        return str(ipaddress.IPv4Address(str(texto).strip()))
    except ValueError:
        raise ErroHttp(400, "IP invalido: %s" % texto)


def _texto(valor, campo, maximo):
    valor = "" if valor is None else str(valor).strip()
    if len(valor) > maximo:
        raise ErroHttp(400, "%s muito longo (max %d)" % (campo, maximo))
    return valor


def campos_dispositivo(dados):
    """Valida o JSON de criacao/edicao e devolve {coluna: valor}."""
    if not isinstance(dados, dict):
        raise ErroHttp(400, "JSON deve ser um objeto")
    campos = {}
    if "nome" in dados:
        campos["nome"] = _texto(dados["nome"], "nome", 64)
    if "mac" in dados:
        mac = _texto(dados["mac"], "mac", 17).upper().replace("-", ":")
        if mac and not RE_MAC.match(mac):
            raise ErroHttp(400, "MAC invalido (use AA:BB:CC:DD:EE:FF)")
        campos["mac"] = mac
    for chave in ("manual", "bloqueado", "silenciado"):
        if chave in dados:
            campos[chave] = 1 if dados[chave] in (True, 1, "1", "true", "on") else 0
    if "tipo" in dados:
        tipo = _texto(dados["tipo"], "tipo", 20).lower()
        if tipo not in db.TIPOS_DISPOSITIVO:
            raise ErroHttp(400, "tipo invalido")
        campos["tipo"] = tipo
    if "limite_latencia" in dados:
        valor = dados["limite_latencia"]
        if valor in (None, ""):
            campos["limite_latencia"] = None
        else:
            try:
                valor = float(valor)
            except (TypeError, ValueError):
                raise ErroHttp(400, "limite_latencia invalido")
            if not 1 <= valor <= 10000:
                raise ErroHttp(400, "limite_latencia deve estar entre 1 e 10000 ms")
            campos["limite_latencia"] = valor
    if "portas" in dados:
        portas = _texto(dados["portas"], "portas", 100)
        lista = [p.strip() for p in portas.replace(";", ",").split(",") if p.strip()]
        if any(not p.isdigit() or not 0 < int(p) < 65536 for p in lista):
            raise ErroHttp(400, "portas invalidas (ex: 554,80)")
        campos["portas"] = ",".join(lista)
    if "snapshot_url" in dados:
        url = _texto(dados["snapshot_url"], "snapshot_url", 300)
        if url and urllib.parse.urlsplit(url).scheme not in ("http", "https"):
            raise ErroHttp(400, "snapshot_url deve comecar com http:// ou https://")
        campos["snapshot_url"] = url
    if "camera_usuario" in dados:
        campos["camera_usuario"] = _texto(dados["camera_usuario"], "camera_usuario", 64)
    # Senha: so altera se vier preenchida; "limpar_senha_camera" apaga
    if dados.get("camera_senha"):
        campos["camera_senha"] = _texto(dados["camera_senha"], "camera_senha", 128)
    if dados.get("limpar_senha_camera"):
        campos["camera_senha"] = ""
    return campos


def _numero(valor, campo, minimo, maximo):
    if isinstance(valor, bool):
        raise ErroHttp(400, "%s invalido" % campo)
    try:
        numero = float(valor)
    except (TypeError, ValueError):
        raise ErroHttp(400, "%s invalido" % campo)
    if not math.isfinite(numero) or not minimo <= numero <= maximo:
        raise ErroHttp(400, "%s deve estar entre %s e %s" % (campo, minimo, maximo))
    return numero


def validar_lat(valor, campo="lat"):
    return round(_numero(valor, campo, -90, 90), 7)


def validar_lng(valor, campo="lng"):
    return round(_numero(valor, campo, -180, 180), 7)


def validar_zoom(valor):
    return int(round(_numero(valor, "zoom", 1, CFG.mapa_zoom_max)))


def campos_mapa_osm(dados):
    """Campos de localizacao de um mapa geografico presentes no JSON -> {coluna: valor}."""
    campos = {}
    if "centro_lat" in dados:
        campos["centro_lat"] = validar_lat(dados["centro_lat"], "centro_lat")
    if "centro_lng" in dados:
        campos["centro_lng"] = validar_lng(dados["centro_lng"], "centro_lng")
    if "zoom" in dados:
        campos["zoom"] = validar_zoom(dados["zoom"])
    if "endereco" in dados:
        campos["endereco"] = _texto(dados["endereco"], "endereco", 200)
    return campos


def tipo_imagem(corpo):
    if corpo[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if corpo[:3] == b"\xff\xd8\xff":
        return "jpg"
    if corpo[:4] == b"RIFF" and corpo[8:12] == b"WEBP":
        return "webp"
    return None


# ---------------------------------------------------------------------------
# Handler HTTP
# ---------------------------------------------------------------------------

class Manipulador(BaseHTTPRequestHandler):
    server_version = "MonitorRede/2.0"
    sys_version = ""
    timeout = 30   # segundos sem receber/enviar nada: encerra a conexao

    # -- utilitarios -----------------------------------------------------
    def ip_cliente(self):
        cabecalhos = getattr(self, "headers", None)   # ausente se a requisicao for invalida
        encaminhado = ",".join(cabecalhos.get_all("X-Forwarded-For") or []) if cabecalhos else ""
        return ip_do_cliente(self.client_address[0], encaminhado, CFG.proxy_confiavel)

    def address_string(self):
        return self.ip_cliente()

    def log_message(self, formato, *argumentos):
        print("[%s] %s - %s" % (db.agora(), self.address_string(), formato % argumentos), flush=True)

    def _cabecalhos_comuns(self):
        for chave, valor in CABECALHOS_SEGURANCA.items():
            self.send_header(chave, valor)

    def enviar_bytes(self, corpo, tipo, codigo=200, extra=None):
        self.send_response(codigo)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(corpo)))
        self.send_header("Cache-Control", "no-store")
        self._cabecalhos_comuns()
        for chave, valor in (extra or {}).items():
            self.send_header(chave, valor)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(corpo)

    def enviar_json(self, dados, codigo=200):
        self.enviar_bytes(json.dumps(dados, ensure_ascii=False).encode("utf-8"),
                          "application/json; charset=utf-8", codigo)

    def ler_corpo(self, maximo):
        try:
            tamanho = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ErroHttp(400, "Content-Length invalido")
        if tamanho < 0:
            raise ErroHttp(400, "Content-Length invalido")
        if tamanho > maximo:
            raise ErroHttp(413, "Corpo muito grande (max %d bytes)" % maximo)
        return self.rfile.read(tamanho) if tamanho else b""

    def ler_json(self):
        corpo = self.ler_corpo(MAX_CORPO_JSON)
        if not corpo:
            return {}
        try:
            return json.loads(corpo.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ErroHttp(400, "JSON invalido")

    def autenticar(self):
        ip = self.ip_cliente()
        if CONTROLE_LOGIN.bloqueado(ip):
            self.enviar_json({"erro": "muitas tentativas; aguarde alguns minutos"}, 429)
            return False
        if credenciais_validas(self.headers.get("Authorization")):
            CONTROLE_LOGIN.sucesso(ip)
            return True
        if self.headers.get("Authorization"):
            if CONTROLE_LOGIN.falhou(ip):
                self.log_message("IP %s bloqueado por excesso de tentativas de login", ip)
        corpo = b'{"erro": "autenticacao necessaria"}'
        self.enviar_bytes(corpo, "application/json; charset=utf-8", 401,
                          {"WWW-Authenticate": 'Basic realm="Monitor de Rede", charset="UTF-8"'})
        return False

    def _executar(self, metodo):
        if not self.autenticar():
            return
        if metodo != "GET" and self.headers.get("X-Monitor") != "1":
            self.enviar_json({"erro": "cabecalho X-Monitor ausente"}, 403)
            return
        url = urllib.parse.urlsplit(self.path)
        caminho = urllib.parse.unquote(url.path)
        parametros = urllib.parse.parse_qs(url.query)
        try:
            getattr(self, "rota_" + metodo.lower())(caminho, parametros)
        except ErroHttp as erro:
            self.enviar_json({"erro": erro.mensagem}, erro.codigo)
        except Exception as erro:  # nao vaza detalhes internos para o cliente
            self.log_message("ERRO %s %s: %r", metodo, caminho, erro)
            self.enviar_json({"erro": "erro interno"}, 500)

    def do_GET(self):
        self._executar("GET")

    def do_HEAD(self):
        self._executar("GET")

    def do_POST(self):
        self._executar("POST")

    def do_PUT(self):
        self._executar("PUT")

    def do_DELETE(self):
        self._executar("DELETE")

    # -- banco -----------------------------------------------------------
    @staticmethod
    def banco(escrita=False):
        conn = db.conectar(CFG.caminho_banco, somente_leitura=not escrita)
        if conn is None:
            raise ErroHttp(503, "banco ainda nao existe (o agente ja rodou?)")
        return conn

    @staticmethod
    def _param(parametros, nome, padrao=None):
        return (parametros.get(nome) or [padrao])[0]

    def _int(self, parametros, nome, padrao, minimo, maximo):
        try:
            valor = int(self._param(parametros, nome, padrao))
        except (TypeError, ValueError):
            raise ErroHttp(400, "%s deve ser um numero" % nome)
        if not minimo <= valor <= maximo:
            raise ErroHttp(400, "%s deve estar entre %d e %d" % (nome, minimo, maximo))
        return valor

    # -- GET -------------------------------------------------------------
    def rota_get(self, caminho, parametros):
        if not caminho.startswith("/api/"):
            return self.enviar_arquivo(caminho)

        if caminho == "/api/metricas":
            return self.enviar_json(obter_metricas())
        if caminho == "/api/configuracoes":
            return self.enviar_json({"grupos": ajustes.descrever(CFG), "opcoes": ajustes.opcoes()})
        if caminho == "/api/config":
            return self.enviar_json({
                "limite_latencia": CFG.limite_latencia, "redes": CFG.redes,
                "servidor": CFG.servidor, "gateway": CFG.gateway,
                "falhas_para_offline": CFG.falhas_para_offline, "intervalo": CFG.intervalo,
                "tipos": [t for t in db.TIPOS_DISPOSITIVO if t],
                "snapshot_url_padrao": CFG.snapshot_url_padrao,
                "camera_credencial_padrao": bool(CFG.camera_user),
                "mapa_tile_url": CFG.mapa_tile_url,
                "mapa_tile_atribuicao": CFG.mapa_tile_atribuicao,
                "mapa_zoom_max": CFG.mapa_zoom_max,
                "mapa_centro_padrao": list(CFG.mapa_centro_padrao) if CFG.mapa_centro_padrao else None,
                "nominatim_ativo": bool(CFG.nominatim_ativo),
            })
        if caminho == "/api/geocodificar":
            return self.geocodificar(parametros)

        m_snap = re.match(r"^/api/camera/([^/]+)/snapshot$", caminho)
        m_img = re.match(r"^/api/mapas/(\d+)/imagem$", caminho)
        m_exp = re.match(r"^/api/export/([a-z]+)$", caminho)

        conn = self.banco()
        try:
            if caminho == "/api/dispositivos":
                return self.enviar_json(db.listar_dispositivos(conn))
            if caminho.startswith("/api/dispositivos/"):
                dispositivo = db.obter_dispositivo(conn, validar_ip(caminho.rsplit("/", 1)[1]))
                if dispositivo is None:
                    raise ErroHttp(404, "dispositivo nao encontrado")
                return self.enviar_json(dispositivo)
            if caminho == "/api/agente":
                return self.enviar_json(db.estado_agente(conn))
            if caminho == "/api/eventos":
                limite = self._int(parametros, "limite", 50, 1, 1000)
                return self.enviar_json(db.listar_eventos(conn, limite))
            if caminho == "/api/discos":
                return self.enviar_json(db.ultimos_discos(conn))
            if caminho == "/api/latencia":
                ip = validar_ip(self._param(parametros, "ip", ""))
                horas = self._int(parametros, "horas", 24, 1, 168)
                return self.enviar_json(db.historico_latencia(conn, ip, horas))
            if caminho == "/api/mapas":
                return self.enviar_json(db.listar_mapas(conn))
            if m_img:
                return self.enviar_imagem_mapa(conn, int(m_img.group(1)))
            if m_snap:
                return self.enviar_snapshot(conn, validar_ip(m_snap.group(1)))
            if m_exp:
                return self.exportar(conn, m_exp.group(1), parametros)
        finally:
            conn.close()
        raise ErroHttp(404, "endpoint nao encontrado")

    def geocodificar(self, parametros):
        """Proxy do Nominatim: so por clique em "Buscar" (sem autocompletar)."""
        if not CFG.nominatim_ativo:
            raise ErroHttp(503, "busca de endereco desativada (NOMINATIM_ATIVO=0): "
                                "cole o link do Google Maps ou as coordenadas")
        texto = self._param(parametros, "q", "") or ""
        conn = self.banco(escrita=True)   # escreve no cache
        try:
            resultados, _ = geo.NOMINATIM.geocodificar(
                conn, texto, CFG.nominatim_url, CFG.nominatim_contato, timeout=8.0)
        except geo.ErroGeocodificacao as erro:
            raise ErroHttp(erro.codigo, erro.mensagem)
        finally:
            conn.close()
        return self.enviar_json(resultados)

    def exportar(self, conn, tipo, parametros):
        if tipo == "pontos":
            return self.exportar_pontos(conn, parametros)
        formato = (self._param(parametros, "formato", "json") or "json").lower()
        limite_txt = self._param(parametros, "limite")
        limite = self._int(parametros, "limite", 0, 1, 100000) if limite_txt else None
        ip = validar_ip(self._param(parametros, "ip")) if tipo == "latencia" else None
        horas = self._int(parametros, "horas", 24, 1, 24 * 90)
        try:
            conteudo, tipo_mime = exportacao.gerar(conn, tipo, formato, limite, ip, horas)
        except ValueError as erro:
            raise ErroHttp(400, str(erro))
        extensao = "csv" if formato == "csv" else "json"
        nome = "%s_%s.%s" % (tipo, time.strftime("%Y%m%d_%H%M%S"), extensao)
        extra = {"Content-Disposition": 'attachment; filename="%s"' % nome} if formato == "csv" else None
        self.enviar_bytes(conteudo.encode("utf-8"), tipo_mime + "; charset=utf-8", 200, extra)

    def exportar_pontos(self, conn, parametros):
        formato = (self._param(parametros, "formato", "kml") or "kml").lower()
        mapa_id = None
        if self._param(parametros, "mapa_id"):
            mapa_id = self._int(parametros, "mapa_id", 0, 1, 2 ** 62)
            mapa = db.obter_mapa(conn, mapa_id)
            if mapa is None:
                raise ErroHttp(404, "mapa nao encontrado")
            if mapa["tipo"] != "osm":
                raise ErroHttp(400, "so mapas geograficos tem coordenadas para exportar")
        try:
            conteudo, tipo_mime = exportacao.gerar_pontos(conn, formato, mapa_id, CFG.limite_latencia)
        except ValueError as erro:
            raise ErroHttp(400, str(erro))
        nome = "pontos_%s.%s" % (time.strftime("%Y%m%d_%H%M%S"), formato)
        extra = None if formato == "json" else {"Content-Disposition": 'attachment; filename="%s"' % nome}
        self.enviar_bytes(conteudo.encode("utf-8"), tipo_mime + "; charset=utf-8", 200, extra)

    def enviar_imagem_mapa(self, conn, mapa_id):
        mapa = db.obter_mapa(conn, mapa_id)
        if mapa is None:
            raise ErroHttp(404, "planta nao encontrada")
        if mapa["tipo"] == "osm" or not mapa["arquivo"]:
            raise ErroHttp(404, "mapa geografico nao tem imagem")
        caminho = os.path.join(CFG.pasta_dados, "mapas", os.path.basename(mapa["arquivo"]))
        if not os.path.isfile(caminho):
            raise ErroHttp(404, "arquivo da planta nao encontrado")
        with open(caminho, "rb") as arquivo:
            corpo = arquivo.read()
        tipo = TIPOS_ARQUIVO.get(os.path.splitext(caminho)[1].lower(), "application/octet-stream")
        self.enviar_bytes(corpo, tipo)

    def enviar_snapshot(self, conn, ip):
        linha = conn.execute(
            "SELECT ip, snapshot_url, camera_usuario, camera_senha, bloqueado FROM dispositivos "
            "WHERE ip = ?", (ip,)).fetchone()
        if linha is None:
            raise ErroHttp(404, "dispositivo nao encontrado")
        dispositivo = dict(linha)
        usuario = dispositivo["camera_usuario"] or CFG.camera_user
        senha = dispositivo["camera_senha"] if dispositivo["camera_usuario"] else CFG.camera_pass
        corpo, tipo = buscar_snapshot(dispositivo, usuario, senha or "")
        self.enviar_bytes(corpo, tipo)

    def enviar_arquivo(self, caminho):
        if caminho == "/":
            caminho = "/index.html"
        # So nomes simples separados por "/": barra "..", "C:", "\\" e arquivos ocultos
        relativo = caminho.lstrip("/")
        if not RE_ESTATICO.match(relativo) or relativo.lower().endswith((".py", ".pyc")):
            raise ErroHttp(404, "arquivo nao encontrado")
        completo = os.path.join(PASTA_ESTATICA, relativo)
        if not os.path.isfile(completo):
            raise ErroHttp(404, "arquivo nao encontrado")
        tipo = TIPOS_ARQUIVO.get(os.path.splitext(completo)[1].lower(), "application/octet-stream")
        if tipo.startswith("text/") or tipo in ("application/javascript", "image/svg+xml"):
            tipo += "; charset=utf-8"
        with open(completo, "rb") as arquivo:
            self.enviar_bytes(arquivo.read(), tipo)

    # -- POST ------------------------------------------------------------
    def rota_post(self, caminho, parametros):
        if caminho == "/api/dispositivos":
            dados = self.ler_json()
            ip = validar_ip(dados.get("ip") if isinstance(dados, dict) else "")
            campos = campos_dispositivo(dados)
            conn = self.banco(escrita=True)
            try:
                if db.obter_dispositivo(conn, ip):
                    raise ErroHttp(409, "ja existe um dispositivo com este IP")
                conn.execute(
                    """INSERT INTO dispositivos (ip, status, latencia, ultimo_visto, primeira_vista,
                           conhecido, manual) VALUES (?, 'offline', 0, '', ?, 1, 1)""",
                    (ip, db.agora()))
                self._atualizar(conn, ip, campos)
                conn.commit()
            finally:
                conn.close()
            return self.enviar_json({"sucesso": True, "ip": ip}, 201)

        if caminho == "/api/mapas" and self._tipo_conteudo() == "application/json":
            return self.criar_mapa_osm(self.ler_json())

        if caminho == "/api/mapas":
            nome = _texto(self._param(parametros, "nome", "Planta"), "nome", 60) or "Planta"
            corpo = self.ler_corpo(MAX_IMAGEM_PLANTA)
            extensao = tipo_imagem(corpo)
            if not extensao:
                raise ErroHttp(400, "envie uma imagem PNG, JPG ou WEBP")
            pasta = os.path.join(CFG.pasta_dados, "mapas")
            os.makedirs(pasta, exist_ok=True)
            arquivo = "%s.%s" % (uuid.uuid4().hex, extensao)
            with open(os.path.join(pasta, arquivo), "wb") as saida:
                saida.write(corpo)
            conn = self.banco(escrita=True)
            try:
                cur = conn.execute(
                    "INSERT INTO mapas (nome, arquivo, ordem, criado, tipo) VALUES "
                    "(?, ?, (SELECT COALESCE(MAX(ordem), 0) + 1 FROM mapas), ?, 'planta')",
                    (nome, arquivo, db.agora()))
                conn.commit()
                return self.enviar_json({"sucesso": True, "id": cur.lastrowid}, 201)
            finally:
                conn.close()
        raise ErroHttp(404, "endpoint nao encontrado")

    def _tipo_conteudo(self):
        return (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()

    def criar_mapa_osm(self, dados):
        if not isinstance(dados, dict):
            raise ErroHttp(400, "JSON deve ser um objeto")
        if dados.get("tipo") != "osm":
            raise ErroHttp(400, "tipo deve ser 'osm' (para planta, envie a imagem no corpo)")
        nome = _texto(dados.get("nome"), "nome", 60) or "Mapa geografico"
        campos = campos_mapa_osm(dados)
        if "centro_lat" not in campos or "centro_lng" not in campos:
            if not CFG.mapa_centro_padrao:
                raise ErroHttp(400, "informe centro_lat e centro_lng")
            campos.setdefault("centro_lat", CFG.mapa_centro_padrao[0])
            campos.setdefault("centro_lng", CFG.mapa_centro_padrao[1])
        campos.setdefault("zoom", min(17, CFG.mapa_zoom_max))
        campos.setdefault("endereco", "")
        conn = self.banco(escrita=True)
        try:
            cur = conn.execute(
                "INSERT INTO mapas (nome, arquivo, ordem, criado, tipo, centro_lat, centro_lng, zoom, endereco) "
                "VALUES (?, '', (SELECT COALESCE(MAX(ordem), 0) + 1 FROM mapas), ?, 'osm', ?, ?, ?, ?)",
                (nome, db.agora(), campos["centro_lat"], campos["centro_lng"], campos["zoom"],
                 campos["endereco"]))
            conn.commit()
        finally:
            conn.close()
        return self.enviar_json({"sucesso": True, "id": cur.lastrowid}, 201)

    # -- PUT -------------------------------------------------------------
    def salvar_configuracoes(self, dados):
        if not isinstance(dados, dict):
            raise ErroHttp(400, "JSON deve ser um objeto")
        try:
            novos = ajustes.validar(dados.get("valores"))
        except ajustes.ErroAjuste as erro:
            raise ErroHttp(400, str(erro))
        if "DASH_USER" in novos or "DASH_PASS" in novos:
            atual = str(dados.get("senha_atual") or "")
            if not hmac.compare_digest(atual.encode(), CFG.dash_pass.encode()):
                raise ErroHttp(403, "senha atual incorreta")
        if "DASH_PASS" in novos and erro_senha(novos["DASH_PASS"]):
            raise ErroHttp(400, "Nova senha: mínimo 8 caracteres, e não pode ser a de exemplo")
        self._testar_escuta(novos)
        ajustes.salvar(CFG, novos)
        CFG.recarregar()
        CABECALHOS_SEGURANCA.update(montar_cabecalhos_seguranca(CFG))
        self.log_message("Configuracoes alteradas: %s", ", ".join(sorted(novos)))
        return self.enviar_json({"sucesso": True, "reiniciar": any(c in novos for c in ajustes.REINICIAR)})

    @staticmethod
    def _testar_escuta(novos):
        """Recusa porta/endereco em que o painel nao conseguiria subir de novo."""
        if not any(c in novos for c in ajustes.REINICIAR):
            return
        porta = int(novos.get("PORTA", CFG.porta))
        if porta == CFG.porta:
            porta = 0   # a porta atual esta ocupada por nos mesmos
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as teste:
                if not plataforma.WINDOWS:   # la essa opcao permite dividir uma porta em uso
                    teste.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                teste.bind((novos.get("HOST_BIND", CFG.host_bind), porta))
        except OSError:
            raise ErroHttp(400, "Não é possível usar esse endereço ou porta neste servidor "
                                "(em uso, reservada ou inexistente)")

    def rota_put(self, caminho, parametros):
        if caminho == "/api/configuracoes":
            return self.salvar_configuracoes(self.ler_json())
        if caminho.startswith("/api/dispositivos/"):
            ip = validar_ip(caminho.rsplit("/", 1)[1])
            campos = campos_dispositivo(self.ler_json())
            if not campos:
                raise ErroHttp(400, "nada para atualizar")
            conn = self.banco(escrita=True)
            try:
                if not self._atualizar(conn, ip, campos):
                    raise ErroHttp(404, "dispositivo nao encontrado")
                conn.commit()
            finally:
                conn.close()
            return self.enviar_json({"sucesso": True, "ip": ip})

        m_mapa = re.match(r"^/api/mapas/(\d+)$", caminho)
        if m_mapa:
            dados = self.ler_json()
            if not isinstance(dados, dict):
                raise ErroHttp(400, "JSON deve ser um objeto")
            campos = {}
            if "nome" in dados:
                campos["nome"] = _texto(dados["nome"], "nome", 60) or "Planta"
            if "ordem" in dados:
                campos["ordem"] = int(_numero(dados["ordem"], "ordem", -1000000, 1000000))
            localizacao = campos_mapa_osm(dados)
            campos.update(localizacao)
            if not campos:
                raise ErroHttp(400, "nada para atualizar")
            conn = self.banco(escrita=True)
            try:
                mapa = db.obter_mapa(conn, int(m_mapa.group(1)))
                if mapa is None:
                    raise ErroHttp(404, "planta nao encontrada")
                if localizacao and mapa["tipo"] != "osm":
                    raise ErroHttp(400, "centro_lat, centro_lng, zoom e endereco so valem para mapa geografico")
                colunas = list(campos)  # chaves fixas (nome, ordem, campos_mapa_osm)
                conn.execute("UPDATE mapas SET %s WHERE id = ?" % ", ".join("%s = ?" % c for c in colunas),
                             [campos[c] for c in colunas] + [mapa["id"]])
                conn.commit()
            finally:
                conn.close()
            return self.enviar_json({"sucesso": True})

        if caminho.startswith("/api/pontos/"):
            ip = validar_ip(caminho.rsplit("/", 1)[1])
            dados = self.ler_json()
            if not isinstance(dados, dict):
                raise ErroHttp(400, "JSON deve ser um objeto")
            try:
                mapa_id = int(dados.get("mapa_id"))
            except (TypeError, ValueError):
                raise ErroHttp(400, "informe mapa_id")
            conn = self.banco(escrita=True)
            try:
                mapa = db.obter_mapa(conn, mapa_id)
                if mapa is None:
                    raise ErroHttp(404, "planta nao encontrada")
                if mapa["tipo"] == "osm":
                    if dados.get("lat") is None or dados.get("lng") is None:
                        raise ErroHttp(400, "mapa geografico: informe mapa_id, lat e lng")
                    posicao = {"lat": validar_lat(dados["lat"]), "lng": validar_lng(dados["lng"])}
                else:
                    try:
                        x = float(dados.get("x"))
                        y = float(dados.get("y"))
                    except (TypeError, ValueError):
                        raise ErroHttp(400, "informe mapa_id, x e y")
                    if not (0 <= x <= 100 and 0 <= y <= 100):
                        raise ErroHttp(400, "x e y sao percentuais (0 a 100)")
                    posicao = {"x": round(x, 3), "y": round(y, 3)}
                if db.obter_dispositivo(conn, ip) is None:
                    raise ErroHttp(404, "dispositivo nao encontrado")
                db.salvar_ponto(conn, ip, mapa_id, **posicao)
                conn.commit()
            finally:
                conn.close()
            return self.enviar_json({"sucesso": True})
        raise ErroHttp(404, "endpoint nao encontrado")

    @staticmethod
    def _atualizar(conn, ip, campos):
        if not campos:
            return conn.execute("SELECT 1 FROM dispositivos WHERE ip = ?", (ip,)).fetchone() is not None
        colunas = list(campos)  # chaves vem de campos_dispositivo (lista fechada)
        cur = conn.execute(
            "UPDATE dispositivos SET %s WHERE ip = ?" % ", ".join("%s = ?" % c for c in colunas),
            [campos[c] for c in colunas] + [ip])
        return cur.rowcount > 0

    # -- DELETE ----------------------------------------------------------
    def rota_delete(self, caminho, parametros):
        conn = self.banco(escrita=True)
        try:
            if caminho.startswith("/api/dispositivos/"):
                ip = validar_ip(caminho.rsplit("/", 1)[1])
                conn.execute("DELETE FROM mapa_pontos WHERE ip = ?", (ip,))
                cur = conn.execute("DELETE FROM dispositivos WHERE ip = ?", (ip,))
                conn.commit()
                if cur.rowcount == 0:
                    raise ErroHttp(404, "dispositivo nao encontrado")
                return self.enviar_json({"sucesso": True})
            if caminho.startswith("/api/pontos/"):
                ip = validar_ip(caminho.rsplit("/", 1)[1])
                mapa_id = None   # sem mapa_id: tira de todos os mapas (compatibilidade)
                if self._param(parametros, "mapa_id"):
                    mapa_id = self._int(parametros, "mapa_id", 0, 1, 2 ** 62)
                removidos = db.remover_ponto(conn, ip, mapa_id)
                conn.commit()
                return self.enviar_json({"sucesso": True, "removidos": removidos})
            m_mapa = re.match(r"^/api/mapas/(\d+)$", caminho)
            if m_mapa:
                mapa = db.obter_mapa(conn, int(m_mapa.group(1)))
                if mapa is None:
                    raise ErroHttp(404, "planta nao encontrada")
                conn.execute("DELETE FROM mapa_pontos WHERE mapa_id = ?", (mapa["id"],))
                conn.execute("DELETE FROM mapas WHERE id = ?", (mapa["id"],))
                conn.commit()
                if mapa["tipo"] != "osm" and os.path.basename(mapa["arquivo"] or ""):
                    try:
                        os.remove(os.path.join(CFG.pasta_dados, "mapas", os.path.basename(mapa["arquivo"])))
                    except OSError:
                        pass
                return self.enviar_json({"sucesso": True})
        finally:
            conn.close()
        raise ErroHttp(404, "endpoint nao encontrado")


class Servidor(ThreadingHTTPServer):
    """Uma thread por conexao, com teto: o excedente e recusado na hora."""
    daemon_threads = True
    allow_reuse_address = not plataforma.WINDOWS   # no Windows, outro programa poderia tomar a porta
    MAX_CONEXOES = 64

    def __init__(self, *args, **kwargs):
        self._vagas = threading.BoundedSemaphore(self.MAX_CONEXOES)
        self._ultimo_aviso = 0.0
        super().__init__(*args, **kwargs)

    def server_bind(self):
        if plataforma.WINDOWS:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def process_request(self, request, client_address):
        if not self._vagas.acquire(blocking=False):
            if time.monotonic() - self._ultimo_aviso > 60:
                self._ultimo_aviso = time.monotonic()
                print("[%s] Limite de %d conexoes simultaneas atingido - recusando" %
                      (db.agora(), self.MAX_CONEXOES), flush=True)
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._vagas.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._vagas.release()


def main():
    for aviso in CFG.avisos:
        print("[CONFIG] %s" % aviso, flush=True)
    problema = erro_senha(CFG.dash_pass)
    if problema:
        print("[ERRO] %s" % problema, file=sys.stderr, flush=True)
        sys.exit(1)
    # Garante schema/migracoes mesmo que a API suba antes do agente
    conn = db.conectar(CFG.caminho_banco)
    try:
        db.inicializar(conn, CFG.dispositivos_conhecidos)
    finally:
        conn.close()

    servidor = Servidor((CFG.host_bind, CFG.porta), Manipulador)
    print("[%s] Dashboard no ar: http://%s:%d (bind: %s)" % (
        db.agora(), CFG.servidor, CFG.porta, CFG.host_bind), flush=True)
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("Encerrando dashboard...", flush=True)
    finally:
        servidor.server_close()


if __name__ == "__main__":
    main()
