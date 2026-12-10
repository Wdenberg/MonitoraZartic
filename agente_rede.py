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
import glob
import html
import json
import platform
import queue
import re
import socket
import subprocess
import threading
import time
import urllib.request

from monitor import config as mconfig
from monitor import db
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
    LIMITE_TEXTO = 3800          # Telegram aceita 4096; deixa folga
    JANELA_AGRUPAMENTO = 3.0     # segundos para juntar mensagens em rajada

    def __init__(self, bot_token, chat_id, ativo=True):
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.ativo = bool(ativo and bot_token and chat_id)
        self.fila = queue.Queue(maxsize=500)
        if self.ativo:
            threading.Thread(target=self._trabalhar, name="telegram", daemon=True).start()

    def enviar(self, mensagem_html):
        if not self.ativo:
            return
        try:
            self.fila.put_nowait(mensagem_html)
        except queue.Full:
            log("[Telegram] Fila cheia - mensagem descartada")

    def _trabalhar(self):
        while True:
            partes = [self.fila.get()]
            limite = time.time() + self.JANELA_AGRUPAMENTO
            tamanho = len(partes[0])
            while time.time() < limite and tamanho < self.LIMITE_TEXTO:
                try:
                    proxima = self.fila.get(timeout=max(0.05, limite - time.time()))
                except queue.Empty:
                    break
                if tamanho + len(proxima) + 2 > self.LIMITE_TEXTO:
                    self._postar("\n\n".join(partes))
                    partes, tamanho = [], 0
                partes.append(proxima)
                tamanho += len(proxima) + 2
            if partes:
                self._postar("\n\n".join(partes))

    def _postar(self, texto):
        url = "https://api.telegram.org/bot%s/sendMessage" % self.bot_token
        dados = json.dumps({"chat_id": self.chat_id, "text": texto,
                            "parse_mode": "HTML"}).encode("utf-8")
        for tentativa in range(3):
            requisicao = urllib.request.Request(
                url, data=dados, headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(requisicao, timeout=10) as resposta:
                    resposta.read()
                return
            except Exception as erro:  # rede fora, 429, etc.
                # Nao loga a URL (contem o token)
                log("[Telegram] Falha no envio (tentativa %d/3): %s" %
                    (tentativa + 1, getattr(erro, "reason", None) or type(erro).__name__))
                time.sleep(5 * (tentativa + 1))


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
        processo = subprocess.run(["smartctl", "-j", "-a", dispositivo],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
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


def _extrair_desgaste_smart(dados):
    nvme = dados.get("nvme_smart_health_information_log")
    if isinstance(nvme, dict) and isinstance(nvme.get("percentage_used"), (int, float)):
        return round(max(0.0, min(100.0, float(nvme["percentage_used"]))), 2)
    if isinstance(dados.get("percentageUsed"), (int, float)):
        return round(max(0.0, min(100.0, float(dados["percentageUsed"]))), 2)
    for atributo in _atributos(dados):
        if not isinstance(atributo, dict):
            continue
        nome = str(atributo.get("name") or atributo.get("attributeName") or "").upper()
        if any(p in nome for p in ("PERCENT", "WEAR", "USAGE", "DEGRADED")):
            try:
                valor = float(atributo.get("value", atributo.get("rawValue", 0)) or 0)
            except (TypeError, ValueError):
                return None
            return round(max(0.0, min(100.0, valor)), 2)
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
    candidatos = sorted(set(glob.glob("/dev/sd[a-z]") + glob.glob("/dev/nvme[0-9]")
                            + glob.glob("/dev/nvme[0-9][0-9]")))
    snapshots = []
    for dispositivo in candidatos:
        dados = _smartctl_json(dispositivo)
        if dados:
            snapshots.append(_extrair_dados_smart(dados, dispositivo))
    return snapshots


class MonitorSmart:
    """Thread dedicada (com conexao propria ao banco) para S.M.A.R.T."""

    def __init__(self, cfg, notificador):
        self.cfg = cfg
        self.notificador = notificador
        self.status_anterior = {}
        self.ultimo_alerta = {}

    def avaliar(self, conn, snap):
        dispositivo = snap["dispositivo"]
        status_anterior = self.status_anterior.get(dispositivo)
        self.status_anterior[dispositivo] = snap["status"]
        falha = snap["status"] == "FAILED"
        quente = snap["temperatura"] is not None and snap["temperatura"] > self.cfg.smart_temp_max
        if not falha and not quente:
            return False
        if falha and status_anterior == "FAILED" and not quente:
            return False
        agora_epoch = time.time()
        if agora_epoch - self.ultimo_alerta.get(dispositivo, 0) < self.cfg.smart_alerta_cooldown:
            return False
        self.ultimo_alerta[dispositivo] = agora_epoch
        registrar_evento(conn, self.notificador, "SMART_ALERTA", dispositivo,
                         "Disco %s | Status: %s | Temp: %s C | Desgaste: %s%%" % (
                             dispositivo, snap["status"], snap["temperatura"],
                             snap["desgaste_percentual"]))
        return True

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
                log("[SMART] Erro na coleta periodica: %s" % erro)
            time.sleep(self.cfg.smart_intervalo)


# ---------------------------------------------------------------------------
# Coleta de rede
# ---------------------------------------------------------------------------

_RE_PING = re.compile(r"time[=<>]\s*([0-9]+(?:\.[0-9]+)?)\s*ms")
_RE_ARP = re.compile(r"^(\d{1,3}(?:\.\d{1,3}){3})\s+dev\s+\S+\s+lladdr\s+"
                     r"([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})")


def ping_ip(ip):
    """Retorna (ip, online, latencia_ms)."""
    try:
        processo = subprocess.run(["ping", "-c", "1", "-W", "1", "-n", ip],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
    except Exception:
        return (ip, False, 0.0)
    if processo.returncode != 0:
        return (ip, False, 0.0)
    encontrado = _RE_PING.search(processo.stdout.decode("utf-8", errors="replace"))
    return (ip, True, float(encontrado.group(1)) if encontrado else 0.0)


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
    """Le a tabela ARP via 'ip neigh'. Retorna {ip: MAC}."""
    macs = {}
    try:
        processo = subprocess.run(["ip", "neigh"], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, timeout=10)
    except Exception as erro:
        log("[ARP] Nao foi possivel executar 'ip neigh': %s" % erro)
        return macs
    for linha in processo.stdout.decode("utf-8", errors="replace").splitlines():
        encontrado = _RE_ARP.match(linha.strip())
        if encontrado:
            macs[encontrado.group(1)] = encontrado.group(2).upper()
    return macs


class EstadoAgente:
    """Contadores em memoria usados pela histerese."""

    def __init__(self):
        self.falhas = {}        # ip -> varreduras seguidas sem resposta
        self.altas = {}         # ip -> leituras seguidas acima do limite
        self.normais = {}       # ip -> leituras seguidas abaixo do limite
        self.instaveis = set()
        self.gateway_online = None


def processar_varredura(conn, cfg, estado, notificador, resultados, macs, primeira):
    """Aplica os resultados de uma varredura ao banco e gera eventos.

    resultados: {ip: (online, latencia_ms)}   macs: {ip: MAC}
    Separado da coleta para poder ser testado sem rede.
    """
    n_offline = max(1, cfg.falhas_para_offline)
    n_instavel = max(1, cfg.leituras_instabilidade)
    linhas = conn.execute(
        """SELECT ip, nome, mac, status, conhecido, bloqueado, silenciado, limite_latencia
           FROM dispositivos""").fetchall()
    estados = {linha["ip"]: linha for linha in linhas}
    online_total = offline_total = 0

    def evento(tipo, ip, descricao, silenciado=False):
        registrar_evento(conn, notificador, tipo, ip, descricao, notificar=not silenciado)

    for ip, (online, latencia) in resultados.items():
        anterior = estados.get(ip)
        if anterior is not None and anterior["bloqueado"] == 1:
            continue
        mac_arp = macs.get(ip, "")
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
            elif status_anterior == "offline" and not primeira and ip != cfg.gateway:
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
        evento("GATEWAY_ONLINE", cfg.gateway,
               "Gateway voltou a responder (%.1f ms) - internet restaurada" % gw_latencia)
    elif (not gw_online and estado.gateway_online
          and estado.falhas.get(cfg.gateway, 0) >= n_offline):
        estado.gateway_online = False
        evento("GATEWAY_CAIU", cfg.gateway, "Gateway parou de responder - possivel queda da internet")

    conn.commit()
    return {"online": online_total, "offline": offline_total,
            "instaveis": len(estado.instaveis), "macs": len(macs)}


def varrer_rede(conn, cfg, estado, notificador, primeira):
    ips = cfg.ips_monitorados()
    if cfg.gateway and cfg.gateway not in ips:
        ips.append(cfg.gateway)
    linhas = conn.execute("SELECT ip, bloqueado, portas FROM dispositivos").fetchall()
    bloqueados = {l["ip"] for l in linhas if l["bloqueado"] == 1}
    portas = {l["ip"]: parse_portas(l["portas"]) for l in linhas if l["portas"]}
    # Dispositivos cadastrados manualmente fora das redes tambem sao verificados
    ips += [l["ip"] for l in linhas if l["ip"] not in set(ips) and _ip_valido(l["ip"])]
    ips = [ip for ip in ips if ip not in bloqueados]

    log("Iniciando varredura de %d IPs (%d threads)..." % (len(ips), cfg.max_workers))
    resultados = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=cfg.max_workers) as pool:
        futuros = [pool.submit(verificar_ip, ip, portas.get(ip, [])) for ip in ips]
        for futuro in concurrent.futures.as_completed(futuros):
            ip, online, latencia = futuro.result()
            resultados[ip] = (online, latencia)

    resumo = processar_varredura(conn, cfg, estado, notificador, resultados, ler_arp(), primeira)
    log("Varredura concluida: %(online)d online, %(offline)d offline, "
        "%(instaveis)d instaveis, %(macs)d MACs no ARP." % resumo)
    return resumo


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

    notificador = NotificadorTelegram(cfg.bot_token, cfg.chat_id, cfg.telegram_ativo)
    log("=" * 62)
    log("SERVIDOR_INICIADO | %s" % platform.platform())
    log("Monitorando %s a cada %d s (ping + ARP)" % (", ".join(cfg.redes), cfg.intervalo))
    log("Banco: %s" % cfg.caminho_banco)
    log("Telegram: %s" % ("configurado" if notificador.ativo
                          else "NAO configurado (eventos apenas no log/SQLite)"))
    log("Histerese: offline apos %d falhas, instabilidade apos %d leituras" %
        (cfg.falhas_para_offline, cfg.leituras_instabilidade))
    log("=" * 62)

    conn = db.conectar(cfg.caminho_banco)
    db.inicializar(conn, cfg.dispositivos_conhecidos)
    registrar_evento(conn, notificador, "SERVIDOR_INICIADO", cfg.servidor,
                     "Agente iniciado em %s (%s)" % (platform.node(), platform.platform()))

    threading.Thread(target=MonitorSmart(cfg, notificador).executar,
                     name="smartctl", daemon=True).start()

    estado = EstadoAgente()
    primeira = True
    ultima_limpeza = 0.0
    while True:
        inicio = time.monotonic()
        if time.time() - ultima_limpeza > 3600:
            try:
                removidos = db.limpar_antigos(conn, cfg.retencao_dias, cfg.retencao_smart_dias,
                                              cfg.retencao_eventos_dias)
                if any(removidos.values()):
                    log("[LIMPEZA] Linhas removidas: %s" % removidos)
            except Exception as erro:
                log("[LIMPEZA] Falha: %s" % erro)
            ultima_limpeza = time.time()
        try:
            varrer_rede(conn, cfg, estado, notificador, primeira)
            primeira = False
        except Exception as erro:
            log("[ERRO] Falha na varredura: %s" % erro)
        # Intervalo medido do inicio ao inicio (a varredura nao "empurra" o relogio)
        time.sleep(max(1.0, cfg.intervalo - (time.monotonic() - inicio)))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Agente encerrado pelo usuario.")
