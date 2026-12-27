#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Agente de monitoramento de rede.

A cada INTERVALO segundos:
  * faz ping em paralelo em todos os IPs das REDES configuradas;
  * para dispositivos com "portas" cadastradas, testa tambem as portas TCP
    (util para cameras/servidores que bloqueiam ping);
  * le a tabela ARP ("ip neigh") para descobrir MACs;
  * grava estado, historico de latencia e eventos no SQLite;
  * envia notificacoes pelo Telegram (fila em segundo plano).

Para evitar alertas em excesso, ha histerese:
  * um dispositivo so passa a OFFLINE (evento SAIU) depois de
    FALHAS_PARA_OFFLINE varreduras seguidas sem resposta;
  * INSTABILIDADE so e alertada depois de LEITURAS_INSTABILIDADE leituras
    seguidas acima do limite, e so e "limpa" depois do mesmo numero abaixo.

Execucao: python3 /opt/monitor-rede/agente_rede.py [--help]
"""

import argparse
import concurrent.futures
import html
import json
import platform
import socket
import sqlite3
import threading
import time
import urllib.error
import urllib.request

from monitor import config as mconfig
from monitor import db, plataforma
from monitor.constantes import ICONE_EVENTO, ICONE_PADRAO


def log(mensagem):
    print("[%s] %s" % (db.agora(), mensagem), flush=True)


def formatar_data_hora(data_hora):
    """Converte 'YYYY-MM-DD HH:MM:SS' para 'DD/MM/YYYY às HH:MM:SS'."""
    try:
        data_part, hora_part = data_hora.split(" ")
        ano, mes, dia = data_part.split("-")
        return "%s/%s/%s às %s" % (dia, mes, ano, hora_part)
    except (AttributeError, ValueError):
        return data_hora or ""


# ---------------------------------------------------------------------------
# Telegram: fila + thread de envio (a varredura nunca espera a internet)
# ---------------------------------------------------------------------------

class NotificadorTelegram:
    """Fila gravada no SQLite: a mensagem so sai dela depois de entregue.

    Assim o alerta de queda da internet chega quando a conexao volta, mesmo que
    o agente tenha sido reiniciado nesse meio tempo.
    """
    LIMITE_TEXTO = 3800          # Telegram aceita 4096; deixa folga
    JANELA_AGRUPAMENTO = 3.0     # segundos para juntar mensagens em rajada
    MAX_FILA = 500
    ESPERA_MAX = 120             # teto do intervalo entre tentativas (s)

    def __init__(self, bot_token, chat_id, ativo=True, caminho_banco=None):
        self.caminho_banco = caminho_banco
        self._acordar = threading.Event()
        self._falhas = 0
        self._uma_por_vez = False
        self._thread = None
        self.configurar(bot_token, chat_id, ativo)

    def configurar(self, bot_token, chat_id, ativo=True):
        """Tambem usado quando o painel muda as configuracoes com o agente no ar."""
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.ativo = bool(ativo and bot_token and chat_id and self.caminho_banco)
        if self.ativo and self._thread is None:
            self._thread = threading.Thread(target=self._trabalhar, name="telegram", daemon=True)
            self._thread.start()
        self._acordar.set()

    def enviar(self, mensagem_html):
        if not self.ativo:
            return
        try:
            # Conexao propria: enviar() e chamado de mais de uma thread
            conn = db.conectar(self.caminho_banco)
            try:
                descartadas = db.fila_telegram_adicionar(conn, mensagem_html, self.MAX_FILA)
            finally:
                conn.close()
        except sqlite3.Error as erro:
            log("[Telegram] Nao foi possivel enfileirar a mensagem: %s" % erro)
            return
        if descartadas:
            log("[Telegram] Fila cheia - %d mensagem(ns) antiga(s) descartada(s)" % descartadas)
        self._acordar.set()

    def _trabalhar(self):
        conn = None
        while True:
            try:
                if conn is None:
                    conn = db.conectar(self.caminho_banco)
                pausa = self.enviar_pendentes(conn)
            except Exception as erro:
                log("[Telegram] Erro na fila: %s" % type(erro).__name__)
                pausa = 30
            if pausa:
                time.sleep(pausa)
            else:
                self._acordar.wait()
                self._acordar.clear()
                time.sleep(self.JANELA_AGRUPAMENTO)

    def _proximo_lote(self, conn):
        ids, partes, tamanho = [], [], 0
        for id_, mensagem in db.fila_telegram_listar(conn):
            if partes and (self._uma_por_vez or tamanho + len(mensagem) + 2 > self.LIMITE_TEXTO):
                break
            ids.append(id_)
            partes.append(mensagem)
            tamanho += len(mensagem) + 2
        return ids, "\n\n".join(partes)

    def enviar_pendentes(self, conn):
        """Envia ate esvaziar a fila (devolve 0) ou falhar (segundos ate tentar de novo)."""
        while self.ativo:
            ids, texto = self._proximo_lote(conn)
            if not ids:
                return 0
            resultado, espera = self._postar(texto)
            if resultado == "falha":
                self._falhas += 1
                return espera or min(self.ESPERA_MAX, 5 * 2 ** min(self._falhas - 1, 10))
            self._falhas = 0
            if resultado == "rejeitada" and len(ids) > 1:
                self._uma_por_vez = True   # isola a mensagem com problema
                continue
            if resultado == "rejeitada":
                log("[Telegram] Mensagem recusada pelo Telegram - descartada")
            self._uma_por_vez = False
            db.fila_telegram_remover(conn, ids)
        return 0

    def _postar(self, texto):
        """Uma tentativa. Devolve (resultado, espera): "ok", "falha" (tentar de novo)
        ou "rejeitada" (o conteudo e invalido: repetir nao adianta)."""
        url = "https://api.telegram.org/bot%s/sendMessage" % self.bot_token
        dados = json.dumps({"chat_id": self.chat_id, "text": texto,
                            "parse_mode": "HTML"}).encode("utf-8")
        requisicao = urllib.request.Request(
            url, data=dados, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(requisicao, timeout=10) as resposta:
                resposta.read()
            return "ok", 0
        except urllib.error.HTTPError as erro:
            try:
                corpo = json.loads(erro.read().decode("utf-8"))
                descricao = str(corpo.get("description") or "")
                espera = int((corpo.get("parameters") or {}).get("retry_after") or 0)
            except Exception:
                descricao, espera = "", 0
            log("[Telegram] Falha no envio: HTTP %d %s" % (erro.code, descricao))
            if erro.code == 400 and any(p in descricao.lower() for p in ("parse", "too long", "empty")):
                return "rejeitada", 0
            return "falha", espera
        except Exception as erro:  # rede fora, timeout, etc.
            # Nao loga a URL (contem o token)
            log("[Telegram] Falha no envio (fica na fila): %s" %
                (getattr(erro, "reason", None) or type(erro).__name__))
            return "falha", 0


def registrar_evento(conn, notificador, tipo, ip, descricao, notificar=True):
    """Grava o evento no SQLite e (se permitido) envia para o Telegram."""
    instante = db.agora()
    conn.execute("INSERT INTO eventos (timestamp, tipo, ip, descricao) VALUES (?,?,?,?)",
                 (instante, tipo, ip, descricao))
    conn.execute("UPDATE dispositivos SET contador_eventos = contador_eventos + 1 WHERE ip = ?",
                 (ip,))
    conn.commit()
    log("[%s] %s - %s%s" % (tipo, ip, descricao, "" if notificar else " (silenciado)"))
    if not notificar or notificador is None:
        return

    linha = conn.execute("SELECT nome, status FROM dispositivos WHERE ip = ?", (ip,)).fetchone()
    nome = (linha["nome"] if linha else "") or ""
    status = (linha["status"] if linha else "") or ""
    e = html.escape  # nomes/descricoes podem conter < > &
    notificador.enviar(
        "%s <b>%s</b>\n<b>Nome:</b> %s\n<b>IP:</b> %s\n<b>Status:</b> %s\n"
        "<b>Detalhes:</b> %s\n<b>Data/Hora:</b> %s" % (
            ICONE_EVENTO.get(tipo, ICONE_PADRAO), e(tipo), e(nome), e(ip), e(status),
            e(descricao), e(formatar_data_hora(instante))))


# ---------------------------------------------------------------------------
# S.M.A.R.T.
# ---------------------------------------------------------------------------

def _smartctl_json(dispositivo):
    """Executa 'smartctl -j -a <dispositivo>' e retorna o dict JSON (ou None)."""
    try:
        processo = plataforma.executar([plataforma.caminho_smartctl(), "-j", "-a", dispositivo], 20)
    except FileNotFoundError:
        log("[SMART] smartctl nao instalado (apt install smartmontools)")
        return None
    except Exception as erro:
        log("[SMART] Nao foi possivel executar smartctl em %s: %s" % (dispositivo, erro))
        return None
    # smartctl usa bits no codigo de saida; bits 0-1 = erro de execucao
    if processo.returncode & 0b11:
        log("[SMART] smartctl %s falhou (rc=%d)" % (dispositivo, processo.returncode))
        return None
    try:
        return json.loads(processo.stdout.decode("utf-8", errors="replace"))
    except ValueError as erro:
        log("[SMART] Resposta JSON invalida de %s: %s" % (dispositivo, erro))
        return None


def _extrair_status_smart(dados):
    """PASSED/FAILED/UNKNOWN. Suporta o formato oficial do smartctl e variantes."""
    status = dados.get("smart_status")
    if isinstance(status, dict) and "passed" in status:
        return "PASSED" if status["passed"] else "FAILED"
    fontes = [dados.get("smartStatus"), dados.get("status"), dados.get("health")]
    smart = dados.get("smart")
    if isinstance(smart, dict):
        fontes.append(smart.get("status"))
        health = smart.get("health")
        if isinstance(health, dict):
            fontes.extend([health.get("status"), health.get("passed")])
    for fonte in fontes:
        if fonte is None:
            continue
        texto = str(fonte).upper()
        if "FAIL" in texto or "ERROR" in texto or texto == "FALSE":
            return "FAILED"
        if "PASS" in texto or texto in ("OK", "GOOD", "HEALTHY", "TRUE"):
            return "PASSED"
    return "UNKNOWN"


def _extrair_temperatura_smart(dados):
    fonte = dados.get("temperature")
    if isinstance(fonte, dict):
        valor = fonte.get("current", fonte.get("value", fonte.get("temp")))
        unidade = str(fonte.get("unit") or fonte.get("units") or "Celsius")
    elif isinstance(fonte, (int, float)):
        valor, unidade = fonte, "Celsius"
    else:
        return None
    try:
        temperatura = float(valor)
    except (TypeError, ValueError):
        return None
    if unidade.upper().startswith("K"):
        temperatura -= 273.15
    return round(temperatura, 1)


def _atributos(dados):
    tabela = dados.get("ata_smart_attributes")
    if isinstance(tabela, dict) and isinstance(tabela.get("table"), list):
        return tabela["table"]
    smart = dados.get("smart") if isinstance(dados.get("smart"), dict) else {}
    atributos = smart.get("attributes") or dados.get("attributes") or []
    return atributos if isinstance(atributos, list) else []


_ATRIBUTOS_VIDA_SSD = ("WEAR_LEVELING", "WEAROUT", "LIFE_LEFT", "LIFE_REMAIN", "LIFE_USED",
                       "LIFETIME_REMAIN", "LIFETIME_USED", "REMAINING_LIFETIME")


def _extrair_desgaste_smart(dados):
    """Percentual de vida ja consumido (0 = novo) ou None se o disco nao informa."""
    nvme = dados.get("nvme_smart_health_information_log")
    if isinstance(nvme, dict) and isinstance(nvme.get("percentage_used"), (int, float)):
        return round(max(0.0, min(100.0, float(nvme["percentage_used"]))), 2)
    if isinstance(dados.get("percentageUsed"), (int, float)):
        return round(max(0.0, min(100.0, float(dados["percentageUsed"]))), 2)
    uso = dados.get("endurance_used")   # smartctl 7.4+: ja vem calculado
    if isinstance(uso, dict) and isinstance(uso.get("current_percent"), (int, float)):
        return round(max(0.0, min(100.0, float(uso["current_percent"]))), 2)
    for atributo in _atributos(dados):
        if not isinstance(atributo, dict):
            continue
        nome = str(atributo.get("name") or atributo.get("attributeName") or "").upper()
        if any(p in nome for p in _ATRIBUTOS_VIDA_SSD):
            try:
                valor = float(atributo.get("value"))
            except (TypeError, ValueError):
                continue
            # O valor normalizado e a vida RESTANTE: 100 = novo, caindo com o uso
            if 0 <= valor <= 100:
                return round(100.0 - valor, 2)
    return None


def _extrair_atributos_criticos(dados):
    criticos = []
    for atributo in _atributos(dados):
        if not isinstance(atributo, dict):
            continue
        nome = str(atributo.get("name") or atributo.get("attributeName") or "").upper()
        if any(p in nome for p in ("REALLOC", "PENDING", "MEDIA", "ERROR", "SEC_", "UNCORRECT")):
            bruto = atributo.get("raw")
            valor = bruto.get("value") if isinstance(bruto, dict) else atributo.get(
                "value", atributo.get("rawValue"))
            criticos.append({"nome": nome, "valor": valor})
    return json.dumps(criticos, ensure_ascii=False)


def _extrair_dados_smart(dados, dispositivo):
    return {
        "dispositivo": dispositivo,
        "modelo": str(dados.get("model_name") or dados.get("modelName") or dados.get("model") or ""),
        "serial": str(dados.get("serial_number") or dados.get("serialNumber") or dados.get("serial") or ""),
        "status": _extrair_status_smart(dados),
        "temperatura": _extrair_temperatura_smart(dados),
        "desgaste_percentual": _extrair_desgaste_smart(dados),
        "atributos_criticos": _extrair_atributos_criticos(dados),
    }


def coletar_smart():
    snapshots = []
    for dispositivo in plataforma.listar_discos():
        dados = _smartctl_json(dispositivo)
        if dados:
            snapshots.append(_extrair_dados_smart(dados, dispositivo))
    return snapshots


# Setores com defeito (valor bruto > 0 ja e sinal de disco morrendo)
_SETORES_CRITICOS = ("REALLOCATED_SECTOR", "PENDING_SECTOR", "UNCORRECT")


def _setores_defeituosos(snap):
    """{atributo: valor bruto} de setores realocados/pendentes/irrecuperaveis."""
    try:
        atributos = json.loads(snap.get("atributos_criticos") or "[]")
    except ValueError:
        return {}
    return {a["nome"]: a["valor"] for a in atributos
            if isinstance(a.get("valor"), int) and any(p in a["nome"] for p in _SETORES_CRITICOS)}


class MonitorSmart:
    """Thread dedicada (com conexao propria ao banco) para S.M.A.R.T."""

    def __init__(self, cfg, notificador):
        self.cfg = cfg
        self.notificador = notificador
        self.status_anterior = {}
        self.setores_anteriores = {}
        self.ultimo_alerta_temp = {}

    def avaliar(self, conn, snap):
        """Alerta por falha nova, aumento de setores defeituosos ou temperatura.

        O cooldown vale so para a temperatura: um disco quente nunca esconde uma
        falha. Ao reiniciar o agente, problemas que continuam sao avisados de novo.
        """
        dispositivo = snap["dispositivo"]
        agora_epoch = time.time()
        motivos = []
        if snap["status"] == "FAILED" and self.status_anterior.get(dispositivo) != "FAILED":
            motivos.append("falha S.M.A.R.T.")
        setores = _setores_defeituosos(snap)
        antes = self.setores_anteriores.get(dispositivo, {})
        for nome, valor in setores.items():
            if valor > antes.get(nome, 0):
                motivos.append("%s: %d (antes: %d)" % (nome, valor, antes.get(nome, 0)))
        quente = (snap["temperatura"] is not None and snap["temperatura"] > self.cfg.smart_temp_max
                  and agora_epoch - self.ultimo_alerta_temp.get(dispositivo, 0)
                  >= self.cfg.smart_alerta_cooldown)
        if quente:
            motivos.append("temperatura alta")

        if motivos:
            registrar_evento(conn, self.notificador, "SMART_ALERTA", dispositivo,
                             "Disco %s | Motivo: %s | Status: %s | Temp: %s C | Desgaste: %s%%" % (
                                 dispositivo, ", ".join(motivos), snap["status"],
                                 snap["temperatura"], snap["desgaste_percentual"]))
        # So depois de registrar: se o banco falhar, tenta de novo na proxima coleta
        if quente:
            self.ultimo_alerta_temp[dispositivo] = agora_epoch
        if snap["status"] != "UNKNOWN":
            self.status_anterior[dispositivo] = snap["status"]
        self.setores_anteriores[dispositivo] = {**antes, **setores}
        return bool(motivos)

    def salvar(self, conn, snapshots):
        instante = db.agora()
        for snap in snapshots:
            conn.execute(
                """INSERT INTO discos_smart (timestamp, dispositivo, modelo, serial, status,
                       temperatura, desgaste_percentual, atributos_criticos)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (instante, snap["dispositivo"], snap["modelo"], snap["serial"], snap["status"],
                 snap["temperatura"], snap["desgaste_percentual"], snap["atributos_criticos"]))
        conn.commit()
        for snap in snapshots:
            self.avaliar(conn, snap)

    def executar(self):
        conn = db.conectar(self.cfg.caminho_banco)
        while True:
            try:
                snapshots = coletar_smart()
                if snapshots:
                    self.salvar(conn, snapshots)
            except Exception as erro:
                conn.rollback()   # nao segura a trava de escrita ate a proxima coleta
                log("[SMART] Erro na coleta periodica: %s" % erro)
            time.sleep(self.cfg.smart_intervalo)


# ---------------------------------------------------------------------------
# Coleta de rede
# ---------------------------------------------------------------------------

def ping_ip(ip):
    """Retorna (ip, online, latencia_ms)."""
    return (ip,) + plataforma.ping(ip)


def testar_portas(ip, portas, timeout=2.0):
    """Tenta conexao TCP nas portas. Retorna (alguma_respondeu, latencia_ms)."""
    for porta in portas:
        inicio = time.monotonic()
        try:
            with socket.create_connection((ip, porta), timeout=timeout):
                return True, round((time.monotonic() - inicio) * 1000.0, 3)
        except OSError:
            continue
    return False, 0.0


def parse_portas(texto):
    portas = []
    for parte in str(texto or "").replace(";", ",").split(","):
        parte = parte.strip()
        if parte.isdigit() and 0 < int(parte) < 65536:
            portas.append(int(parte))
    return portas


def verificar_ip(ip, portas):
    """Ping; se falhar e houver portas cadastradas, tenta TCP."""
    ip, online, latencia = ping_ip(ip)
    if not online and portas:
        online, latencia = testar_portas(ip, portas)
    return ip, online, latencia


def ler_arp():
    """Le a tabela ARP do sistema. Retorna {ip: MAC}."""
    try:
        return plataforma.tabela_arp()
    except Exception as erro:
        log("[ARP] Nao foi possivel ler a tabela ARP: %s" % erro)
        return {}


class EstadoAgente:
    """Contadores em memoria usados pela histerese."""

    def __init__(self):
        self.falhas = {}        # ip -> varreduras seguidas sem resposta
        self.altas = {}         # ip -> leituras seguidas acima do limite
        self.normais = {}       # ip -> leituras seguidas abaixo do limite
        self.instaveis = set()
        self.gateway_online = None
        self.gateway_caiu = False       # queda ja avisada (e nao so "nunca respondeu")
        self.internet_online = None
        self.falhas_internet = 0
        self.vigiar = set()             # IPs novos com MAC conhecido, aguardando confirmacao
        self.pendentes = []             # redes grandes: IPs que faltam na rodada de descoberta


def seguir_macs(conn, cfg, estado, resultados, macs, evento):
    """DHCP: se um MAC conhecido aparece em outro IP, o cadastro vai junto.

    So move quando nao ha duvida: um unico cadastro com aquele MAC, um unico IP
    respondendo com ele e o IP antigo fora do ar pela tolerancia normal. Ate la o IP
    novo fica em estado.vigiar, sem gerar NOVO. IPs fixados na configuracao nao mudam.
    Devolve os IPs novos dos dispositivos movidos.
    """
    estado.vigiar = set()
    movidos = set()
    if not cfg.seguir_mac:
        return movidos
    linhas = conn.execute("SELECT ip, mac, nome, status, bloqueado, silenciado FROM dispositivos").fetchall()
    por_mac, mac_do_ip = {}, {}
    for linha in linhas:
        mac_do_ip[linha["ip"]] = linha["mac"]
        if linha["mac"]:
            por_mac.setdefault(linha["mac"], []).append(linha)
    respondendo = {}
    for ip, (online, _) in resultados.items():
        if online and macs.get(ip):
            respondendo.setdefault(macs[ip], []).append(ip)
    fixos = {cfg.gateway, cfg.servidor} | set(cfg.dispositivos_conhecidos)

    for mac, ips in respondendo.items():
        donos = por_mac.get(mac, [])
        if len(ips) != 1 or len(donos) != 1:
            continue   # roteador com varios IPs, proxy ARP, MAC repetido...
        novo, dono = ips[0], donos[0]
        antigo = dono["ip"]
        if novo == antigo or novo in fixos or antigo in fixos or resultados.get(antigo, (False,))[0]:
            continue
        if not db.dispositivo_descartavel(conn, novo):
            continue
        confirmado = (dono["bloqueado"] == 1 or dono["status"] != "online"
                      or estado.falhas.get(antigo, 0) + 1 >= max(1, cfg.falhas_para_offline))
        if not confirmado:
            estado.vigiar.add(novo)
            continue
        db.mover_dispositivo(conn, antigo, novo)
        for contador in (estado.falhas, estado.altas, estado.normais):
            contador.pop(antigo, None)
            contador.pop(novo, None)
        estado.instaveis -= {antigo, novo}
        resultados.pop(antigo, None)
        movidos.add(novo)
        evento("IP_ALTERADO", novo, "%s mudou de IP: %s -> %s (MAC: %s)" % (
            dono["nome"] or "Dispositivo", antigo, novo, mac),
            dono["silenciado"] == 1 or dono["bloqueado"] == 1)
    return movidos


def processar_varredura(conn, cfg, estado, notificador, resultados, macs, primeira, internet=None):
    """Aplica os resultados de uma varredura ao banco e gera eventos.

    resultados: {ip: (online, latencia_ms)}   macs: {ip: MAC}
    internet: True/False = algum alvo externo respondeu; None = nao testada
    Separado da coleta para poder ser testado sem rede.
    """
    n_offline = max(1, cfg.falhas_para_offline)
    n_instavel = max(1, cfg.leituras_instabilidade)
    online_total = offline_total = 0

    def evento(tipo, ip, descricao, silenciado=False):
        registrar_evento(conn, notificador, tipo, ip, descricao, notificar=not silenciado)

    resultados = dict(resultados)
    movidos = seguir_macs(conn, cfg, estado, resultados, macs, evento)
    linhas = conn.execute(
        """SELECT ip, nome, mac, status, conhecido, bloqueado, silenciado, limite_latencia
           FROM dispositivos""").fetchall()
    estados = {linha["ip"]: linha for linha in linhas}
    macs_cadastrados = {linha["mac"] for linha in linhas if linha["mac"]}

    for ip, (online, latencia) in resultados.items():
        anterior = estados.get(ip)
        if anterior is not None and anterior["bloqueado"] == 1:
            continue
        if ip in estado.vigiar:
            continue
        mac_arp = macs.get(ip, "")
        if anterior is None and not online and mac_arp in macs_cadastrados:
            continue  # resto do cache ARP: esse aparelho ja esta cadastrado em outro IP
        if anterior is None and not online and not mac_arp:
            continue  # IP nunca visto e sem resposta: nao cria linha "fantasma"

        instante = db.agora()
        if anterior is None:
            nome = cfg.dispositivos_conhecidos.get(ip, "")
            conhecido = 1 if ip in cfg.dispositivos_conhecidos else 0
            conn.execute(
                """INSERT OR IGNORE INTO dispositivos
                   (ip, mac, nome, status, latencia, ultimo_visto, primeira_vista, conhecido)
                   VALUES (?, ?, ?, 'offline', 0, '', ?, ?)""",
                (ip, mac_arp, nome, instante, conhecido))
            status_anterior, silenciado, limite = "offline", False, cfg.limite_latencia
        else:
            nome = anterior["nome"] or cfg.dispositivos_conhecidos.get(ip, "")
            conhecido = anterior["conhecido"]
            status_anterior = anterior["status"]
            silenciado = anterior["silenciado"] == 1
            limite = anterior["limite_latencia"] or cfg.limite_latencia
        mac = mac_arp or (anterior["mac"] if anterior is not None else "") or ""
        rotulo = nome or ip

        if online:
            online_total += 1
            estado.falhas[ip] = 0
            conn.execute(
                """UPDATE dispositivos SET mac=?, nome=?, status='online', latencia=?,
                       ultimo_visto=?, contador_online=contador_online+1 WHERE ip=?""",
                (mac, nome, round(latencia, 3), instante, ip))
            conn.execute(
                "INSERT INTO historico_latencia (ip, timestamp, latencia_ms, status) "
                "VALUES (?, ?, ?, 'online')", (ip, instante, round(latencia, 3)))

            if anterior is None and not conhecido:
                evento("NOVO", ip, "Novo dispositivo detectado (MAC: %s)" % (mac or "nao identificado"))
            elif (status_anterior == "offline" and not primeira and ip != cfg.gateway
                  and ip not in movidos):
                evento("RETORNOU", ip, "%s voltou a responder (%.1f ms)" % (rotulo, latencia),
                       silenciado)

            if latencia > limite:
                estado.altas[ip] = estado.altas.get(ip, 0) + 1
                estado.normais[ip] = 0
                if estado.altas[ip] >= n_instavel and ip not in estado.instaveis:
                    estado.instaveis.add(ip)
                    evento("INSTABILIDADE", ip,
                           "Latencia elevada em %d leituras seguidas: %.1f ms (limite %.0f ms)" %
                           (estado.altas[ip], latencia, limite), silenciado)
            else:
                estado.normais[ip] = estado.normais.get(ip, 0) + 1
                estado.altas[ip] = 0
                if ip in estado.instaveis and estado.normais[ip] >= n_instavel:
                    estado.instaveis.discard(ip)
                    log("[LATENCIA_NORMAL] %s - %s" % (ip, rotulo))
        else:
            estado.falhas[ip] = estado.falhas.get(ip, 0) + 1
            estado.altas[ip] = estado.normais[ip] = 0
            if anterior is not None:
                conn.execute("INSERT INTO historico_latencia (ip, timestamp, latencia_ms, status) "
                             "VALUES (?, ?, 0, 'offline')", (ip, instante))

            if anterior is None:
                offline_total += 1
                conn.execute("UPDATE dispositivos SET contador_offline=contador_offline+1 WHERE ip=?",
                             (ip,))
                evento("NOVO", ip, "Dispositivo visto no ARP, mas sem resposta ao ping (MAC: %s)" %
                       (mac or "nao identificado"))
            elif status_anterior == "online" and estado.falhas[ip] < n_offline:
                # Ainda dentro da tolerancia: mantem online, so conta a falha
                online_total += 1
                conn.execute("UPDATE dispositivos SET mac=?, contador_offline=contador_offline+1 "
                             "WHERE ip=?", (mac, ip))
            else:
                offline_total += 1
                estado.instaveis.discard(ip)
                conn.execute(
                    """UPDATE dispositivos SET mac=?, nome=?, status='offline', latencia=0,
                           contador_offline=contador_offline+1 WHERE ip=?""", (mac, nome, ip))
                if status_anterior == "online" and not primeira and ip != cfg.gateway:
                    evento("SAIU", ip, "%s parou de responder (%d verificacoes seguidas)" %
                           (rotulo, estado.falhas[ip]), silenciado)

    # Gateway (com a mesma tolerancia a falhas)
    gw_online, gw_latencia = resultados.get(cfg.gateway, (False, 0.0))
    if estado.gateway_online is None:
        estado.gateway_online = gw_online
        log("Gateway %s: estado inicial = %s" % (cfg.gateway, "online" if gw_online else "offline"))
    elif gw_online and not estado.gateway_online:
        estado.gateway_online = True
        estado.gateway_caiu = False
        evento("GATEWAY_ONLINE", cfg.gateway,
               "Gateway voltou a responder (%.1f ms)" % gw_latencia)
    elif (not gw_online and estado.gateway_online
          and estado.falhas.get(cfg.gateway, 0) >= n_offline):
        estado.gateway_online = False
        estado.gateway_caiu = True
        evento("GATEWAY_CAIU", cfg.gateway,
               "Gateway parou de responder - rede local e internet podem estar fora")

    _avaliar_internet(estado, internet, n_offline, evento)

    conn.commit()
    return {"online": online_total, "offline": offline_total,
            "instaveis": len(estado.instaveis), "macs": len(macs)}


def _avaliar_internet(estado, internet, n_offline, evento):
    """Queda do provedor: o gateway responde, mas nada fora da rede responde."""
    if internet is None:
        return
    if internet:
        estado.falhas_internet = 0
        if estado.internet_online is False:
            evento("INTERNET_ONLINE", "internet", "Internet voltou a responder")
        elif estado.internet_online is None:
            log("Internet: estado inicial = online")
        estado.internet_online = True
        return
    if estado.gateway_caiu:
        estado.falhas_internet = 0   # GATEWAY_CAIU ja explica: nao duplica o alerta
        return
    estado.falhas_internet += 1
    if estado.internet_online is not False and estado.falhas_internet >= n_offline:
        estado.internet_online = False
        evento("INTERNET_CAIU", "internet",
               "Nenhum alvo externo responde (%d verificacoes seguidas) - possivel queda do provedor"
               % estado.falhas_internet)


def escolher_ips(ips, prioritarios, orcamento, estado):
    """Quem verificar neste ciclo: os prioritarios sempre; os IPs sem dispositivo,
    no maximo `orcamento` por vez, em rodizio ate cobrir a rede toda.

    Cada IP vazio custa 1 s de espera, e numa rede grande eles sozinhos
    estourariam o intervalo, atrasando os alertas dos dispositivos reais.
    """
    vazios = [ip for ip in ips if ip not in prioritarios]
    if len(vazios) <= orcamento:
        estado.pendentes = []
        return ips
    validos = set(vazios)
    fila = [ip for ip in estado.pendentes if ip in validos] or vazios
    estado.pendentes = fila[orcamento:]
    return [ip for ip in ips if ip in prioritarios] + fila[:orcamento]


def varrer_rede(conn, cfg, estado, notificador, primeira):
    ips = cfg.ips_monitorados()
    if cfg.gateway and cfg.gateway not in ips:
        ips.append(cfg.gateway)
    linhas = conn.execute("SELECT ip, bloqueado, portas FROM dispositivos").fetchall()
    bloqueados = {l["ip"] for l in linhas if l["bloqueado"] == 1}
    portas = {l["ip"]: parse_portas(l["portas"]) for l in linhas if l["portas"]}
    # Dispositivos cadastrados manualmente fora das redes tambem sao verificados
    na_lista = set(ips)
    ips += [l["ip"] for l in linhas if l["ip"] not in na_lista and _ip_valido(l["ip"])]
    ips = [ip for ip in ips if ip not in bloqueados]
    prioritarios = {l["ip"] for l in linhas} | {cfg.gateway} | estado.vigiar
    # ~60% do intervalo para IPs vazios (1 s cada), descontando os dispositivos conhecidos
    orcamento = max(cfg.max_workers, int(cfg.max_workers * cfg.intervalo * 0.6) - len(prioritarios))
    ips = escolher_ips(ips, prioritarios, orcamento, estado)

    log("Iniciando varredura de %d IPs (%d threads)...%s" % (
        len(ips), cfg.max_workers,
        " Rede grande: %d IPs vazios ficam para os proximos ciclos." % len(estado.pendentes)
        if estado.pendentes else ""))
    resultados = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=cfg.max_workers) as pool:
        futuros = [pool.submit(verificar_ip, ip, portas.get(ip, [])) for ip in ips]
        testes_internet = [pool.submit(verificar_ip, alvo, [443, 53]) for alvo in cfg.internet_alvos]
        for futuro in concurrent.futures.as_completed(futuros):
            ip, online, latencia = futuro.result()
            resultados[ip] = (online, latencia)

    internet = any(t.result()[1] for t in testes_internet) if testes_internet else None

    resumo = processar_varredura(conn, cfg, estado, notificador, resultados, ler_arp(), primeira, internet)
    log("Varredura concluida: %(online)d online, %(offline)d offline, "
        "%(instaveis)d instaveis, %(macs)d MACs no ARP." % resumo)
    return resumo


def executar_ciclo(conn, cfg, estado, notificador, primeira):
    """Uma varredura completa. Devolve True se terminou sem erro."""
    inicio = time.monotonic()
    try:
        varrer_rede(conn, cfg, estado, notificador, primeira)
        db.registrar_varredura(conn, cfg.intervalo, time.monotonic() - inicio)
        return True
    except Exception as erro:
        # Sem o rollback a transacao ficaria aberta, travando a escrita da API
        conn.rollback()
        log("[ERRO] Falha na varredura: %s" % erro)
        return False


def aplicar_ajustes(cfg, estado, notificador):
    """Recarrega a configuracao depois de uma mudanca feita no painel."""
    gateway = cfg.gateway
    cfg.recarregar()
    for aviso in cfg.avisos:
        log("[CONFIG] %s" % aviso)
    notificador.configurar(cfg.bot_token, cfg.chat_id, cfg.telegram_ativo)
    if cfg.gateway != gateway:   # o estado guardado era do gateway anterior
        estado.gateway_online, estado.gateway_caiu = None, False
    log("[CONFIG] Configuracoes alteradas no painel foram aplicadas")


def _ip_valido(texto):
    try:
        socket.inet_aton(texto)
        return texto.count(".") == 3
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Inicializacao
# ---------------------------------------------------------------------------

def ler_argumentos():
    parser = argparse.ArgumentParser(prog="agente_rede.py",
                                     description="Agente de monitoramento de rede.")
    parser.add_argument("--config", help="Caminho para arquivo config.json")
    parser.add_argument("--redes", "--rede", dest="redes",
                        help="Redes a monitorar, separadas por virgula (ex: 192.168.1.0/24,10.0.0.0/24)")
    parser.add_argument("--gateway", help="IP do gateway")
    parser.add_argument("--servidor", help="IP do servidor que executa o agente")
    parser.add_argument("--intervalo", type=int, help="Intervalo entre varreduras (s)")
    parser.add_argument("--max-workers", type=int, help="Threads paralelas para ping")
    parser.add_argument("--limite-latencia", type=float, help="Limite de latencia (ms)")
    parser.add_argument("--falhas-para-offline", type=int,
                        help="Varreduras seguidas sem resposta antes de marcar offline")
    parser.add_argument("--leituras-instabilidade", type=int,
                        help="Leituras seguidas acima do limite antes de alertar")
    parser.add_argument("--smart-intervalo", type=int, help="Intervalo S.M.A.R.T. (s)")
    parser.add_argument("--smart-temp-max", type=float, help="Temperatura maxima (C)")
    parser.add_argument("--smart-alerta-cooldown", type=float, help="Segundos entre alertas S.M.A.R.T.")
    parser.add_argument("--retencao-dias", type=int, help="Retencao do historico de latencia (dias)")
    parser.add_argument("--base-dir", help="Diretorio base do projeto")
    parser.add_argument("--dispositivos-conhecidos", help="IP=Nome,IP2=Nome2")
    parser.add_argument("--sem-telegram", action="store_true", help="Desativa notificacoes")
    args = parser.parse_args()

    cli = {chave.upper(): valor for chave, valor in vars(args).items()
           if valor is not None and chave not in ("config", "sem_telegram")}
    if args.sem_telegram:
        cli["TELEGRAM_ATIVO"] = "0"
    return cli, args.config


def main():
    cli, caminho_json = ler_argumentos()
    cfg = mconfig.carregar_config(cli=cli, caminho_json=caminho_json)
    for aviso in cfg.avisos:
        log("[CONFIG] %s" % aviso)

    # O banco vem antes: a fila do Telegram fica nele
    conn = db.conectar(cfg.caminho_banco)
    db.inicializar(conn, cfg.dispositivos_conhecidos)
    notificador = NotificadorTelegram(cfg.bot_token, cfg.chat_id, cfg.telegram_ativo, cfg.caminho_banco)
    log("=" * 62)
    log("SERVIDOR_INICIADO | %s" % platform.platform())
    log("Monitorando %s a cada %d s (ping + ARP)" % (", ".join(cfg.redes), cfg.intervalo))
    log("Banco: %s" % cfg.caminho_banco)
    log("Telegram: %s" % ("configurado" if notificador.ativo
                          else "NAO configurado (eventos apenas no log/SQLite)"))
    log("Histerese: offline apos %d falhas, instabilidade apos %d leituras" %
        (cfg.falhas_para_offline, cfg.leituras_instabilidade))
    log("=" * 62)

    registrar_evento(conn, notificador, "SERVIDOR_INICIADO", cfg.servidor,
                     "Agente iniciado em %s (%s)" % (platform.node(), platform.platform()))

    threading.Thread(target=MonitorSmart(cfg, notificador).executar,
                     name="smartctl", daemon=True).start()

    estado = EstadoAgente()
    primeira = True
    ultima_limpeza = 0.0
    versao = cfg.versao_ajustes()
    while True:
        inicio = time.monotonic()
        if cfg.versao_ajustes() != versao:
            versao = cfg.versao_ajustes()
            aplicar_ajustes(cfg, estado, notificador)
        if time.time() - ultima_limpeza > 3600:
            try:
                removidos = db.limpar_antigos(conn, cfg.retencao_dias, cfg.retencao_smart_dias,
                                              cfg.retencao_eventos_dias)
                if any(removidos.values()):
                    log("[LIMPEZA] Linhas removidas: %s" % removidos)
            except Exception as erro:
                conn.rollback()
                log("[LIMPEZA] Falha: %s" % erro)
            ultima_limpeza = time.time()
        if executar_ciclo(conn, cfg, estado, notificador, primeira):
            primeira = False
        # Intervalo medido do inicio ao inicio (a varredura nao "empurra" o relogio);
        # interrompido se o painel salvar uma configuracao
        fim = max(time.monotonic() + 1.0, inicio + cfg.intervalo)
        while time.monotonic() < fim and cfg.versao_ajustes() == versao:
            time.sleep(max(0.0, min(1.0, fim - time.monotonic())))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Agente encerrado pelo usuario.")
