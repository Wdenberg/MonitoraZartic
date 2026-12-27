# PyInstaller: pyinstaller empacotar/windows/MonitorRede.spec
import os
import shutil
RAIZ = os.path.dirname(os.path.dirname(SPECPATH))
# Sem o ponto no nome: arquivos ocultos ficam fora do curinga do Inno Setup
os.makedirs(workpath, exist_ok=True)
MODELO = shutil.copy(os.path.join(RAIZ, ".env.example"), os.path.join(workpath, "monitor-rede.env.modelo"))
estaticos = [(os.path.join(RAIZ, "dashboard", nome), "dashboard") for nome in ("index.html", "app.js", "style.css")]
analise = Analysis(
    [os.path.join(SPECPATH, "monitor_rede.py")],
    pathex=[RAIZ, SPECPATH],
    datas=estaticos + [(os.path.join(RAIZ, "dashboard", "vendor"), "dashboard/vendor"),
                       (MODELO, "modelo")],
    hiddenimports=["agente_rede", "rede_cli", "exportar", "dashboard.api"],
    excludes=["tkinter", "unittest", "pydoc", "dotenv"],
)
exe = EXE(PYZ(analise.pure), analise.scripts, [], exclude_binaries=True, name="MonitorRede", console=True, upx=False)
COLLECT(exe, analise.binaries, analise.datas, name="MonitorRede", upx=False)
