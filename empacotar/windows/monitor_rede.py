# -*- coding: utf-8 -*-
"""MonitorRede.exe: um programa so para os servicos, a consulta e a instalacao."""
import ctypes
import os
import sys
import threading
import time

AJUDA = """Uso: MonitorRede.exe <comando>   (abra o terminal como administrador)

  consultar [opcoes]     situacao da rede (consultar --ajuda)
  exportar <tipo> [...]  CSV, JSON ou KML (exportar --help)
  reiniciar              reinicia os servicos (depois de mudar a porta, por exemplo)
  iniciar | parar        liga ou desliga os servicos
  instalar | desinstalar usados pelo instalador
"""


class LogRotativo:
    """Saida dos servicos em arquivo UTF-8: ate 3 arquivos de 5 MB."""
    MAXIMO, COPIAS = 5 * 1024 * 1024, 2
    encoding = "utf-8"

    def __init__(self, caminho):
        self.caminho = caminho
        self._trava = threading.Lock()
        self._arquivo = open(caminho, "a", encoding="utf-8", errors="replace")

    def write(self, texto):
        with self._trava:
            self._arquivo.write(texto)
            self._arquivo.flush()
            if self._arquivo.tell() > self.MAXIMO:
                self._girar()
        return len(texto)

    def _girar(self):
        self._arquivo.close()
        try:
            for i in range(self.COPIAS, 0, -1):
                origem = self.caminho if i == 1 else "%s.%d" % (self.caminho, i - 1)
                if os.path.exists(origem):
                    os.replace(origem, "%s.%d" % (self.caminho, i))
        except OSError:
            pass   # alguem esta com o log aberto: continua no mesmo arquivo
        self._arquivo = open(self.caminho, "a", encoding="utf-8", errors="replace")

    def flush(self):
        pass

    def isatty(self):
        return False


class Copia:
    """Escreve no console e num arquivo: o instalador roda isto com a janela oculta."""

    def __init__(self, console, arquivo):
        self.console, self.arquivo = console, arquivo

    def write(self, texto):
        self.arquivo.write(texto)
        if self.console is not None:
            self.console.write(texto)
        return len(texto)

    def flush(self):
        if self.console is not None:
            self.console.flush()


def _elevar(comando):
    """Pede permissao de administrador (janela do Windows) para o proprio comando."""
    return ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, comando, None, 1) > 32


def main():
    import instalacao

    os.environ["MONITOR_ENV_FILE"] = instalacao.CONFIG
    comando, resto = (sys.argv[1] if len(sys.argv) > 1 else ""), sys.argv[2:]

    if comando == "servico" and resto and resto[0] in ("agente", "painel"):
        import servico
        sys.stdout = sys.stderr = LogRotativo(os.path.join(instalacao.PASTA_DADOS, "logs", resto[0] + ".log"))
        sys.argv = sys.argv[:1]

        def funcao():
            if resto[0] == "agente":
                import agente_rede
                agente_rede.main()
            else:
                from dashboard import api
                api.main()
        servico.executar(instalacao.AGENTE if resto[0] == "agente" else instalacao.PAINEL, funcao)
        return 1

    for saida in (sys.stdout, sys.stderr):   # nomes e icones fora da pagina de codigo do console
        if saida is not None:
            saida.reconfigure(encoding="utf-8", errors="replace")
    if comando not in ("consultar", "exportar", "instalar", "desinstalar", "iniciar", "parar", "reiniciar"):
        print(AJUDA)
        return 0 if comando in ("", "ajuda", "--help", "-h", "/?") else 2
    if not ctypes.windll.shell32.IsUserAnAdmin():
        if comando in ("iniciar", "parar", "reiniciar") and _elevar(comando):
            return 0
        print("Abra o terminal como administrador para usar este comando.", file=sys.stderr)
        return 1

    if comando in ("consultar", "exportar"):
        sys.argv = [comando] + resto
        if comando == "exportar":
            import exportar
            return exportar.main()
        import rede_cli
        return rede_cli.main()
    try:
        if comando == "instalar":
            logs = os.path.join(instalacao.PASTA_DADOS, "logs")
            os.makedirs(logs, exist_ok=True)
            registro = LogRotativo(os.path.join(logs, "instalacao.log"))
            sys.stdout, sys.stderr = Copia(sys.stdout, registro), Copia(sys.stderr, registro)
            print(time.strftime("[%Y-%m-%d %H:%M:%S] Instalando"))
            ok = instalacao.instalar(resto[0] if resto else None)
        elif comando == "reiniciar":
            ok = instalacao.parar() and instalacao.iniciar()
        else:
            ok = getattr(instalacao, comando)()
    except Exception as erro:
        print("ERRO: %s" % erro, file=sys.stderr)
        return 1
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
