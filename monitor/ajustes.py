# -*- coding: utf-8 -*-
"""Configuracoes editaveis pelo painel: descricao dos campos, validacao e gravacao.

O painel grava em <base_dir>/ajustes.json, que tem prioridade sobre o .env. O .env
nao e alterado: apagar o ajustes.json volta a ele. Caminhos (BASE_DIR, DB_PATH,
DADOS_DIR) ficam de fora de proposito.
"""
import ipaddress
import json
import os
import re
import tempfile
import threading

from . import config as mconfig
from . import plataforma, primeira_config

_trava = threading.Lock()

# chave, rotulo, tipo (texto|numero|sim_nao|segredo), ajuda, minimo, maximo
GRUPOS = [
    ("Rede", [
        ("REDES", "Redes monitoradas", "texto",
         "Uma ou mais, separadas por vírgula. Ex.: 192.168.1.0/24,172.20.20.0/24", None, None),
        ("GATEWAY", "IP do gateway (roteador)", "texto", "", None, None),
        ("SERVIDOR", "IP deste servidor", "texto", "", None, None),
        ("INTERNET_ALVOS", "Alvos para testar a internet", "texto", "Basta um responder. 0 = não testar", None, None),
        ("DISPOSITIVOS_CONHECIDOS", "Dispositivos conhecidos", "texto", "IP=Nome,IP2=Nome2 (não geram alerta de novo)", None, None),
        ("SEGUIR_MAC", "Acompanhar aparelhos que trocam de IP", "sim_nao", "", None, None),
    ]),
    ("Alertas", [
        ("TELEGRAM_ATIVO", "Enviar alertas pelo Telegram", "sim_nao", "", None, None),
        ("BOT_TOKEN", "Token do bot", "segredo", "Criado no @BotFather", None, None),
        ("CHAT_ID", "ID do chat ou grupo", "texto", "Grupos têm ID negativo", None, None),
        ("LIMITE_LATENCIA", "Limite de latência (ms)", "numero", "", 1, 10000),
        ("FALHAS_PARA_OFFLINE", "Falhas seguidas até avisar queda", "numero", "", 1, 100),
        ("LEITURAS_INSTABILIDADE", "Leituras altas seguidas até avisar instabilidade", "numero", "", 1, 100),
    ]),
    ("Câmeras", [
        ("CAMERA_USER", "Usuário padrão", "texto", "Use um usuário só de visualização", None, None),
        ("CAMERA_PASS", "Senha padrão", "segredo", "", None, None),
        ("SNAPSHOT_URL_PADRAO", "URL da imagem", "texto", "{ip} é trocado pelo IP da câmera", None, None),
    ]),
    ("Acesso ao painel", [
        ("DASH_USER", "Usuário", "texto", "Mudar exige a senha atual", None, None),
        ("DASH_PASS", "Nova senha", "segredo", "Mínimo 8 caracteres. Mudar exige a senha atual", None, None),
        ("PORTA", "Porta", "numero", "Vale depois de reiniciar o serviço do painel", 1, 65535),
        ("HOST_BIND", "Endereço de escuta", "texto", "0.0.0.0 = todas as redes. Vale depois de reiniciar", None, None),
        ("PROXY_CONFIAVEL", "IP do proxy reverso", "texto", "Só se houver um (ex.: tailscale serve). Normalmente vazio", None, None),
    ]),
    ("Discos e armazenamento", [
        ("PARTICOES", "Unidades exibidas", "texto", "Separadas por vírgula. Ex.: "
         + ("C:\\,D:\\,E:\\" if plataforma.WINDOWS else "/,/mnt/dados"), None, None),
        ("SMART_INTERVALO", "Intervalo de leitura dos discos (s)", "numero", "", 60, 86400),
        ("SMART_TEMP_MAX", "Temperatura máxima (°C)", "numero", "", 20, 120),
        ("SMART_ALERTA_COOLDOWN", "Tempo entre alertas de temperatura (s)", "numero", "", 0, 604800),
    ]),
    ("Mapa", [
        ("MAPA_CENTRO_PADRAO", "Centro inicial", "texto", "lat,lng ou link do Google Maps", None, None),
        ("MAPA_ZOOM_MAX", "Zoom máximo", "numero", "", 1, 22),
        ("NOMINATIM_ATIVO", "Permitir busca de endereço", "sim_nao", "", None, None),
        ("NOMINATIM_CONTATO", "Contato enviado ao Nominatim", "texto", "E-mail ou site", None, None),
        ("NOMINATIM_URL", "Servidor de busca", "texto", "", None, None),
        ("MAPA_TILE_URL", "Servidor do mapa", "texto", "", None, None),
        ("MAPA_TILE_ATRIBUICAO", "Crédito do mapa", "texto", "Obrigatório pela licença", None, None),
    ]),
    ("Avançado", [
        ("INTERVALO", "Segundos entre varreduras", "numero", "", 5, 86400),
        ("MAX_WORKERS", "Verificações simultâneas", "numero", "", 1, 500),
        ("RETENCAO_DIAS", "Dias de histórico de latência", "numero", "", 1, 3650),
        ("RETENCAO_SMART_DIAS", "Dias de histórico dos discos", "numero", "", 1, 3650),
        ("RETENCAO_EVENTOS_DIAS", "Dias de eventos", "numero", "", 1, 3650),
    ]),
]
CAMPOS = {campo[0]: campo for _, campos in GRUPOS for campo in campos}
REINICIAR = ("PORTA", "HOST_BIND")
_OBRIGATORIOS = ("REDES", "GATEWAY", "SERVIDOR", "DASH_USER", "DASH_PASS", "HOST_BIND", "SNAPSHOT_URL_PADRAO",
                 "MAPA_TILE_URL", "MAPA_TILE_ATRIBUICAO", "NOMINATIM_URL", "PARTICOES")


class ErroAjuste(ValueError):
    pass


def como_texto(chave, valor):
    """Valor da Config no formato do .env."""
    if isinstance(valor, bool):
        return "1" if valor else "0"
    if valor is None:
        return ""
    if isinstance(valor, dict):
        return ",".join("%s=%s" % item for item in valor.items())
    if isinstance(valor, (list, tuple)):
        if chave == "INTERNET_ALVOS" and not valor:
            return "0"
        return ",".join(str(v) for v in valor)
    if isinstance(valor, float) and valor == int(valor):
        return str(int(valor))
    return str(valor)


def descrever(cfg):
    """Campos e valores atuais para o painel. Segredos: so informa se ha um definido."""
    grupos = []
    for nome, campos in GRUPOS:
        itens = []
        for chave, rotulo, tipo, ajuda, minimo, maximo in campos:
            valor = getattr(cfg, mconfig.CAMPOS[chave][0])
            item = {"chave": chave, "rotulo": rotulo, "tipo": tipo, "ajuda": ajuda, "min": minimo, "max": maximo}
            if tipo == "segredo":
                item["definido"] = bool(valor)
            else:
                item["valor"] = como_texto(chave, valor)
            itens.append(item)
        grupos.append({"nome": nome, "campos": itens})
    return grupos


def opcoes(enderecos=plataforma.enderecos_locais, unidades=plataforma.unidades_disco):
    """O que este computador tem para marcar no painel, sem limite de quantidade.

    REDES: uma por rede dos IPs de todas as placas (a mesma placa pode ter varios IPs).
    PARTICOES: as unidades de disco que da para ler agora, com o tamanho total em bytes.
    """
    redes = []
    for endereco in enderecos():
        rede = primeira_config.rede_monitorada(endereco["ip"], endereco["prefixo"])
        if any(r["valor"] == rede for r in redes):
            continue
        redes.append({"valor": rede, "ip": endereco["ip"], "adaptador": endereco["adaptador"],
                      "principal": endereco["principal"]})
    return {"REDES": redes, "PARTICOES": [{"valor": u, "total": total} for u, total in unidades()]}


def _ip(texto, rotulo):
    try:
        ipaddress.IPv4Address(texto)
    except ValueError:
        raise ErroAjuste("%s: IP inválido (%s)" % (rotulo, texto))


def validar(valores):
    """{chave: valor} do painel -> {chave: texto} pronto para gravar. Lanca ErroAjuste."""
    if not isinstance(valores, dict) or not valores:
        raise ErroAjuste("nada para salvar")
    limpos = {}
    for chave, valor in valores.items():
        if chave not in CAMPOS:
            raise ErroAjuste("configuração desconhecida: %s" % chave)
        _, rotulo, tipo, _, minimo, maximo = CAMPOS[chave]
        if isinstance(valor, bool):
            valor = "1" if valor else "0"
        texto = str("" if valor is None else valor)
        if tipo != "segredo":
            texto = texto.strip()
        if len(texto) > 4000 or re.search(r"[\x00-\x1f\x7f]", texto):
            raise ErroAjuste("%s: texto muito longo ou com caracteres inválidos" % rotulo)
        if not texto:
            if tipo == "numero" or chave in _OBRIGATORIOS:
                raise ErroAjuste("%s: não pode ficar vazio" % rotulo)
            limpos[chave] = ""
            continue
        try:
            convertido = mconfig.CAMPOS[chave][1](texto)
        except (TypeError, ValueError):
            raise ErroAjuste("%s: valor inválido" % rotulo)
        if tipo == "numero" and not minimo <= convertido <= maximo:   # nan tambem cai aqui
            raise ErroAjuste("%s: deve ficar entre %s e %s" % (rotulo, minimo, maximo))
        if chave in ("GATEWAY", "SERVIDOR", "HOST_BIND"):
            _ip(texto, rotulo)
        elif chave == "REDES":
            for rede in convertido:
                try:
                    ipaddress.IPv4Network(rede, strict=False)
                except ValueError:
                    raise ErroAjuste("%s: rede inválida (%s)" % (rotulo, rede))
        elif chave == "DISPOSITIVOS_CONHECIDOS":
            for item in texto.split(","):
                if item.strip():
                    ip, igual, nome = item.partition("=")
                    if not igual or not nome.strip():
                        raise ErroAjuste("%s: use IP=Nome (%s)" % (rotulo, item.strip()))
                    _ip(ip.strip(), rotulo)
        elif chave == "SNAPSHOT_URL_PADRAO" and not re.match(r"^https?://[^/]", texto, re.IGNORECASE):
            raise ErroAjuste("%s: deve começar com http:// ou https://" % rotulo)
        elif chave == "DASH_USER" and ":" in texto:
            raise ErroAjuste("%s: não pode ter dois-pontos" % rotulo)
        limpos[chave] = texto
    return limpos


def salvar(cfg, novos):
    """Junta aos ajustes ja gravados. A troca do arquivo e atomica."""
    caminho = cfg.caminho_ajustes
    with _trava:
        atuais = mconfig.ler_ajustes(caminho)[0]
        atuais.update(novos)
        # mkstemp cria com 0600: o arquivo guarda senhas
        descritor, temporario = tempfile.mkstemp(prefix=".ajustes-", dir=os.path.dirname(caminho))
        try:
            with os.fdopen(descritor, "w", encoding="utf-8") as saida:
                json.dump(atuais, saida, ensure_ascii=False, indent=2)
                saida.flush()
                os.fsync(saida.fileno())
            plataforma.tentar_arquivo(lambda: os.replace(temporario, caminho))
        except BaseException:
            os.unlink(temporario)
            raise
