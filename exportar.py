#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Exporta dados do Monitor de Rede para CSV, JSON ou KML (Google Earth).

Uso:
    python3 exportar.py dispositivos [--formato csv|json] [--limite N] [--saida arquivo]
    python3 exportar.py eventos      [--formato csv|json] [--limite N] [--saida arquivo]
    python3 exportar.py discos       [--formato csv|json] [--limite N] [--saida arquivo]
    python3 exportar.py latencia --ip <IP> [--horas N] [--limite N] [--formato csv|json] [--saida arquivo]
    python3 exportar.py pontos [--formato kml|csv|json] [--mapa-id N] [--saida arquivo]
"""
import argparse
import sys

from monitor import config as mconfig
from monitor import db, exportacao


def main():
    parser = argparse.ArgumentParser(
        prog="exportar.py", description="Exporta dados do Monitor de Rede para CSV, JSON ou KML.")
    sub = parser.add_subparsers(dest="comando", required=True)
    padroes = {"dispositivos": ("csv", None), "eventos": ("csv", 100),
               "discos": ("csv", None), "latencia": ("json", None)}
    for nome, (formato, limite) in padroes.items():
        p = sub.add_parser(nome, help="Exporta %s" % nome)
        p.add_argument("--formato", choices=["csv", "json"], default=formato)
        p.add_argument("--limite", type=int, default=limite)
        p.add_argument("--saida", help="Caminho do arquivo de saida (padrao: tela)")
        if nome == "latencia":
            p.add_argument("--ip", required=True)
            p.add_argument("--horas", type=int, default=24)
    p = sub.add_parser("pontos", help="Exporta os pontos dos mapas geograficos (KML abre no Google Earth)")
    p.add_argument("--formato", choices=["kml", "csv", "json"], default="kml")
    p.add_argument("--mapa-id", type=int, default=None, help="So este mapa (padrao: todos os geograficos)")
    p.add_argument("--saida", help="Caminho do arquivo de saida (padrao: tela)")
    args = parser.parse_args()

    cfg = mconfig.carregar_config()
    conn = db.conectar(cfg.caminho_banco, somente_leitura=True)
    if conn is None:
        print("Banco nao encontrado: %s" % cfg.caminho_banco, file=sys.stderr)
        return 1
    try:
        if args.comando == "pontos":
            conteudo, _ = exportacao.gerar_pontos(conn, args.formato, args.mapa_id, cfg.limite_latencia)
        else:
            conteudo, _ = exportacao.gerar(conn, args.comando, args.formato, args.limite,
                                           getattr(args, "ip", None), getattr(args, "horas", 24))
    except ValueError as erro:
        print("Erro: %s" % erro, file=sys.stderr)
        return 1
    finally:
        conn.close()

    if args.saida:
        with open(args.saida, "w", encoding="utf-8", newline="") as arquivo:
            arquivo.write(conteudo)
        print("Exportado para: %s" % args.saida)
    else:
        sys.stdout.write(conteudo)
    return 0


if __name__ == "__main__":
    sys.exit(main())
