# -*- coding: utf-8 -*-
"""
Acesso ao banco SQLite: conexao, schema, migracoes, limpeza e consultas
compartilhadas entre agente, API, CLI e exportador.

Todos os horarios sao gravados em HORA LOCAL no formato 'YYYY-MM-DD HH:MM:SS'.
Por isso os filtros de janela de tempo sao calculados em Python (hora local)
e NUNCA com datetime('now') do SQLite, que devolve UTC.
"""

import json
import os
import pathlib
import re
import sqlite3
import time

FORMATO_DATA = "%Y-%m-%d %H:%M:%S"

SCHEMA = """
CREATE TABLE IF NOT EXISTS dispositivos (
    ip TEXT PRIMARY KEY,
    mac TEXT DEFAULT '',
    nome TEXT DEFAULT '',
    status TEXT DEFAULT 'offline',
    latencia REAL DEFAULT 0,
    ultimo_visto TEXT DEFAULT '',
    primeira_vista TEXT NOT NULL,
    conhecido INTEGER DEFAULT 0,
    manual INTEGER DEFAULT 0,
    bloqueado INTEGER DEFAULT 0,
    silenciado INTEGER DEFAULT 0,
    limite_latencia REAL,
    tipo TEXT DEFAULT '',
    portas TEXT DEFAULT '',
    snapshot_url TEXT DEFAULT '',
    camera_usuario TEXT DEFAULT '',
    camera_senha TEXT DEFAULT '',
    contador_online INTEGER DEFAULT 0,
    contador_offline INTEGER DEFAULT 0,
    contador_eventos INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS eventos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    tipo TEXT NOT NULL,
    ip TEXT NOT NULL,
    descricao TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_eventos_timestamp ON eventos(timestamp DESC);
CREATE TABLE IF NOT EXISTS discos_smart (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    dispositivo TEXT NOT NULL,
    modelo TEXT NOT NULL DEFAULT '',
    serial TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'UNKNOWN',
    temperatura REAL,
    desgaste_percentual REAL,
    atributos_criticos TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_discos_smart_timestamp ON discos_smart(timestamp DESC);
CREATE TABLE IF NOT EXISTS historico_latencia (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ip TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    latencia_ms REAL NOT NULL,
    status TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_historico_latencia_ip_ts ON historico_latencia(ip, timestamp);
CREATE TABLE IF NOT EXISTS mapas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nome TEXT NOT NULL,
    arquivo TEXT NOT NULL,
    largura INTEGER DEFAULT 0,
    altura INTEGER DEFAULT 0,
    ordem INTEGER DEFAULT 0,
    criado TEXT NOT NULL,
    tipo TEXT DEFAULT 'planta',
    centro_lat REAL,
    centro_lng REAL,
    zoom INTEGER,
    endereco TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS mapa_pontos (
    ip TEXT NOT NULL,
    mapa_id INTEGER NOT NULL,
    x REAL,
    y REAL,
    lat REAL,
    lng REAL,
    PRIMARY KEY (ip, mapa_id)
);
CREATE INDEX IF NOT EXISTS idx_mapa_pontos_mapa ON mapa_pontos(mapa_id);
CREATE TABLE IF NOT EXISTS cache_geocodificacao (
    consulta TEXT PRIMARY KEY,
    resposta TEXT NOT NULL,
    criado TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cache_geocodificacao_criado ON cache_geocodificacao(criado);
CREATE TABLE IF NOT EXISTS fila_telegram (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    criado TEXT NOT NULL,
    mensagem TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS estado_agente (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    ultima_varredura REAL NOT NULL,
    intervalo REAL NOT NULL,
    duracao REAL NOT NULL
);
"""

# Colunas adicionadas depois da primeira versao: (tabela, coluna, definicao)
COLUNAS_NOVAS = [
    ("dispositivos", "manual", "INTEGER DEFAULT 0"),
    ("dispositivos", "bloqueado", "INTEGER DEFAULT 0"),
    ("dispositivos", "silenciado", "INTEGER DEFAULT 0"),
    ("dispositivos", "limite_latencia", "REAL"),
    ("dispositivos", "tipo", "TEXT DEFAULT ''"),
    ("dispositivos", "portas", "TEXT DEFAULT ''"),
    ("dispositivos", "snapshot_url", "TEXT DEFAULT ''"),
    ("dispositivos", "camera_usuario", "TEXT DEFAULT ''"),
    ("dispositivos", "camera_senha", "TEXT DEFAULT ''"),
    # Mapa geografico (OpenStreetMap). Mapas antigos ficam tipo='planta'.
    ("mapas", "tipo", "TEXT DEFAULT 'planta'"),
    ("mapas", "centro_lat", "REAL"),
    ("mapas", "centro_lng", "REAL"),
    ("mapas", "zoom", "INTEGER"),
    ("mapas", "endereco", "TEXT DEFAULT ''"),
    ("mapa_pontos", "lat", "REAL"),
    ("mapa_pontos", "lng", "REAL"),
]

# Mapa_pontos: chave (ip, mapa_id) -> a mesma camera pode estar em varios mapas
# (ex.: no mapa geografico e na planta do terreo). Ver _migrar_chave_mapa_pontos.
COLUNAS_PONTO = ["ip", "mapa_id", "x", "y", "lat", "lng"]
DDL_MAPA_PONTOS = """CREATE TABLE %s (
    ip TEXT NOT NULL,
    mapa_id INTEGER NOT NULL,
    x REAL,
    y REAL,
    lat REAL,
    lng REAL,
    PRIMARY KEY (ip, mapa_id)
)"""
TIPOS_MAPA = ("planta", "osm")
COLUNAS_MAPA = ["id", "nome", "tipo", "arquivo", "largura", "altura", "ordem", "criado",
                "centro_lat", "centro_lng", "zoom", "endereco"]
# Cache de respostas do Nominatim (politica de uso do OSM exige cache)
RETENCAO_CACHE_GEO_DIAS = 30
# Alertas que nao puderam ser enviados neste prazo sao descartados
RETENCAO_FILA_TELEGRAM_DIAS = 7

COLUNAS_DISPOSITIVO = [
    "ip", "mac", "nome", "status", "latencia", "ultimo_visto", "primeira_vista",
    "conhecido", "manual", "bloqueado", "silenciado", "limite_latencia",
    "tipo", "portas", "snapshot_url", "camera_usuario",
    "contador_online", "contador_offline", "contador_eventos",
]
# camera_senha NUNCA e devolvida pela API/exportacao (so "tem_senha_camera")
TIPOS_DISPOSITIVO = ("", "camera", "nvr", "roteador", "switch", "ap",
                     "servidor", "computador", "impressora", "celular", "outro")
COLUNAS_EVENTO = ["id", "timestamp", "tipo", "ip", "descricao"]
COLUNAS_DISCO = [
    "dispositivo", "modelo", "serial", "status", "temperatura",
    "desgaste_percentual", "atributos_criticos", "timestamp",
]
COLUNAS_LATENCIA = ["timestamp", "ip", "latencia_ms", "status"]


def agora():
    return time.strftime(FORMATO_DATA)


def instante_atras(segundos):
    """Timestamp em hora local de 'agora - segundos' (mesmo formato do banco)."""
    return time.strftime(FORMATO_DATA, time.localtime(time.time() - segundos))


# ---------------------------------------------------------------------------
# Conexao
# ---------------------------------------------------------------------------

def uri_leitura(caminho):
    """URI do SQLite; escapa '?', '#' e '%' e aceita caminhos do Windows (C:\\...)."""
    return pathlib.Path(os.path.abspath(caminho)).as_uri() + "?mode=ro"


def conectar(caminho, somente_leitura=False, multithread=False):
    """Abre o banco. Em somente leitura devolve None se o arquivo nao existir."""
    if somente_leitura:
        if not os.path.exists(caminho):
            return None
        conn = sqlite3.connect(uri_leitura(caminho), uri=True, timeout=10,
                               check_same_thread=not multithread)
    else:
        pasta = os.path.dirname(os.path.abspath(caminho))
        os.makedirs(pasta, exist_ok=True)
        # O SQLite criaria com 0644; agente (root) e API (outro usuario, mesmo grupo)
        # precisam escrever. Os arquivos -wal/-shm herdam esta permissao.
        # O_EXCL: nunca abrir um banco existente por fora do SQLite, pois fechar o
        # descritor soltaria as travas (POSIX) das outras conexoes deste processo.
        try:
            os.close(os.open(caminho, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o660))
        except FileExistsError:
            pass
        conn = sqlite3.connect(caminho, timeout=30, check_same_thread=not multithread)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def inicializar(conn, conhecidos=None):
    """Cria/migra o schema, ativa WAL e insere os dispositivos conhecidos."""
    # WAL: leitores (API/CLI) nao bloqueiam o agente e vice-versa
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")

    # Migracao: nome antigo com erro de digitacao
    colunas_disco = _colunas(conn, "discos_smart")
    if "atribuidos_criticos" in colunas_disco and "atributos_criticos" not in colunas_disco:
        conn.execute("ALTER TABLE discos_smart RENAME COLUMN atribuidos_criticos TO atributos_criticos")

    conn.executescript(SCHEMA)
    for tabela, coluna, definicao in COLUNAS_NOVAS:
        if coluna not in _colunas(conn, tabela):
            conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (tabela, coluna, definicao))
    _migrar_chave_mapa_pontos(conn)
    # Indices que dependem das colunas acima / usados na limpeza
    conn.execute("CREATE INDEX IF NOT EXISTS idx_historico_latencia_ts ON historico_latencia(timestamp)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_discos_smart_disp ON discos_smart(dispositivo, id)")

    for ip, nome in (conhecidos or {}).items():
        conn.execute(
            """INSERT OR IGNORE INTO dispositivos
               (ip, mac, nome, status, latencia, ultimo_visto, primeira_vista, conhecido)
               VALUES (?, '', ?, 'offline', 0, '', ?, 1)""",
            (ip, nome, agora()))
    conn.commit()


def _colunas(conn, tabela):
    return [linha[1] for linha in conn.execute("PRAGMA table_info(%s)" % tabela).fetchall()]


def _chave_primaria(conn, tabela):
    """Colunas da chave primaria, na ordem da chave (PRAGMA table_info, campo pk)."""
    info = conn.execute("PRAGMA table_info(%s)" % tabela).fetchall()
    return [linha[1] for linha in sorted(info, key=lambda l: l[5]) if linha[5] > 0]


def _migrar_chave_mapa_pontos(conn):
    """Troca a PK de mapa_pontos de (ip) para (ip, mapa_id), sem perder pontos.

    O SQLite nao altera PK: cria mapa_pontos_novo, copia, apaga a antiga, renomeia
    e recria o indice, tudo numa transacao. So roda se a PK ainda for so 'ip'
    (idempotente). BEGIN IMMEDIATE + nova checagem: se o agente e a API subirem
    juntos, so um deles migra.
    """
    if _chave_primaria(conn, "mapa_pontos") != ["ip"]:
        return
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if _chave_primaria(conn, "mapa_pontos") == ["ip"]:
            antigas = set(_colunas(conn, "mapa_pontos"))
            copiar = ", ".join(c for c in COLUNAS_PONTO if c in antigas)
            conn.execute("DROP TABLE IF EXISTS mapa_pontos_novo")
            conn.execute(DDL_MAPA_PONTOS % "mapa_pontos_novo")
            conn.execute("INSERT INTO mapa_pontos_novo (%s) SELECT %s FROM mapa_pontos" % (copiar, copiar))
            conn.execute("DROP TABLE mapa_pontos")
            conn.execute("ALTER TABLE mapa_pontos_novo RENAME TO mapa_pontos")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mapa_pontos_mapa ON mapa_pontos(mapa_id)")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def limpar_antigos(conn, retencao_latencia_dias, retencao_smart_dias, retencao_eventos_dias,
                   retencao_geocodificacao_dias=RETENCAO_CACHE_GEO_DIAS):
    """Remove dados antigos. Retorna dict com quantas linhas saiu de cada tabela."""
    removidos = {}
    regras = [
        ("historico_latencia", "timestamp", retencao_latencia_dias),
        ("discos_smart", "timestamp", retencao_smart_dias),
        ("eventos", "timestamp", retencao_eventos_dias),
        ("cache_geocodificacao", "criado", retencao_geocodificacao_dias),
        ("fila_telegram", "criado", RETENCAO_FILA_TELEGRAM_DIAS),
    ]
    for tabela, coluna, dias in regras:
        if not dias or dias <= 0:
            continue
        cur = conn.execute("DELETE FROM %s WHERE %s < ?" % (tabela, coluna),
                           (instante_atras(dias * 86400),))
        removidos[tabela] = cur.rowcount
    conn.commit()
    return removidos


# ---------------------------------------------------------------------------
# Fila do Telegram (persistente: sobrevive a queda da internet e a reinicios)
# ---------------------------------------------------------------------------

def fila_telegram_adicionar(conn, mensagem, maximo):
    """Enfileira; acima do maximo apaga as mais antigas. Retorna quantas apagou."""
    conn.execute("INSERT INTO fila_telegram (criado, mensagem) VALUES (?, ?)", (agora(), mensagem))
    descartadas = conn.execute(
        "DELETE FROM fila_telegram WHERE id NOT IN "
        "(SELECT id FROM fila_telegram ORDER BY id DESC LIMIT ?)", (int(maximo),)).rowcount
    conn.commit()
    return descartadas


def fila_telegram_listar(conn, limite=50):
    return [(l["id"], l["mensagem"]) for l in conn.execute(
        "SELECT id, mensagem FROM fila_telegram ORDER BY id LIMIT ?", (int(limite),))]


def fila_telegram_remover(conn, ids):
    conn.executemany("DELETE FROM fila_telegram WHERE id = ?", [(i,) for i in ids])
    conn.commit()


# ---------------------------------------------------------------------------
# Sinal de vida do agente
# ---------------------------------------------------------------------------

def registrar_varredura(conn, intervalo, duracao):
    """Chamado pelo agente ao fim de cada varredura bem-sucedida."""
    conn.execute("INSERT OR REPLACE INTO estado_agente (id, ultima_varredura, intervalo, duracao) "
                 "VALUES (1, ?, ?, ?)", (time.time(), float(intervalo), float(duracao)))
    conn.commit()


def estado_agente(conn):
    """ativo=False se a ultima varredura e mais velha que ~3 ciclos (ou nunca houve)."""
    linha = conn.execute("SELECT ultima_varredura, intervalo, duracao FROM estado_agente").fetchone()
    if linha is None:
        return {"ativo": False, "ultima_varredura": None, "segundos": None}
    segundos = max(0, int(time.time() - linha["ultima_varredura"]))
    tolerancia = 3 * max(linha["intervalo"], linha["duracao"]) + 30
    return {"ativo": segundos <= tolerancia, "segundos": segundos,
            "ultima_varredura": time.strftime(FORMATO_DATA, time.localtime(linha["ultima_varredura"]))}


# ---------------------------------------------------------------------------
# Consultas compartilhadas
# ---------------------------------------------------------------------------

_SELECT_DISP = ", ".join(COLUNAS_DISPOSITIVO) + \
    ", (camera_senha IS NOT NULL AND camera_senha != '') AS tem_senha_camera"


def listar_dispositivos(conn, limite=None):
    sql = ("SELECT %s FROM dispositivos ORDER BY (status = 'offline'), ip"
           % _SELECT_DISP)
    parametros = ()
    if limite:
        sql += " LIMIT ?"
        parametros = (int(limite),)
    return [dict(linha) for linha in conn.execute(sql, parametros).fetchall()]


def obter_dispositivo(conn, ip):
    linha = conn.execute(
        "SELECT %s FROM dispositivos WHERE ip = ?" % _SELECT_DISP, (ip,)
    ).fetchone()
    return dict(linha) if linha else None


def mover_dispositivo(conn, antigo, novo):
    """Passa cadastro, pontos nos mapas e historico para outro IP. Nao faz commit.

    Se ja houver uma linha no IP novo ela e substituida: quem chama garante que
    ela nao tem nada configurado (ver dispositivo_descartavel). Os eventos antigos
    ficam com o IP da epoca, como registro do que aconteceu.
    """
    for tabela in ("dispositivos", "mapa_pontos", "historico_latencia"):
        conn.execute("DELETE FROM %s WHERE ip = ?" % tabela, (novo,))
        conn.execute("UPDATE %s SET ip = ? WHERE ip = ?" % tabela, (novo, antigo))
    linha = conn.execute("SELECT snapshot_url FROM dispositivos WHERE ip = ?", (novo,)).fetchone()
    if linha and linha["snapshot_url"]:   # URL propria com o IP escrito por extenso
        url = re.sub(r"(?<![\d.])%s(?![\d.])" % re.escape(antigo), novo, linha["snapshot_url"])
        conn.execute("UPDATE dispositivos SET snapshot_url = ? WHERE ip = ?", (url, novo))


def dispositivo_descartavel(conn, ip):
    """True se nao ha linha neste IP ou se ela so foi descoberta (nada configurado)."""
    linha = conn.execute(
        """SELECT nome, tipo, portas, limite_latencia, conhecido, manual, bloqueado, silenciado,
                  snapshot_url, camera_usuario FROM dispositivos WHERE ip = ?""", (ip,)).fetchone()
    if linha is not None and any(linha):
        return False
    return conn.execute("SELECT 1 FROM mapa_pontos WHERE ip = ?", (ip,)).fetchone() is None


def listar_eventos(conn, limite=50):
    linhas = conn.execute(
        "SELECT id, timestamp, tipo, ip, descricao FROM eventos ORDER BY id DESC LIMIT ?",
        (int(limite),)).fetchall()
    return [dict(linha) for linha in linhas]


def ultimos_discos(conn):
    """Ultimo snapshot S.M.A.R.T. de cada disco."""
    linhas = conn.execute(
        """SELECT %s FROM discos_smart
           WHERE id IN (SELECT MAX(id) FROM discos_smart GROUP BY dispositivo)
           ORDER BY dispositivo""" % ", ".join(COLUNAS_DISCO)).fetchall()
    return [dict(linha) for linha in linhas]


def historico_discos(conn, limite=None):
    sql = "SELECT %s FROM discos_smart ORDER BY id DESC" % ", ".join(COLUNAS_DISCO)
    parametros = ()
    if limite:
        sql += " LIMIT ?"
        parametros = (int(limite),)
    return [dict(linha) for linha in conn.execute(sql, parametros).fetchall()]


def historico_latencia(conn, ip, horas=24, limite=None):
    """Serie de um IP nas ultimas N horas + estatisticas.

    Verificacoes sem resposta vem com status 'offline' e latencia_ms None; elas
    contam na disponibilidade, mas nao em min/media/max.
    """
    horas = max(1, int(horas))
    fim = time.time()
    inicio = time.strftime(FORMATO_DATA, time.localtime(fim - horas * 3600))
    linhas = conn.execute(
        """SELECT timestamp, ip, latencia_ms, status FROM historico_latencia
           WHERE ip = ? AND timestamp >= ?
           ORDER BY timestamp ASC""",
        (ip, inicio)).fetchall()
    serie = [dict(linha) for linha in linhas]
    for ponto in serie:
        if ponto["status"] != "online":
            ponto["latencia_ms"] = None
    if limite:
        serie = serie[-int(limite):]
    latencias = [float(p["latencia_ms"]) for p in serie if p["latencia_ms"] is not None]
    estatisticas = {
        "quantidade": len(latencias),
        "sem_resposta": len(serie) - len(latencias),
        "disponibilidade": round(100.0 * len(latencias) / len(serie), 2) if serie else None,
        "min": round(min(latencias), 3) if latencias else 0.0,
        "media": round(sum(latencias) / len(latencias), 3) if latencias else 0.0,
        "max": round(max(latencias), 3) if latencias else 0.0,
        "ultima": round(latencias[-1], 3) if latencias else 0.0,
    }
    return {"ip": ip, "horas": horas, "inicio": inicio,
            "fim": time.strftime(FORMATO_DATA, time.localtime(fim)),
            "serie": serie, "estatisticas": estatisticas}


# ---------------------------------------------------------------------------
# Mapas (plantas em imagem e mapas geograficos OSM) e pontos
# ---------------------------------------------------------------------------

_SELECT_MAPA = ", ".join(
    "COALESCE(tipo, 'planta') AS tipo" if c == "tipo" else
    "COALESCE(endereco, '') AS endereco" if c == "endereco" else c
    for c in COLUNAS_MAPA)


def listar_mapas(conn):
    """Mapas (planta: x,y em % da imagem | osm: lat,lng) com seus pontos."""
    mapas = [dict(l) for l in conn.execute(
        "SELECT %s FROM mapas ORDER BY ordem, id" % _SELECT_MAPA)]
    por_mapa = {}
    for linha in conn.execute("SELECT %s FROM mapa_pontos ORDER BY mapa_id, ip" % ", ".join(COLUNAS_PONTO)):
        por_mapa.setdefault(linha["mapa_id"], []).append(dict(linha))
    for mapa in mapas:
        mapa["pontos"] = por_mapa.get(mapa["id"], [])
    return mapas


def obter_mapa(conn, mapa_id):
    linha = conn.execute("SELECT %s FROM mapas WHERE id = ?" % _SELECT_MAPA,
                         (int(mapa_id),)).fetchone()
    return dict(linha) if linha else None


def salvar_ponto(conn, ip, mapa_id, x=None, y=None, lat=None, lng=None):
    """Posiciona (ou move) um dispositivo num mapa. Nao faz commit."""
    conn.execute("INSERT OR REPLACE INTO mapa_pontos (ip, mapa_id, x, y, lat, lng) VALUES (?,?,?,?,?,?)",
                 (ip, int(mapa_id), x, y, lat, lng))


def remover_ponto(conn, ip, mapa_id=None):
    """Tira do mapa indicado (ou de todos, se mapa_id=None). Nao faz commit."""
    if mapa_id is None:
        return conn.execute("DELETE FROM mapa_pontos WHERE ip = ?", (ip,)).rowcount
    return conn.execute("DELETE FROM mapa_pontos WHERE ip = ? AND mapa_id = ?",
                        (ip, int(mapa_id))).rowcount


def listar_pontos_geo(conn, mapa_id=None):
    """Pontos dos mapas geograficos com dados do dispositivo (para KML/CSV/JSON)."""
    sql = """SELECT m.id AS mapa_id, m.nome AS mapa, p.ip, d.nome, d.tipo, d.status,
                    d.latencia, d.limite_latencia, d.bloqueado, p.lat, p.lng
             FROM mapa_pontos p
             JOIN mapas m ON m.id = p.mapa_id
             LEFT JOIN dispositivos d ON d.ip = p.ip
             WHERE COALESCE(m.tipo, 'planta') = 'osm' AND p.lat IS NOT NULL AND p.lng IS NOT NULL"""
    parametros = ()
    if mapa_id is not None:
        sql += " AND m.id = ?"
        parametros = (int(mapa_id),)
    sql += " ORDER BY m.ordem, m.id, p.ip"
    return [dict(l) for l in conn.execute(sql, parametros)]


# ---------------------------------------------------------------------------
# Cache da geocodificacao (Nominatim)
# ---------------------------------------------------------------------------

def cache_geo_obter(conn, consulta, dias=RETENCAO_CACHE_GEO_DIAS):
    """Resposta guardada (lista) se tiver menos de N dias; senao None."""
    linha = conn.execute(
        "SELECT resposta FROM cache_geocodificacao WHERE consulta = ? AND criado >= ?",
        (consulta, instante_atras(dias * 86400))).fetchone()
    if linha is None:
        return None
    try:
        return json.loads(linha[0])
    except ValueError:
        return None


def cache_geo_salvar(conn, consulta, resposta):
    conn.execute("INSERT OR REPLACE INTO cache_geocodificacao (consulta, resposta, criado) VALUES (?,?,?)",
                 (consulta, json.dumps(resposta, ensure_ascii=False), agora()))
    conn.commit()
