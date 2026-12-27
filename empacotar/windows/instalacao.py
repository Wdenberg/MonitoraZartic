# -*- coding: utf-8 -*-
"""Instala e remove os servicos, a pasta de dados e a regra do firewall (como administrador).

Usa identificadores (SID) em vez de nomes como "Administradores", que mudam com o idioma.
"""
import hashlib
import os
import struct
import subprocess
import sys
import time

from monitor import ajustes, plataforma, primeira_config

import servico

AGENTE, PAINEL = "MonitorRedeAgente", "MonitorRedePainel"
SERVICOS = (AGENTE, PAINEL)
PASTA = os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "MonitorRede")
PASTA_CONFIG = os.path.join(PASTA, "config")
PASTA_DADOS = os.path.join(PASTA, "dados")
CONFIG = os.path.join(PASTA_CONFIG, "monitor-rede.env")
REGRA_FIREWALL = "Monitor de Rede"
_SISTEMA, _ADMINS = "*S-1-5-18", "*S-1-5-32-544"
_SYSTEM32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")


def sid_do_servico(nome):
    """SID da conta virtual "NT SERVICE\\<nome>", derivado do nome do servico."""
    resumo = hashlib.sha1(nome.upper().encode("utf-16-le")).digest()
    return "S-1-5-80-" + "-".join(str(n) for n in struct.unpack("<5L", resumo))


def _rodar(programa, *argumentos, falhar=True):
    processo = plataforma.executar([os.path.join(_SYSTEM32, programa + ".exe")] + list(argumentos), 60)
    if processo.returncode and falhar:
        saida = (processo.stdout + processo.stderr).decode("mbcs" if plataforma.WINDOWS else "utf-8", "replace")
        raise RuntimeError("%s %s: codigo %d. %s" % (programa, argumentos[0], processo.returncode, saida.strip()))
    return processo.returncode


def ler_senha(caminho):
    """Senha digitada no instalador, ou None (gera uma). Lanca ValueError se nao servir."""
    if not caminho:
        return None
    with open(caminho, encoding="utf-8-sig") as arquivo:
        senha = arquivo.read().rstrip("\r\n")
    if not senha:
        return None
    ajustes.validar({"DASH_PASS": senha})
    if len(senha) < 8 or senha != senha.strip() or senha[0] in "\"'":
        raise ValueError("a senha precisa de 8 caracteres e nao pode comecar com aspas nem ter espaco nas pontas")
    return senha


def _permissoes():
    painel = "*" + sid_do_servico(PAINEL)
    _rodar("icacls", PASTA, "/setowner", _ADMINS, "/T", "/C", "/Q")
    _rodar("icacls", PASTA, "/reset", "/T", "/C", "/Q")          # descarta permissoes anteriores
    _rodar("icacls", PASTA, "/inheritance:r", "/grant:r", _SISTEMA + ":(OI)(CI)F",
           _ADMINS + ":(OI)(CI)F", painel + ":(OI)(CI)RX", "/Q")
    _rodar("icacls", PASTA_DADOS, "/grant", painel + ":(OI)(CI)M", "/Q")


def _servicos():
    executavel = sys.executable
    for nome, papel, titulo, conta in (
            (AGENTE, "agente", "Monitor de Rede - Agente", "LocalSystem"),        # o smartctl exige
            (PAINEL, "painel", "Monitor de Rede - Painel web", "NT SERVICE\\" + PAINEL)):
        comando = '"%s" servico %s' % (executavel, papel)
        if servico.estado(nome) is None:
            _rodar("sc", "create", nome, "binPath=", comando,
                   "start=", "delayed-auto", "obj=", conta, "DisplayName=", titulo)
        else:
            servico.mudar_comando(nome, comando)
        if _rodar("sc", "failure", nome, "reset=", "86400",
                  "actions=", "restart/10000/restart/30000/restart/60000", falhar=False):
            print("AVISO: %s nao vai reiniciar sozinho se falhar" % nome)


def _firewall():
    _rodar("netsh", "advfirewall", "firewall", "delete", "rule", "name=" + REGRA_FIREWALL, falhar=False)
    # Pelo programa, e nao pela porta: continua valendo se a porta mudar no painel.
    # So redes privadas e Tailscale (100.64.0.0/10), qualquer que seja o perfil da rede.
    _rodar("netsh", "advfirewall", "firewall", "add", "rule", "name=" + REGRA_FIREWALL, "dir=in", "action=allow",
           "protocol=TCP", "program=" + sys.executable, "profile=any",
           "remoteip=LocalSubnet,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10")


def instalar(arquivo_senha=None):
    """Primeira instalacao ou atualizacao: pode rodar varias vezes. Mantem config e dados."""
    senha = ler_senha(arquivo_senha)
    parar()
    for pasta in (PASTA_CONFIG, os.path.join(PASTA_DADOS, "logs")):
        os.makedirs(pasta, exist_ok=True)
    _servicos()         # antes das permissoes: a conta do painel nasce com o servico
    _permissoes()
    if not os.path.exists(CONFIG):
        modelo = os.path.join(plataforma.pasta_programa(), "modelo", "monitor-rede.env.modelo")
        with open(CONFIG + ".tmp", "w", encoding="utf-8") as saida:
            saida.write(primeira_config.gerar(modelo, PASTA_DADOS, senha))
        os.replace(CONFIG + ".tmp", CONFIG)
        print("Configuracao criada em %s" % CONFIG)
    try:
        _firewall()
    except (RuntimeError, OSError, subprocess.SubprocessError) as erro:
        print("AVISO: nao consegui liberar o firewall: %s" % erro)
    return iniciar()


def iniciar():
    for nome in SERVICOS:
        servico.iniciar(nome)
    time.sleep(3)   # um erro de configuracao derruba o servico logo depois de subir
    ok = True
    for nome in SERVICOS:
        no_ar = servico.estado(nome) == servico.RODANDO
        ok = ok and no_ar
        print("%s: %s" % (nome, "no ar" if no_ar else "NAO SUBIU (veja %s)" % os.path.join(PASTA_DADOS, "logs")))
    return ok


def parar():
    paradas = [servico.parar(nome) for nome in reversed(SERVICOS)]
    return all(paradas)


def desinstalar():
    parar()
    for nome in SERVICOS:
        if servico.estado(nome) is not None:
            _rodar("sc", "delete", nome)
    _rodar("netsh", "advfirewall", "firewall", "delete", "rule", "name=" + REGRA_FIREWALL, falhar=False)
    print("Servicos removidos. Configuracao e dados continuam em %s" % PASTA)
    return True
