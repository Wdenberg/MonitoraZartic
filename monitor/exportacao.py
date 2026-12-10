# -*- coding: utf-8 -*-
"""Geracao de CSV/JSON/KML compartilhada pela API (/api/export/...) e pelo exportar.py."""

import csv
import io
import json
import re
from xml.sax.saxutils import escape

from . import db

TIPOS = ("dispositivos", "eventos", "discos", "latencia", "pontos")
COLUNAS_PONTOS = ["mapa_id", "mapa", "ip", "nome", "tipo", "status", "lat", "lng"]
NOME_TIPO = {
    "": "-", "camera": "Camera", "nvr": "NVR/DVR", "roteador": "Roteador", "switch": "Switch",
    "ap": "Access point", "servidor": "Servidor", "computador": "Computador",
    "impressora": "Impressora", "celular": "Celular", "outro": "Outro",
}
# Cores KML (aabbggrr) iguais as do dashboard
_ESTILOS_KML = {
    "online": "ff5ec522",     # #22c55e
    "instavel": "ff0b9ef5",   # #f59e0b
    "offline": "ff4444ef",    # #ef4444
    "bloqueado": "ff8b7464",  # #64748b
}
_INVALIDO_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


def para_csv(linhas, colunas):
    saida = io.StringIO()
    escritor = csv.DictWriter(saida, fieldnames=colunas, extrasaction="ignore")
    escritor.writeheader()
    for linha in linhas:
        escritor.writerow(linha)
    return saida.getvalue()


def para_json(dados):
    return json.dumps(dados, ensure_ascii=False, indent=2)


def situacao(ponto, limite_padrao):
    """Mesma regra do dashboard: bloqueado / offline / instavel / online."""
    if ponto.get("bloqueado") == 1:
        return "bloqueado"
    if ponto.get("status") != "online":
        return "offline"
    limite = ponto.get("limite_latencia") or limite_padrao
    return "instavel" if float(ponto.get("latencia") or 0) > float(limite) else "online"


def _xml(texto):
    return escape(_INVALIDO_XML.sub("", str("" if texto is None else texto)), {'"': "&quot;"})


def para_kml(pontos, titulo="Monitor de Rede"):
    """KML 2.2 (Google Earth): uma pasta por mapa e um Placemark por dispositivo."""
    linhas = ['<?xml version="1.0" encoding="UTF-8"?>',
              '<kml xmlns="http://www.opengis.net/kml/2.2">',
              "<Document>",
              "<name>%s</name>" % _xml(titulo)]
    for estilo, cor in _ESTILOS_KML.items():
        linhas.append('<Style id="%s"><IconStyle><color>%s</color></IconStyle></Style>' % (estilo, cor))
    pasta_atual = None
    for ponto in pontos:
        if ponto["mapa_id"] != pasta_atual:
            if pasta_atual is not None:
                linhas.append("</Folder>")
            linhas.append("<Folder><name>%s</name>" % _xml(ponto["mapa"]))
            pasta_atual = ponto["mapa_id"]
        nome = ponto.get("nome") or ponto["ip"]
        tipo = NOME_TIPO.get(ponto.get("tipo") or "", ponto.get("tipo") or "")
        linhas.append(
            "<Placemark><name>%s</name><description>%s</description><styleUrl>#%s</styleUrl>"
            '<ExtendedData><Data name="ip"><value>%s</value></Data>'
            '<Data name="tipo"><value>%s</value></Data>'
            '<Data name="status"><value>%s</value></Data></ExtendedData>'
            "<Point><coordinates>%.7f,%.7f,0</coordinates></Point></Placemark>" % (
                _xml(nome), _xml("IP: %s | Tipo: %s | Status: %s" % (ponto["ip"], tipo, ponto["status"])),
                ponto["status"], _xml(ponto["ip"]), _xml(tipo), _xml(ponto["status"]),
                float(ponto["lng"]), float(ponto["lat"])))   # KML: longitude primeiro
    if pasta_atual is not None:
        linhas.append("</Folder>")
    linhas += ["</Document>", "</kml>", ""]
    return "\n".join(linhas)


def gerar_pontos(conn, formato="kml", mapa_id=None, limite_latencia=200.0):
    """Pontos dos mapas geograficos. Retorna (conteudo_texto, content_type)."""
    formato = (formato or "kml").lower()
    if formato not in ("kml", "csv", "json"):
        raise ValueError("formato deve ser kml, csv ou json")
    pontos = db.listar_pontos_geo(conn, mapa_id)
    for ponto in pontos:
        ponto["status"] = situacao(ponto, limite_latencia)
    if formato == "kml":
        titulo = "Monitor de Rede"
        if mapa_id is not None:
            mapa = db.obter_mapa(conn, mapa_id)
            titulo = "Monitor de Rede - %s" % (mapa["nome"] if mapa else mapa_id)
        return para_kml(pontos, titulo), "application/vnd.google-earth.kml+xml"
    dados = [{c: p.get(c) for c in COLUNAS_PONTOS} for p in pontos]
    if formato == "csv":
        return para_csv(dados, COLUNAS_PONTOS), "text/csv"
    return para_json(dados), "application/json"


def gerar(conn, tipo, formato="json", limite=None, ip=None, horas=24):
    """Retorna (conteudo_texto, content_type). Lanca ValueError se invalido."""
    formato = (formato or "json").lower()
    if tipo == "pontos":
        return gerar_pontos(conn, formato)
    if formato not in ("csv", "json"):
        raise ValueError("formato deve ser csv ou json")

    if tipo == "dispositivos":
        dados = db.listar_dispositivos(conn, limite)
        colunas = db.COLUNAS_DISPOSITIVO
    elif tipo == "eventos":
        dados = db.listar_eventos(conn, limite or 100)
        colunas = db.COLUNAS_EVENTO
    elif tipo == "discos":
        dados = db.historico_discos(conn, limite)
        colunas = db.COLUNAS_DISCO
    elif tipo == "latencia":
        if not ip:
            raise ValueError("informe o ip")
        resultado = db.historico_latencia(conn, ip, horas, limite)
        if formato == "json":
            return para_json(resultado), "application/json"
        dados = resultado["serie"]
        colunas = db.COLUNAS_LATENCIA
    else:
        raise ValueError("tipo desconhecido: %s" % tipo)

    if formato == "csv":
        return para_csv(dados, colunas), "text/csv"
    return para_json(dados), "application/json"
