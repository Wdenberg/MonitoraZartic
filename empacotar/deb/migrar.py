"""Leva uma instalacao manual (/opt/monitor-rede) para o pacote.

Uso: sudo monitor-rede migrar [pasta-antiga]
Copia configuracao, banco e plantas; troca os servicos antigos pelos do pacote.
A pasta antiga nao e alterada: serve de volta atras.
"""
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from monitor.primeira_config import aplicar  # noqa: E402

CONF = "/etc/monitor-rede/monitor-rede.env"
DADOS = "/var/lib/monitor-rede"
ANTIGOS = ["agente_rede.service", "dashboard_api.service"]
NOVOS = ["monitor-rede-agente.service", "monitor-rede-painel.service"]
SENHA_EXEMPLO = "troque-por-uma-senha-forte"


def ler_env(caminho):
    valores = {}
    with open(caminho, encoding="utf-8") as arquivo:
        texto = arquivo.read()
    for linha in texto.splitlines():
        linha = linha.strip()
        if linha and not linha.startswith("#") and "=" in linha:
            chave, valor = linha.split("=", 1)
            valores[chave.strip()] = valor.strip().strip("\"'")
    return texto, valores


def systemctl(*args):
    return subprocess.run(["systemctl"] + list(args)).returncode == 0


def guardar(caminho):
    """Renomeia o que ja existir no destino em vez de apagar."""
    if os.path.exists(caminho):
        copia = "%s.antes-da-migracao-%s" % (caminho, time.strftime("%Y%m%d%H%M%S"))
        os.rename(caminho, copia)
        print("  ja existia: guardado em %s" % copia)


def copiar(origem, texto, valores):
    banco = valores.get("DB_PATH") or os.path.join(origem, "rede_monitor.db")
    if os.path.exists(banco):
        destino = os.path.join(DADOS, "rede_monitor.db")
        guardar(destino)
        for sufixo in ("-wal", "-shm"):
            if os.path.exists(destino + sufixo):
                os.remove(destino + sufixo)
        de, para = sqlite3.connect(banco), sqlite3.connect(destino)
        try:
            de.backup(para)   # inclui o que ainda estiver no -wal
            if para.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("a copia do banco nao passou na verificacao")
        finally:
            de.close()
            para.close()
        print("  banco copiado")
    pasta = valores.get("DADOS_DIR") or os.path.join(origem, "dados")
    if os.path.isdir(pasta):
        destino = os.path.join(DADOS, "dados")
        guardar(destino)
        shutil.copytree(pasta, destino)
        print("  plantas copiadas")
    for nome in ("config.json", "ajustes.json"):
        if os.path.isfile(os.path.join(origem, nome)):
            guardar(os.path.join(DADOS, nome))
            shutil.copy(os.path.join(origem, nome), os.path.join(DADOS, nome))
            print("  %s copiado" % nome)

    trocas = {"BASE_DIR": DADOS}
    for chave in ("DB_PATH", "DADOS_DIR"):
        if chave in valores:
            trocas[chave] = ""        # vazio = padrao, dentro de BASE_DIR
    if valores.get("DASH_PASS", "") in ("", SENHA_EXEMPLO):
        trocas["DASH_PASS"] = secrets.token_urlsafe(15)
        print("  a senha do painel era a de exemplo: gerei outra (veja DASH_PASS em %s)" % CONF)
    guardar(CONF)
    with open(os.open(CONF, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640), "w", encoding="utf-8") as saida:
        saida.write(aplicar(texto, trocas))
    shutil.chown(CONF, "root", "monitor-rede")
    print("  configuracao copiada")

    for raiz, _, arquivos in os.walk(DADOS):
        shutil.chown(raiz, "root", "monitor-rede")
        os.chmod(raiz, 0o2770)
        for nome in arquivos:
            caminho = os.path.join(raiz, nome)
            if not os.path.islink(caminho):
                shutil.chown(caminho, "root", "monitor-rede")
                os.chmod(caminho, 0o660)


def main():
    origem = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else "/opt/monitor-rede")
    if os.geteuid() != 0:
        sys.exit("Rode com sudo: sudo monitor-rede migrar")
    if not os.path.isfile(os.path.join(origem, ".env")):
        sys.exit("Nao achei %s/.env. Informe a pasta: sudo monitor-rede migrar /caminho" % origem)
    texto, valores = ler_env(os.path.join(origem, ".env"))
    print("Migrando de %s..." % origem)
    existentes = [u for u in ANTIGOS if os.path.exists("/etc/systemd/system/" + u)]
    systemctl("stop", *NOVOS)
    if existentes:
        systemctl("stop", *existentes)
    try:
        copiar(origem, texto, valores)
    except Exception as erro:
        print("ERRO: %s. Nada foi trocado; religando os servicos antigos." % erro, file=sys.stderr)
        if existentes:
            systemctl("start", *existentes)
        return 1
    if existentes:
        systemctl("disable", "--quiet", *existentes)
    systemctl("enable", "--quiet", *NOVOS)
    systemctl("start", *NOVOS)
    time.sleep(3)
    ok = all(systemctl("is-active", "--quiet", u) for u in NOVOS)
    print("Pronto: servicos do pacote no ar." if ok else
          "Os servicos novos nao subiram. Veja: journalctl -u monitor-rede-painel -u monitor-rede-agente")
    print("A pasta %s ficou intacta. Para voltar atras:" % origem)
    print("  sudo systemctl disable --now %s" % " ".join(NOVOS))
    if existentes:
        print("  sudo systemctl enable --now %s" % " ".join(existentes))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
