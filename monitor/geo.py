# -*- coding: utf-8 -*-
"""
Mapa geografico (OpenStreetMap) - utilitarios somente com a stdlib.

- extrair_coordenadas(): le "lat,lng" de um link do Google Maps ou de texto colado
  (o mesmo algoritmo existe no dashboard/app.js, para o campo "Colar link").
- origem_csp(): origem (esquema + host) do servidor de tiles, para o
  Content-Security-Policy.
- Nominatim: geocodificacao (endereco -> coordenadas) seguindo a politica de uso
  do OpenStreetMap: User-Agent proprio, no maximo 1 requisicao por segundo no
  processo inteiro, resultados em cache no SQLite e nada de autocompletar.
"""

import json
import math
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import __version__, db

MAX_CONSULTA = 200
MAX_RESPOSTA_NOMINATIM = 512 * 1024
LIMITE_RESULTADOS = 5

_NUM = r"([-+]?\d{1,3}(?:\.\d+)?)"
# Ordem de preferencia: centro da tela no link (@lat,lng), pino do lugar
# (!3dLAT!4dLNG), parametros de busca (?q=lat,lng) e por ultimo "lat, lng" puro.
_PADROES_COORDENADAS = [
    re.compile(r"@" + _NUM + r",\s*" + _NUM),
    re.compile(r"!3d" + _NUM + r"!4d" + _NUM),
    re.compile(r"[?&](?:q|query|ll|sll|center|destination|daddr)=(?:loc:)?\s*" + _NUM + r"\s*,\s*" + _NUM),
    re.compile(r"^\s*[(\[]?\s*" + _NUM + r"\s*[,;\s]\s*" + _NUM + r"\s*[)\]]?\s*$"),
]


def coordenadas_validas(lat, lng):
    return (isinstance(lat, float) and isinstance(lng, float)
            and math.isfinite(lat) and math.isfinite(lng)
            and -90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0)


def extrair_coordenadas(texto):
    """Devolve (lat, lng) de um link do Google Maps / texto colado, ou None.

    Aceita, entre outros:
        https://www.google.com/maps/place/X/@-8.2861218,-34.9487207,3042m/data=...
        https://www.google.com/maps?q=-8.2861218,-34.9487207
        https://www.google.com/maps/search/?api=1&query=-8.2861218%2C-34.9487207
        -8.2861218, -34.9487207
    Links curtos (maps.app.goo.gl) nao tem coordenadas: devolve None.
    """
    if texto is None:
        return None
    bruto = str(texto).strip()
    if not bruto or len(bruto) > 4096:
        return None
    candidatos = [bruto]
    decodificado = urllib.parse.unquote_plus(bruto)
    if decodificado != bruto:
        candidatos.append(decodificado)
    for padrao in _PADROES_COORDENADAS:
        for candidato in candidatos:
            achado = padrao.search(candidato)
            if not achado:
                continue
            lat, lng = float(achado.group(1)), float(achado.group(2))
            if coordenadas_validas(lat, lng):
                return lat, lng
    return None


def origem_csp(url_modelo):
    """Origem do servidor de tiles para o CSP ('' se for relativo/invalido).

    'https://tile.openstreetmap.org/{z}/{x}/{y}.png'   -> 'https://tile.openstreetmap.org'
    'https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png' -> 'https://*.tile.openstreetmap.org'
    """
    achado = re.match(r"^(https?)://([^/?#]+)", str(url_modelo or "").strip(), re.IGNORECASE)
    if not achado:
        return ""
    esquema, host = achado.group(1).lower(), achado.group(2)
    if "@" in host:
        return ""
    porta = ""
    com_porta = re.match(r"^(.*):(\d{1,5})$", host)
    if com_porta:
        host, porta = com_porta.group(1), ":" + com_porta.group(2)
    rotulos = host.lower().split(".")
    com_marcador = [i for i, rotulo in enumerate(rotulos) if "{" in rotulo or "}" in rotulo]
    if com_marcador:
        rotulos = ["*"] + rotulos[max(com_marcador) + 1:]
    host = ".".join(rotulos)
    if not re.match(r"^(\*\.)?[a-z0-9-]+(\.[a-z0-9-]+)*$", host):
        return ""
    return "%s://%s%s" % (esquema, host, porta)


# ---------------------------------------------------------------------------
# Nominatim
# ---------------------------------------------------------------------------

class ErroGeocodificacao(Exception):
    def __init__(self, codigo, mensagem):
        super().__init__(mensagem)
        self.codigo = codigo
        self.mensagem = mensagem


def normalizar_consulta(texto):
    """Chave do cache: minusculas e espacos simples."""
    return " ".join(str(texto or "").lower().split())


def user_agent(contato=""):
    """User-Agent proprio exigido pela politica do Nominatim (so ASCII)."""
    contato = re.sub(r"[^\x20-\x7e]", "", str(contato or "")).strip()[:120]
    return "MonitorRede/%s (%s)" % (
        __version__, ("+" + contato) if contato else "monitor de rede auto-hospedado")


class Nominatim:
    """Cliente com trava global: no maximo 1 requisicao por segundo no servidor."""

    INTERVALO = 1.0

    def __init__(self):
        self._trava = threading.Lock()
        self._ultima = None   # time.monotonic() do fim da ultima requisicao
        self.requisicoes = 0  # para diagnostico/testes

    def _esperar_vez(self):
        """Chamado com a trava: dorme ate completar INTERVALO desde a ultima."""
        if self._ultima is None:
            return
        while True:
            espera = self._ultima + self.INTERVALO - time.monotonic()
            if espera <= 0:
                return
            time.sleep(espera)

    def geocodificar(self, conn, texto, url_base, contato="", timeout=8.0, idioma="pt-BR"):
        """Devolve (resultados, veio_do_cache). Resultados: [{nome, lat, lng, tipo}]."""
        consulta = normalizar_consulta(texto)
        if len(consulta) < 3:
            raise ErroGeocodificacao(400, "digite pelo menos 3 caracteres")
        if len(consulta) > MAX_CONSULTA:
            raise ErroGeocodificacao(400, "consulta muito longa (max %d)" % MAX_CONSULTA)
        em_cache = db.cache_geo_obter(conn, consulta)
        if em_cache is not None:
            return em_cache, True
        with self._trava:
            # Outro pedido igual pode ter sido respondido enquanto esperavamos a vez
            em_cache = db.cache_geo_obter(conn, consulta)
            if em_cache is not None:
                return em_cache, True
            self._esperar_vez()
            try:
                self.requisicoes += 1
                resultados = self._consultar(consulta, url_base, contato, timeout, idioma)
            finally:
                self._ultima = time.monotonic()
            db.cache_geo_salvar(conn, consulta, resultados)
        return resultados, False

    @staticmethod
    def _consultar(consulta, url_base, contato, timeout, idioma):
        partes = urllib.parse.urlsplit(url_base)
        if partes.scheme not in ("http", "https") or not partes.netloc:
            raise ErroGeocodificacao(500, "NOMINATIM_URL invalida")
        fixos = {"q", "format", "limit", "accept-language"}
        parametros = [(k, v) for k, v in urllib.parse.parse_qsl(partes.query, keep_blank_values=True)
                      if k not in fixos]
        parametros += [("q", consulta), ("format", "jsonv2"), ("limit", str(LIMITE_RESULTADOS)),
                       ("accept-language", idioma)]
        url = urllib.parse.urlunsplit((partes.scheme, partes.netloc, partes.path or "/",
                                       urllib.parse.urlencode(parametros), ""))
        pedido = urllib.request.Request(url, headers={
            "User-Agent": user_agent(contato),
            "Accept": "application/json",
            "Accept-Language": idioma,
        })
        # build_opener() inclui o ProxyHandler padrao: aqui o proxy do sistema pode ser usado
        abridor = urllib.request.build_opener()
        try:
            with abridor.open(pedido, timeout=timeout) as resposta:
                corpo = resposta.read(MAX_RESPOSTA_NOMINATIM + 1)
        except urllib.error.HTTPError as erro:
            erro.close()
            if erro.code in (403, 429):
                raise ErroGeocodificacao(
                    503, "o Nominatim recusou a busca (limite de uso). Tente mais tarde "
                         "ou cole o link do Google Maps / as coordenadas.")
            raise ErroGeocodificacao(502, "o Nominatim respondeu HTTP %d" % erro.code)
        except (urllib.error.URLError, OSError) as erro:
            raise ErroGeocodificacao(504, "o Nominatim nao respondeu (%s)" % getattr(erro, "reason", erro))
        if len(corpo) > MAX_RESPOSTA_NOMINATIM:
            raise ErroGeocodificacao(502, "resposta do Nominatim muito grande")
        try:
            dados = json.loads(corpo.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ErroGeocodificacao(502, "resposta invalida do Nominatim")
        if not isinstance(dados, list):
            raise ErroGeocodificacao(502, "resposta inesperada do Nominatim")
        resultados = []
        for item in dados[:LIMITE_RESULTADOS]:
            if not isinstance(item, dict):
                continue
            try:
                lat, lng = float(item.get("lat")), float(item.get("lon"))
            except (TypeError, ValueError):
                continue
            if not coordenadas_validas(lat, lng):
                continue
            resultados.append({
                "nome": str(item.get("display_name") or item.get("name") or "")[:300],
                "lat": round(lat, 7),
                "lng": round(lng, 7),
                "tipo": str(item.get("type") or item.get("addresstype") or item.get("category") or "")[:40],
            })
        return resultados


NOMINATIM = Nominatim()
