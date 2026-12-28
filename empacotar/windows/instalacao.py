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

from monitor import ajustes, config, plataforma, primeira_config

import servico

AGENTE, PAINEL = "MonitorRedeAgente", "MonitorRedePainel"
SERVICOS = (AGENTE, PAINEL)
PASTA = os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "MonitorRede")
PASTA_CONFIG = os.path.join(PASTA, "config")
PASTA_DADOS = os.path.join(PASTA, "dados")
CONFIG = os.path.join(PASTA_CONFIG, "monitor-rede.env")
REGRA_FIREWALL = "Monitor de Rede"
ATALHO = os.path.join(os.path.dirname(sys.executable), "painel.url")   # o menu Iniciar aponta para ele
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


def escolher_porta(endereco, porta, espera=10):
    """A propria porta se estiver livre, senao a proxima livre; None se nenhuma servir."""
    fim = time.monotonic() + espera   # numa atualizacao, o painel antigo pode demorar a solta-la
    while not plataforma.porta_livre(endereco, porta):
        if time.monotonic() >= fim:
            return next((p for p in range(porta + 1, min(porta + 100, 65536))
                         if plataforma.porta_livre(endereco, p)), None)
        time.sleep(0.5)
    return porta


def _ajustar_porta():
    """Outro programa ja usa a porta do painel: troca, senao o servico nunca subiria."""
    cfg = config.carregar_config()
    porta = escolher_porta(cfg.host_bind, cfg.porta)
    if porta is None:
        print("AVISO: a porta %d esta ocupada e nao achei outra livre em %s" % (cfg.porta, cfg.host_bind))
    elif porta != cfg.porta:
        ajustes.salvar(cfg, {"PORTA": str(porta)})
        print("AVISO: a porta %d ja esta em uso por outro programa; o painel vai usar a %d" % (cfg.porta, porta))


def _atalho():
    cfg = config.carregar_config()
    host = "localhost" if cfg.host_bind in ("0.0.0.0", "127.0.0.1") else cfg.host_bind
    endereco = "http://%s:%d/" % (host, cfg.porta)
    print("Endereco do painel: %s" % endereco)
    try:
        with open(ATALHO, "w", encoding="ascii") as saida:
            saida.write("[InternetShortcut]\nURL=%s\n" % endereco)
    except OSError as erro:
        print("AVISO: nao consegui atualizar o atalho do painel: %s" % erro)


def instalar(arquivo_senha=None):
    """Primeira instalacao ou atualizacao: pode rodar varias vezes. Mantem config e dados."""
    senha = ler_senha(arquivo_senha)
    parados = parar()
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
    if parados:   # senao a porta pode estar ocupada por nos mesmos
        _ajustar_porta()
    try:
        _firewall()
    except (RuntimeError, OSError, subprocess.SubprocessError) as erro:
        print("AVISO: nao consegui liberar o firewall: %s" % erro)
    return iniciar()


def iniciar():
    _atalho()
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
