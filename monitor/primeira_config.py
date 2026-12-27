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


def rede_monitorada(ip, prefixo):
    """A rede a varrer para um IP deste computador: a dele, ou so o /24 se for maior que /22."""
    rede = ipaddress.ip_interface("%s/%s" % (ip, prefixo)).network
    if rede.prefixlen < MENOR_PREFIXO:
        rede = ipaddress.ip_network("%s/24" % ip, strict=False)
    return str(rede)


def detectar_rede(enderecos=plataforma.enderecos_locais):
    """{REDES, GATEWAY, SERVIDOR, DISPOSITIVOS_CONHECIDOS} pela placa da rota padrao, ou {}.

    A placa pode ter mais de um IP (ex.: 192.168.1.200/24 e 172.20.20.1/24): todas as
    redes dela entram em REDES. Placas virtuais (WSL, Hyper-V, VPN) ficam de fora;
    o painel mostra todas para escolher.
    """
    da_placa = [e for e in enderecos() if e["principal"]]
    base = next((e for e in da_placa if e["gateway"]), None)
    if not base:
        return {}
    redes, conhecidos = [], ["%s=Roteador" % base["gateway"]]
    for endereco in da_placa:
        rede = rede_monitorada(endereco["ip"], endereco["prefixo"])
        if rede not in redes:
            redes.append(rede)
        conhecidos.append("%s=Servidor" % endereco["ip"])   # os outros IPs sao este mesmo computador
    return {"REDES": ",".join(redes), "GATEWAY": base["gateway"], "SERVIDOR": base["ip"],
            "DISPOSITIVOS_CONHECIDOS": ",".join(conhecidos)}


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
    valores.update(rede)   # sem rede detectada ficam os exemplos do modelo
    return aplicar(texto, valores)


if __name__ == "__main__":
    sys.stdout.write(gerar(sys.argv[1], sys.argv[2]))
