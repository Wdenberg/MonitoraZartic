# -*- coding: utf-8 -*-
"""Gera o arquivo de configuracao da primeira instalacao a partir do .env.example.

Uso: python3 -m monitor.primeira_config <modelo> <pasta-de-dados>   (escreve na saida padrao)
Preenche a rede local detectada e uma senha aleatoria para o painel.
"""
import ipaddress
import re
import secrets
import sys

from . import plataforma

MENOR_PREFIXO = 22   # rede maior que isso: varre so o /24 do servidor


def detectar_rede(interface=plataforma.interface_principal):
    """{REDES, GATEWAY, SERVIDOR} pela rota padrao, ou {} se nao der para saber."""
    achado = interface()
    if not achado:
        return {}
    ip, prefixo, gateway = achado
    rede = ipaddress.ip_interface("%s/%s" % (ip, prefixo)).network
    if rede.prefixlen < MENOR_PREFIXO:
        rede = ipaddress.ip_network("%s/24" % ip, strict=False)
    return {"REDES": str(rede), "GATEWAY": gateway, "SERVIDOR": ip}


def aplicar(texto, valores):
    """Troca (ou descomenta) CHAVE=valor no modelo; acrescenta no fim se nao existir."""
    for chave, valor in valores.items():
        linha = "%s=%s" % (chave, valor)
        texto, trocas = re.subn(r"(?m)^(?:# ?)?%s=.*$" % chave, lambda _: linha, texto, count=1)
        if not trocas:
            texto = texto.rstrip("\n") + "\n" + linha + "\n"
    return texto


def gerar(modelo, pasta_dados, senha=None):
    with open(modelo, encoding="utf-8") as arquivo:
        texto = arquivo.read()
    rede = detectar_rede()
    valores = {"BASE_DIR": pasta_dados, "DASH_PASS": senha or secrets.token_urlsafe(15),
               "PARTICOES": ",".join(plataforma.particoes_padrao())}
    valores.update(rede)
    if rede:   # os nomes de exemplo do modelo sao de outra rede
        valores["DISPOSITIVOS_CONHECIDOS"] = "%s=Roteador,%s=Servidor" % (rede["GATEWAY"], rede["SERVIDOR"])
    return aplicar(texto, valores)


if __name__ == "__main__":
    sys.stdout.write(gerar(sys.argv[1], sys.argv[2]))
