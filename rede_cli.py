#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CLI de consulta do Monitor de Rede (homeLab).

Uso:
    rede                 (tudo)
    rede --resumo
    rede --detalhes
    rede --eventos
    rede --discos
    rede --latencia --ip <IP> [--horas N]
    rede --ajuda
"""

import argparse
import sys

from monitor import config as mconfig
from monitor import db
from monitor.constantes import ICONE_EVENTO

CFG = mconfig.carregar_config()
DB_PATH = CFG.caminho_banco
LIMITE_LATENCIA = CFG.limite_latencia

_USA_COR = sys.stdout.isatty()
NEGRITO = "\033[1m" if _USA_COR else ""
VERDE = "\033[32m" if _USA_COR else ""
VERMELHO = "\033[31m" if _USA_COR else ""
AMARELO = "\033[33m" if _USA_COR else ""
CIANO = "\033[36m" if _USA_COR else ""
RESET = "\033[0m" if _USA_COR else ""

def conectar():
    conn = db.conectar(DB_PATH, somente_leitura=True)
    if conn is None:
        print("Banco ainda nao existe: %s" % DB_PATH)
        print("Aguarde o agente fazer a primeira varredura.")
    return conn


def mostrar_resumo(conn):
    total = conn.execute("SELECT COUNT(*) FROM dispositivos").fetchone()[0]
    online = conn.execute(
        "SELECT COUNT(*) FROM dispositivos WHERE status='online'").fetchone()[0]
    offline = conn.execute(
        "SELECT COUNT(*) FROM dispositivos WHERE status='offline'").fetchone()[0]
    instaveis = conn.execute(
        "SELECT COUNT(*) FROM dispositivos WHERE status='online' "
        "AND latencia > COALESCE(limite_latencia, ?)",
        (LIMITE_LATENCIA,)).fetchone()[0]
    ultimo = conn.execute(
        "SELECT MAX(ultimo_visto) FROM dispositivos").fetchone()[0] or "-"
    total_eventos = conn.execute("SELECT COUNT(*) FROM eventos").fetchone()[0]

    print(NEGRITO + "RESUMO DA REDE (%s)" % ", ".join(CFG.redes) + RESET)
    print("  Total de dispositivos : %d" % total)
    print("  " + VERDE + "Online                : %d" % online + RESET)
    print("  " + VERMELHO + "Offline               : %d" % offline + RESET)
    rotulo = "Instaveis (>%d ms)" % LIMITE_LATENCIA
    print("  " + AMARELO + "%-22s: %d" % (rotulo, instaveis) + RESET)
    print("  Ultimo visto          : %s" % ultimo)
    print("  Eventos registrados   : %d" % total_eventos)


def mostrar_detalhes(conn):
    linhas = conn.execute(
        """SELECT ip, mac, nome, status, latencia, ultimo_visto,
                  contador_online, contador_offline, contador_eventos
           FROM dispositivos
           ORDER BY (status = 'offline'), ip"""
    ).fetchall()

    print(NEGRITO + "DETALHES DOS DISPOSITIVOS" + RESET)
    if not linhas:
        print("  Nenhum dispositivo registrado ainda.")
        return

    cabecalho = (
        "%-16s %-18s %-14s %-10s %-12s %-20s %5s %5s %5s" %
        ("IP", "MAC", "NOME", "STATUS", "LATENCIA", "ULTIMO VISTO",
         "ON", "OFF", "EVT"))
    print(cabecalho)
    print("-" * len(cabecalho))

    for linha in linhas:
        online = linha["status"] == "online"
        latencia = float(linha["latencia"] or 0)
        if online:
            status = VERDE + "ONLINE".ljust(10) + RESET
            lat = AMARELO if latencia > LIMITE_LATENCIA else ""
            texto_lat = "%.1f ms" % latencia
        else:
            status = VERMELHO + "OFFLINE".ljust(10) + RESET
            lat = ""
            texto_lat = "-"

        print(
            "%-16s %-18s %-14s %s %s%-12s %-20s %5d %5d %5d" % (
                linha["ip"],
                linha["mac"] or "-",
                (linha["nome"] or "-")[:14],
                status,
                lat,
                texto_lat,
                linha["ultimo_visto"] or "-",
                linha["contador_online"],
                linha["contador_offline"],
                linha["contador_eventos"],
            ))


def mostrar_eventos(conn, limite=30):
    linhas = conn.execute(
        """SELECT timestamp, tipo, ip, descricao
           FROM eventos ORDER BY id DESC LIMIT ?""", (limite,)).fetchall()

    print(NEGRITO + "EVENTOS RECENTES (ultimos %d)" % limite + RESET)
    if not linhas:
        print("  Nenhum evento registrado ainda.")
        return

    for linha in linhas:
        tipo = linha["tipo"]
        icone = ICONE_EVENTO.get(tipo, "\U0001F514")
        cor = VERDE if tipo in ("RETORNOU", "GATEWAY_ONLINE", "INTERNET_ONLINE") else (
            AMARELO if tipo in ("INSTABILIDADE", "SERVIDOR_INICIADO", "NOVO", "IP_ALTERADO")
            else VERMELHO)
        print("%s %-18s %-16s %s%s%s" %
              (icone, tipo, linha["ip"], CIANO, linha["timestamp"], RESET))
        print("     %s%s%s" % (cor, linha["descricao"], RESET))


def mostrar_discos(conn):
    discos = db.ultimos_discos(conn)

    print(NEGRITO + "SAUDE DOS DISCOS (S.M.A.R.T.)" + RESET)
    if not discos:
        print("  Nenhum disco S.M.A.R.T. detectado.")
        print()
        return

    cabecalho = "%-16s %-30s %-10s %8s %10s %20s" % (
        "DISPOSITIVO", "MODELO", "STATUS", "TEMP", "DESGASTE", "ATUALIZADO")
    print(cabecalho)
    print("-" * len(cabecalho))
    for disco in discos:
        temperatura = disco["temperatura"]
        temp = ("%.1f C" % temperatura) if temperatura is not None else "-"
        desgaste = ("%.1f%%" % disco["desgaste_percentual"]) if disco["desgaste_percentual"] is not None else "-"
        print("%-16s %-30s %-10s %8s %10s %20s" % (
            disco["dispositivo"],
            (disco["modelo"] or "-")[:30],
            disco["status"],
            temp,
            desgaste,
            disco["timestamp"] or "-",
        ))
    print()


def mostrar_latencia(conn, ip, horas=24):
    resultado = db.historico_latencia(conn, ip, horas)
    linhas = resultado["serie"]
    stats = resultado["estatisticas"]

    print(NEGRITO + "HISTORICO DE LATENCIA" + RESET)
    print("  IP: %s | Janela: %d horas" % (ip, horas))
    if not linhas:
        print("  Nenhum dado no periodo.")
        print()
        return

    print("  Amostras: %d | Min: %.1f ms | Media: %.1f ms | Max: %.1f ms | Ultima: %.1f ms" % (
        stats["quantidade"], stats["min"], stats["media"], stats["max"], stats["ultima"]))
    print("  Sem resposta: %d | Disponibilidade: %.2f%%" % (
        stats["sem_resposta"], stats["disponibilidade"]))
    print()
    print("  Amostras recentes:")
    for linha in linhas[-10:]:
        latencia = linha["latencia_ms"]
        print("    %s | %s | %s" % (linha["timestamp"], linha["status"],
                                    "sem resposta" if latencia is None else "%.1f ms" % latencia))
    print()


def main():
    parser = argparse.ArgumentParser(
        prog="rede",
        description="Consulta o Monitor de Rede (homeLab).",
        add_help=False)
    parser.add_argument("--resumo", action="store_true",
                        help="Mostra o resumo da rede")
    parser.add_argument("--detalhes", action="store_true",
                        help="Mostra todos os dispositivos")
    parser.add_argument("--eventos", action="store_true",
                        help="Mostra os ultimos 30 eventos")
    parser.add_argument("--discos", action="store_true",
                        help="Mostra a saude dos discos (S.M.A.R.T.)")
    parser.add_argument("--latencia", action="store_true",
                        help="Mostra o historico de latencia (--ip obrigatorio, --horas opcional)")
    parser.add_argument("--ip", default=None,
                        help="IP do dispositivo para --latencia (ex: 192.168.1.3)")
    parser.add_argument("--horas", type=int, default=24,
                        help="Janela de horas para --latencia (padrao 24)")
    parser.add_argument("-h", "--help", "--ajuda", dest="ajuda",
                        action="store_true", help="Mostra esta ajuda e sai")
    args = parser.parse_args()

    if args.ajuda:
        parser.print_help()
        return

    if args.discos:
        conn = conectar()
        if conn is None:
            return
        try:
            mostrar_discos(conn)
        finally:
            conn.close()
        return

    if args.latencia:
        if not args.ip:
            print("Informe o IP do dispositivo: rede --latencia --ip <IP> [--horas N]")
            return
        conn = conectar()
        if conn is None:
            return
        try:
            mostrar_latencia(conn, args.ip, args.horas)
        finally:
            conn.close()
        return

    if not (args.resumo or args.detalhes or args.eventos):
        args.resumo = True
        args.detalhes = True
        args.eventos = True

    conn = conectar()
    if conn is None:
        return

    try:
        if args.resumo:
            mostrar_resumo(conn)
            print()
        if args.detalhes:
            mostrar_detalhes(conn)
            print()
        if args.eventos:
            mostrar_eventos(conn)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
