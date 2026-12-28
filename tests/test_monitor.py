# -*- coding: utf-8 -*-
"""Testes do Monitor de Rede (somente stdlib).

Rodar na raiz do projeto:  python3 -m unittest discover -s tests -v
"""
import base64
import hashlib
import importlib.util
import io
import json
import os
import shutil
import socket
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RAIZ)

from monitor import config as mconfig  # noqa: E402
from monitor import ajustes, db, exportacao, geo, plataforma, primeira_config  # noqa: E402
import agente_rede  # noqa: E402

PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
JPEG_FAKE = b"\xff\xd8\xff\xe0" + b"0" * 100 + b"\xff\xd9"


def limpar_env():
    for chave in list(os.environ):
        if chave in mconfig.CAMPOS or chave in ("REDE", "PREFIXO", "IP_INICIO", "IP_FIM", "MONITOR_ENV_FILE"):
            del os.environ[chave]


class FakeNotificador:
    def __init__(self):
        self.mensagens = []

    def enviar(self, msg):
        self.mensagens.append(msg)


# ---------------------------------------------------------------------------
class TesteConfig(unittest.TestCase):
    def setUp(self):
        limpar_env()

    def test_precedencia_env_sobre_json_e_cli_sobre_env(self):
        pasta = tempfile.mkdtemp()
        with open(os.path.join(pasta, "c.json"), "w") as f:
            json.dump({"INTERVALO": 30, "GATEWAY": "10.0.0.1", "LIMITE_LATENCIA": 50}, f)
        os.environ["INTERVALO"] = "45"
        cfg = mconfig.carregar_config(cli={"LIMITE_LATENCIA": 99.0},
                                      caminho_json=os.path.join(pasta, "c.json"), ler_env=False)
        self.assertEqual(cfg.intervalo, 45)          # env > json
        self.assertEqual(cfg.gateway, "10.0.0.1")    # json > padrao
        self.assertEqual(cfg.limite_latencia, 99.0)  # cli > tudo

    def test_legado_rede_e_multiplas_redes(self):
        os.environ["REDE"] = "192.168.5.0/24"
        cfg = mconfig.carregar_config(ler_env=False, caminho_json="/nao/existe")
        self.assertEqual(cfg.redes, ["192.168.5.0/24"])
        self.assertEqual(len(cfg.ips_monitorados()), 254)
        os.environ["REDES"] = "10.0.0.0/30, 10.0.1.0/30,10.0.0.0/30"
        cfg = mconfig.carregar_config(ler_env=False, caminho_json="/nao/existe")
        self.assertEqual(cfg.ips_monitorados(), ["10.0.0.1", "10.0.0.2", "10.0.1.1", "10.0.1.2"])

    def test_legado_faixa_parcial(self):
        os.environ.update({"PREFIXO": "192.168.1.", "IP_INICIO": "10", "IP_FIM": "12"})
        cfg = mconfig.carregar_config(ler_env=False, caminho_json="/nao/existe")
        self.assertEqual(cfg.ips_monitorados(), ["192.168.1.10", "192.168.1.11", "192.168.1.12"])

    def test_valor_invalido_vira_aviso(self):
        os.environ["INTERVALO"] = "abc"
        cfg = mconfig.carregar_config(ler_env=False, caminho_json="/nao/existe")
        self.assertEqual(cfg.intervalo, 60)
        self.assertTrue(any("INTERVALO" in a for a in cfg.avisos))

    def test_sem_segredos_padrao(self):
        cfg = mconfig.Config()
        self.assertEqual(cfg.bot_token, "")
        self.assertEqual(cfg.dash_pass, "")

    def test_limite_de_ips(self):
        os.environ["REDES"] = "10.0.0.0/16"
        cfg = mconfig.carregar_config(ler_env=False, caminho_json="/nao/existe")
        self.assertEqual(len(cfg.ips_monitorados()), mconfig.MAX_IPS_VARREDURA)

    def test_rede_invalida_avisa_na_carga_e_nao_acumula(self):
        os.environ["REDES"] = "192.168.1.0/33,10.0.0.0/30"
        cfg = mconfig.carregar_config(ler_env=False, caminho_json="/nao/existe")
        self.assertEqual(cfg.avisos, ["Rede invalida ignorada: 192.168.1.0/33"])
        for _ in range(3):
            self.assertEqual(len(cfg.ips_monitorados()), 2)
        self.assertEqual(len(cfg.avisos), 1)
        os.environ["REDES"] = "abc"
        cfg = mconfig.carregar_config(ler_env=False, caminho_json="/nao/existe")
        self.assertTrue(any("Nenhuma rede valida" in a for a in cfg.avisos))

    def test_ajustes_do_painel(self):
        pasta = tempfile.mkdtemp()
        os.environ.update({"BASE_DIR": pasta, "INTERVALO": "45", "BOT_TOKEN": "do-env", "GATEWAY": "10.0.0.1"})
        cfg = mconfig.carregar_config(ler_env=False)
        self.assertIsNone(cfg.versao_ajustes())
        ajustes.salvar(cfg, ajustes.validar({"INTERVALO": "30", "BOT_TOKEN": "", "SEGUIR_MAC": False}))
        ajustes.salvar(cfg, ajustes.validar({"LIMITE_LATENCIA": "99.5"}))       # soma, nao substitui
        if not plataforma.WINDOWS:
            self.assertEqual(os.stat(cfg.caminho_ajustes).st_mode & 0o777, 0o600)
        self.assertEqual(os.listdir(pasta), ["ajustes.json"])
        cfg.recarregar()
        self.assertEqual((cfg.intervalo, cfg.bot_token, cfg.seguir_mac, cfg.limite_latencia, cfg.gateway),
                         (30, "", False, 99.5, "10.0.0.1"))
        self.assertEqual(mconfig.carregar_config(cli={"INTERVALO": 7}, ler_env=False).intervalo, 7)
        with open(cfg.caminho_ajustes, "w") as f:
            json.dump({"DB_PATH": "/etc/x", "BASE_DIR": "/etc", "INTERVALO": "20"}, f)
        cfg.recarregar()
        self.assertEqual((cfg.db_path, cfg.base_dir, cfg.intervalo), ("", pasta, 20))
        with open(cfg.caminho_ajustes, "w") as f:
            f.write("{quebrado")
        cfg.recarregar()
        self.assertEqual(cfg.intervalo, 45)
        self.assertTrue(any("ajustes.json" in a for a in cfg.avisos))

    def test_ajustes_cobrem_o_env_e_ida_e_volta(self):
        self.assertEqual(set(mconfig.CAMPOS) - set(ajustes.CAMPOS), set(mconfig.SO_NO_ENV))
        original = mconfig.Config(mapa_centro_padrao=(-8.5, -34.0), dispositivos_conhecidos={"10.0.0.1": "A"},
                                  internet_alvos=[])
        for chave, (atributo, conversor) in mconfig.CAMPOS.items():
            valor = getattr(original, atributo)
            texto = ajustes.como_texto(chave, valor)
            if chave in ajustes.CAMPOS and texto:
                self.assertEqual(conversor(ajustes.validar({chave: texto})[chave]), valor, chave)

    def test_ajustes_invalidos(self):
        for chave, valor in (("INTERVALO", "1"), ("INTERVALO", ""), ("INTERVALO", "abc"), ("LIMITE_LATENCIA", "nan"),
                             ("REDES", "10.0.0.0/33"), ("REDES", ""), ("GATEWAY", "-f"), ("PORTA", "70000"),
                             ("DISPOSITIVOS_CONHECIDOS", "10.0.0.1"), ("DASH_USER", "a:b"), ("CHAT_ID", "1\n2"),
                             ("SNAPSHOT_URL_PADRAO", "file:///etc/passwd"), ("DB_PATH", "/x"), ("NADA", "1")):
            with self.assertRaises(ajustes.ErroAjuste, msg=chave):
                ajustes.validar({chave: valor})

    def test_internet_alvos_e_proxy(self):
        def carregar(**env):
            limpar_env()
            os.environ.update(env)
            return mconfig.carregar_config(ler_env=False, caminho_json="/nao/existe")
        self.assertEqual(carregar().internet_alvos, ["1.1.1.1", "8.8.8.8"])
        self.assertEqual(carregar(INTERNET_ALVOS="0").internet_alvos, [])
        self.assertEqual(carregar(INTERNET_ALVOS="9.9.9.9, exemplo.com").internet_alvos, ["9.9.9.9", "exemplo.com"])
        self.assertTrue(carregar(INTERNET_ALVOS="-f").avisos)          # nao vira opcao do ping
        self.assertEqual(carregar(PROXY_CONFIAVEL="127.0.0.1").proxy_confiavel, ["127.0.0.1"])
        self.assertTrue(carregar(PROXY_CONFIAVEL="qualquer").avisos)

    def test_config_mapa_geografico(self):
        cfg = mconfig.carregar_config(ler_env=False, caminho_json="/nao/existe")
        self.assertEqual(cfg.mapa_tile_url, "https://tile.openstreetmap.org/{z}/{x}/{y}.png")
        self.assertIn("OpenStreetMap</a> contributors", cfg.mapa_tile_atribuicao)
        self.assertEqual((cfg.mapa_zoom_max, cfg.mapa_centro_padrao, cfg.nominatim_ativo), (19, None, True))
        os.environ.update({"MAPA_CENTRO_PADRAO": "-8.2861218,-34.9487207", "NOMINATIM_ATIVO": "0",
                           "MAPA_ZOOM_MAX": "18", "NOMINATIM_URL": "http://10.0.0.2:8080/search"})
        cfg = mconfig.carregar_config(ler_env=False, caminho_json="/nao/existe")
        self.assertEqual(cfg.mapa_centro_padrao, (-8.2861218, -34.9487207))
        self.assertEqual((cfg.mapa_zoom_max, cfg.nominatim_ativo, cfg.nominatim_url),
                         (18, False, "http://10.0.0.2:8080/search"))
        os.environ["MAPA_CENTRO_PADRAO"] = "https://www.google.com/maps/@-8.1,-34.9,15z"
        self.assertEqual(mconfig.carregar_config(ler_env=False, caminho_json="/nao/existe").mapa_centro_padrao,
                         (-8.1, -34.9))

    def test_config_mapa_valores_invalidos_viram_aviso(self):
        os.environ.update({"MAPA_CENTRO_PADRAO": "longe daqui", "MAPA_ZOOM_MAX": "30",
                           "MAPA_TILE_URL": "ftp://tiles/{z}/{x}/{y}.png", "NOMINATIM_URL": "nominatim"})
        cfg = mconfig.carregar_config(ler_env=False, caminho_json="/nao/existe")
        self.assertEqual((cfg.mapa_centro_padrao, cfg.mapa_zoom_max), (None, 19))
        self.assertTrue(cfg.mapa_tile_url.startswith("https://tile.openstreetmap.org/"))
        self.assertTrue(cfg.nominatim_url.startswith("https://nominatim.openstreetmap.org/"))
        for chave in ("MAPA_CENTRO_PADRAO", "MAPA_ZOOM_MAX", "MAPA_TILE_URL", "NOMINATIM_URL"):
            self.assertTrue(any(chave in a for a in cfg.avisos), chave)

    def test_dotenv_simples_aspas(self):
        caminho = os.path.join(tempfile.mkdtemp(), ".env")
        with open(caminho, "w") as f:
            f.write('# c\nDASH_PASS="abc def"\nexport CHAT_ID=123\n')
        mconfig._carregar_dotenv_simples(caminho)
        self.assertEqual(os.environ["DASH_PASS"], "abc def")
        self.assertEqual(os.environ["CHAT_ID"], "123")


# ---------------------------------------------------------------------------
class TesteBanco(unittest.TestCase):
    def setUp(self):
        self.pasta = tempfile.mkdtemp()
        self.caminho = os.path.join(self.pasta, "t.db")
        self.conn = db.conectar(self.caminho)
        db.inicializar(self.conn, {"10.0.0.1": "Roteador"})

    def test_wal_e_conhecidos(self):
        self.assertEqual(self.conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(db.obter_dispositivo(self.conn, "10.0.0.1")["nome"], "Roteador")

    def test_janela_latencia_usa_hora_local(self):
        # Amostra de 30 min atras (hora local) precisa aparecer em horas=1
        self.conn.execute("INSERT INTO historico_latencia (ip, timestamp, latencia_ms, status) "
                          "VALUES ('10.0.0.1', ?, 5.0, 'online')", (db.instante_atras(1800),))
        self.conn.execute("INSERT INTO historico_latencia (ip, timestamp, latencia_ms, status) "
                          "VALUES ('10.0.0.1', ?, 9.0, 'online')", (db.instante_atras(7200),))
        self.conn.commit()
        r1 = db.historico_latencia(self.conn, "10.0.0.1", 1)
        r3 = db.historico_latencia(self.conn, "10.0.0.1", 3)
        self.assertEqual(r1["estatisticas"]["quantidade"], 1)
        self.assertEqual(r3["estatisticas"]["quantidade"], 2)
        self.assertEqual(r3["estatisticas"]["max"], 9.0)

    @unittest.skipIf(plataforma.WINDOWS, "permissoes POSIX")
    def test_banco_novo_gravavel_pelo_grupo(self):
        anterior = os.umask(0o007)
        try:
            caminho = os.path.join(self.pasta, "novo.db")
            conn = db.conectar(caminho)
            db.inicializar(conn)
            for sufixo in ("", "-wal", "-shm"):
                self.assertEqual(os.stat(caminho + sufixo).st_mode & 0o777, 0o660, sufixo)
            conn.close()
        finally:
            os.umask(anterior)

    def test_segunda_conexao_nao_solta_as_travas(self):
        # Abrir/fechar o arquivo por fora do SQLite cancelaria as travas do processo, e
        # outro processo apagaria o -wal em uso (perda de dados)
        # (acontece no SQLite 3.40 do Debian 12, nao no 3.53: por isso confere a chamada).
        with mock.patch.object(db.os, "close") as fechar:
            db.conectar(self.caminho).close()
        fechar.assert_not_called()

    def test_estado_agente(self):
        self.assertEqual(db.estado_agente(self.conn),
                         {"ativo": False, "ultima_varredura": None, "segundos": None})
        db.registrar_varredura(self.conn, 60, 6)
        self.assertTrue(db.estado_agente(self.conn)["ativo"])
        self.conn.execute("UPDATE estado_agente SET ultima_varredura = ultima_varredura - 600")
        self.assertFalse(db.estado_agente(self.conn)["ativo"])
        db.registrar_varredura(self.conn, 60, 300)   # rede grande: varredura lenta nao e "parado"
        self.conn.execute("UPDATE estado_agente SET ultima_varredura = ultima_varredura - 600")
        self.assertTrue(db.estado_agente(self.conn)["ativo"])

    def test_limpeza(self):
        velho, novo = db.instante_atras(10 * 86400), db.agora()
        for ts in (velho, novo):
            self.conn.execute("INSERT INTO historico_latencia (ip, timestamp, latencia_ms, status) "
                              "VALUES ('x', ?, 1, 'online')", (ts,))
            self.conn.execute("INSERT INTO discos_smart (timestamp, dispositivo) VALUES (?, '/dev/sda')", (ts,))
        self.conn.commit()
        removidos = db.limpar_antigos(self.conn, 7, 30, 180)
        self.assertEqual(removidos["historico_latencia"], 1)
        self.assertEqual(removidos["discos_smart"], 0)

    def test_senha_camera_nao_vaza(self):
        self.conn.execute("UPDATE dispositivos SET camera_senha='segredo' WHERE ip='10.0.0.1'")
        self.conn.commit()
        d = db.obter_dispositivo(self.conn, "10.0.0.1")
        self.assertNotIn("camera_senha", d)
        self.assertEqual(d["tem_senha_camera"], 1)
        self.assertNotIn("segredo", json.dumps(db.listar_dispositivos(self.conn)))

    def test_migracao_banco_antigo(self):
        antigo = os.path.join(self.pasta, "antigo.db")
        c = sqlite3.connect(antigo)
        c.executescript("""
            CREATE TABLE dispositivos (ip TEXT PRIMARY KEY, mac TEXT DEFAULT '', nome TEXT DEFAULT '',
              status TEXT DEFAULT 'offline', latencia REAL DEFAULT 0, ultimo_visto TEXT DEFAULT '',
              primeira_vista TEXT NOT NULL, conhecido INTEGER DEFAULT 0,
              contador_online INTEGER DEFAULT 0, contador_offline INTEGER DEFAULT 0,
              contador_eventos INTEGER DEFAULT 0);
            CREATE TABLE discos_smart (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL,
              dispositivo TEXT NOT NULL, modelo TEXT NOT NULL DEFAULT '', serial TEXT NOT NULL DEFAULT '',
              status TEXT NOT NULL DEFAULT 'UNKNOWN', temperatura REAL, desgaste_percentual REAL,
              atribuidos_criticos TEXT NOT NULL DEFAULT '');
            INSERT INTO dispositivos (ip, primeira_vista) VALUES ('1.1.1.1', '2026-01-01 00:00:00');
            INSERT INTO discos_smart (timestamp, dispositivo, atribuidos_criticos) VALUES ('t', '/dev/sda', '[]');
        """)
        c.commit()
        c.close()
        conn = db.conectar(antigo)
        db.inicializar(conn)
        self.assertEqual(db.obter_dispositivo(conn, "1.1.1.1")["silenciado"], 0)
        self.assertEqual(db.ultimos_discos(conn)[0]["atributos_criticos"], "[]")
        db.inicializar(conn)  # idempotente

    def test_migracao_mapa_pontos_chave_ip_e_mapa(self):
        antigo = os.path.join(self.pasta, "mapa_antigo.db")
        c = sqlite3.connect(antigo)
        c.executescript("""
            CREATE TABLE mapas (id INTEGER PRIMARY KEY AUTOINCREMENT, nome TEXT NOT NULL,
              arquivo TEXT NOT NULL, largura INTEGER DEFAULT 0, altura INTEGER DEFAULT 0,
              ordem INTEGER DEFAULT 0, criado TEXT NOT NULL);
            CREATE TABLE mapa_pontos (ip TEXT PRIMARY KEY, mapa_id INTEGER NOT NULL,
              x REAL NOT NULL, y REAL NOT NULL);
            CREATE INDEX idx_mapa_pontos_mapa ON mapa_pontos(mapa_id);
            INSERT INTO mapas (nome, arquivo, criado) VALUES ('Terreo', 'a.png', 't'), ('Bloco B', 'b.png', 't');
            INSERT INTO mapa_pontos VALUES ('10.0.0.5', 1, 25.5, 70), ('10.0.0.6', 2, 10, 20);
        """)
        c.commit()
        c.close()
        conn = db.conectar(antigo)
        db.inicializar(conn)
        self.assertEqual(db._chave_primaria(conn, "mapa_pontos"), ["ip", "mapa_id"])
        mapas = db.listar_mapas(conn)
        self.assertEqual([(m["nome"], m["tipo"], m["endereco"]) for m in mapas],
                         [("Terreo", "planta", ""), ("Bloco B", "planta", "")])
        self.assertEqual(mapas[0]["pontos"], [{"ip": "10.0.0.5", "mapa_id": 1, "x": 25.5, "y": 70.0,
                                               "lat": None, "lng": None}])
        self.assertEqual(mapas[1]["pontos"][0]["ip"], "10.0.0.6")
        # mesma camera na planta e num mapa geografico (x/y agora aceitam NULL)
        conn.execute("INSERT INTO mapas (nome, arquivo, criado, tipo, centro_lat, centro_lng, zoom) "
                     "VALUES ('Paiva', '', 't', 'osm', -8.28, -34.94, 16)")
        db.salvar_ponto(conn, "10.0.0.5", 3, lat=-8.2855, lng=-34.9481)
        conn.commit()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM mapa_pontos WHERE ip = '10.0.0.5'").fetchone()[0], 2)
        # idempotente: rodar de novo nao recria nem perde nada
        db.inicializar(conn)
        db.inicializar(conn)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM mapa_pontos").fetchone()[0], 3)
        self.assertIn("idx_mapa_pontos_mapa", [l[1] for l in conn.execute("PRAGMA index_list(mapa_pontos)")])
        tabelas = [l[0] for l in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        self.assertNotIn("mapa_pontos_novo", tabelas)
        self.assertIn("cache_geocodificacao", tabelas)
        self.assertEqual(db.remover_ponto(conn, "10.0.0.5", 3), 1)
        self.assertEqual(db.listar_mapas(conn)[0]["pontos"][0]["x"], 25.5)
        conn.close()

    def test_banco_novo_ja_tem_chave_composta(self):
        self.assertEqual(db._chave_primaria(self.conn, "mapa_pontos"), ["ip", "mapa_id"])
        db.inicializar(self.conn)
        self.assertEqual(db._chave_primaria(self.conn, "mapa_pontos"), ["ip", "mapa_id"])

    def test_cache_geocodificacao_retencao(self):
        self.conn.execute("INSERT INTO cache_geocodificacao VALUES ('velha', '[]', ?)",
                          (db.instante_atras(31 * 86400),))
        db.cache_geo_salvar(self.conn, "nova", [{"nome": "X", "lat": 1.0, "lng": 2.0, "tipo": ""}])
        self.assertIsNone(db.cache_geo_obter(self.conn, "velha"))
        self.assertEqual(db.cache_geo_obter(self.conn, "nova")[0]["lat"], 1.0)
        removidos = db.limpar_antigos(self.conn, 7, 30, 180)
        self.assertEqual(removidos["cache_geocodificacao"], 1)
        self.assertEqual(self.conn.execute("SELECT consulta FROM cache_geocodificacao").fetchall()[0][0], "nova")


# ---------------------------------------------------------------------------
class TesteHisterese(unittest.TestCase):
    def setUp(self):
        self.conn = db.conectar(os.path.join(tempfile.mkdtemp(), "h.db"))
        db.inicializar(self.conn, {"10.0.0.1": "Gateway"})
        self.cfg = mconfig.Config(gateway="10.0.0.1", falhas_para_offline=3, leituras_instabilidade=3,
                                  limite_latencia=100.0, dispositivos_conhecidos={"10.0.0.1": "Gateway"})
        self.estado = agente_rede.EstadoAgente()
        self.notif = FakeNotificador()
        self.primeira = True

    def varrer(self, resultados, macs=None, internet=None):
        resultados = dict(resultados)
        resultados.setdefault("10.0.0.1", (True, 1.0))
        agente_rede.processar_varredura(self.conn, self.cfg, self.estado, self.notif,
                                        resultados, macs or {}, self.primeira, internet)
        self.primeira = False

    def tipos(self):
        return [r[0] for r in self.conn.execute("SELECT tipo FROM eventos ORDER BY id")]

    def status(self, ip):
        return db.obter_dispositivo(self.conn, ip)["status"]

    def test_saiu_so_depois_de_n_falhas_e_retornou(self):
        self.varrer({"10.0.0.5": (True, 5.0)})
        self.assertEqual(self.tipos(), ["NOVO"])
        self.varrer({"10.0.0.5": (False, 0)})
        self.varrer({"10.0.0.5": (False, 0)})
        self.assertEqual(self.status("10.0.0.5"), "online")   # ainda tolerando
        self.assertNotIn("SAIU", self.tipos())
        self.varrer({"10.0.0.5": (False, 0)})
        self.assertEqual(self.status("10.0.0.5"), "offline")
        self.assertEqual(self.tipos().count("SAIU"), 1)
        self.varrer({"10.0.0.5": (False, 0)})
        self.assertEqual(self.tipos().count("SAIU"), 1)       # nao repete
        self.varrer({"10.0.0.5": (True, 3.0)})
        self.assertEqual(self.tipos()[-1], "RETORNOU")

    def test_falha_isolada_nao_gera_evento(self):
        self.varrer({"10.0.0.5": (True, 5.0)})
        for online in (False, True, False, False, True):
            self.varrer({"10.0.0.5": (online, 5.0 if online else 0)})
        self.assertEqual(self.tipos(), ["NOVO"])

    def test_instabilidade_com_histerese(self):
        self.varrer({"10.0.0.5": (True, 5.0)})
        for lat in (150, 150, 20, 150, 150):   # nunca 3 seguidas
            self.varrer({"10.0.0.5": (True, lat)})
        self.assertNotIn("INSTABILIDADE", self.tipos())
        self.varrer({"10.0.0.5": (True, 150)})  # 3a seguida
        self.assertEqual(self.tipos().count("INSTABILIDADE"), 1)
        self.varrer({"10.0.0.5": (True, 20)})
        self.varrer({"10.0.0.5": (True, 150)})
        self.assertEqual(self.tipos().count("INSTABILIDADE"), 1)  # ainda marcado instavel
        self.assertIn("10.0.0.5", self.estado.instaveis)

    def test_limite_por_dispositivo(self):
        self.varrer({"10.0.0.5": (True, 5.0)})
        self.conn.execute("UPDATE dispositivos SET limite_latencia=500 WHERE ip='10.0.0.5'")
        for _ in range(4):
            self.varrer({"10.0.0.5": (True, 300)})
        self.assertNotIn("INSTABILIDADE", self.tipos())

    def test_silenciado_registra_mas_nao_notifica(self):
        self.varrer({"10.0.0.5": (True, 5.0)})
        self.conn.execute("UPDATE dispositivos SET silenciado=1 WHERE ip='10.0.0.5'")
        antes = len(self.notif.mensagens)
        for _ in range(3):
            self.varrer({"10.0.0.5": (False, 0)})
        self.assertIn("SAIU", self.tipos())
        self.assertEqual(len(self.notif.mensagens), antes)

    def test_bloqueado_ignorado(self):
        self.varrer({"10.0.0.5": (True, 5.0)})
        self.conn.execute("UPDATE dispositivos SET bloqueado=1 WHERE ip='10.0.0.5'")
        for _ in range(4):
            self.varrer({"10.0.0.5": (False, 0)})
        self.assertEqual(self.status("10.0.0.5"), "online")

    def test_gateway_com_tolerancia(self):
        self.varrer({})
        self.varrer({"10.0.0.1": (False, 0)})
        self.assertNotIn("GATEWAY_CAIU", self.tipos())
        self.varrer({"10.0.0.1": (False, 0)})
        self.varrer({"10.0.0.1": (False, 0)})
        self.assertEqual(self.tipos().count("GATEWAY_CAIU"), 1)
        self.varrer({"10.0.0.1": (True, 1.0)})
        self.assertEqual(self.tipos()[-1], "GATEWAY_ONLINE")
        self.assertNotIn("SAIU", self.tipos())

    # -- troca de IP (DHCP)
    MAC = "AA:BB:CC:00:00:01"

    def _camera(self, ip="10.0.0.5"):
        self.varrer({ip: (True, 5.0)}, macs={ip: self.MAC})
        self.conn.execute("UPDATE dispositivos SET nome='Portaria', tipo='camera', "
                          "snapshot_url='http://10.0.0.5:80/foto?x=10.0.0.55' WHERE ip=?", (ip,))
        self.conn.execute("INSERT INTO mapas (nome, arquivo, criado) VALUES ('T', 'x', 'x')")
        db.salvar_ponto(self.conn, ip, 1, x=10, y=20)
        self.conn.commit()

    def test_troca_de_ip_leva_o_cadastro(self):
        self._camera()
        for _ in range(3):
            self.assertEqual(self.status("10.0.0.5"), "online")
            self.varrer({"10.0.0.5": (False, 0), "10.0.0.8": (True, 4.0)},
                        macs={"10.0.0.8": self.MAC, "10.0.0.5": self.MAC})   # ARP antigo ainda presente
        d = db.obter_dispositivo(self.conn, "10.0.0.8")
        self.assertEqual((d["nome"], d["tipo"], d["status"]), ("Portaria", "camera", "online"))
        self.assertEqual(d["snapshot_url"], "http://10.0.0.8:80/foto?x=10.0.0.55")
        self.assertEqual([p["ip"] for p in db.listar_mapas(self.conn)[0]["pontos"]], ["10.0.0.8"])
        self.assertGreaterEqual(len(db.historico_latencia(self.conn, "10.0.0.8")["serie"]), 2)
        # sobra do cache ARP no IP antigo nao recria o dispositivo
        self.varrer({"10.0.0.5": (False, 0), "10.0.0.8": (True, 4.0)},
                    macs={"10.0.0.8": self.MAC, "10.0.0.5": self.MAC})
        self.assertIsNone(db.obter_dispositivo(self.conn, "10.0.0.5"))
        self.assertEqual(self.tipos(), ["NOVO", "IP_ALTERADO"])

    def test_troca_de_ip_depois_de_desligado(self):
        self._camera()
        for _ in range(4):
            self.varrer({"10.0.0.5": (False, 0)})
        self.varrer({"10.0.0.5": (False, 0), "10.0.0.8": (True, 4.0)}, macs={"10.0.0.8": self.MAC})
        self.assertEqual(self.tipos(), ["NOVO", "SAIU", "IP_ALTERADO"])

    def test_mesmo_mac_em_dois_ips_nao_move(self):
        self._camera()
        for _ in range(4):
            self.varrer({"10.0.0.5": (True, 1.0), "10.0.0.8": (True, 4.0)},
                        macs={"10.0.0.5": self.MAC, "10.0.0.8": self.MAC})
        self.assertEqual(db.obter_dispositivo(self.conn, "10.0.0.5")["nome"], "Portaria")
        self.assertIsNotNone(db.obter_dispositivo(self.conn, "10.0.0.8"))
        self.assertNotIn("IP_ALTERADO", self.tipos())

    def test_troca_de_ip_nao_atropela_configurado_nem_fixo(self):
        self._camera()
        self.varrer({"10.0.0.8": (True, 1.0), "10.0.0.5": (True, 1.0)}, macs={"10.0.0.8": "AA:BB:CC:00:00:02"})
        self.conn.execute("UPDATE dispositivos SET nome='NVR' WHERE ip='10.0.0.8'")
        for _ in range(4):
            self.varrer({"10.0.0.5": (False, 0), "10.0.0.8": (True, 4.0)}, macs={"10.0.0.8": self.MAC})
        self.assertEqual(db.obter_dispositivo(self.conn, "10.0.0.8")["nome"], "NVR")
        self.assertEqual(db.obter_dispositivo(self.conn, "10.0.0.5")["nome"], "Portaria")
        self.assertNotIn("IP_ALTERADO", self.tipos())

    def test_troca_de_ip_desligada(self):
        self.cfg.seguir_mac = False
        self._camera()
        for _ in range(4):
            self.varrer({"10.0.0.5": (False, 0), "10.0.0.8": (True, 4.0)}, macs={"10.0.0.8": self.MAC})
        self.assertNotIn("IP_ALTERADO", self.tipos())

    # -- historico e redes grandes
    def test_quedas_ficam_no_historico(self):
        self.varrer({"10.0.0.5": (True, 10.0)})
        self.varrer({"10.0.0.5": (False, 0)})
        r = db.historico_latencia(self.conn, "10.0.0.5")
        self.assertEqual([(p["status"], p["latencia_ms"]) for p in r["serie"]], [("online", 10.0), ("offline", None)])
        e = r["estatisticas"]
        self.assertEqual((e["min"], e["media"], e["quantidade"], e["sem_resposta"], e["disponibilidade"]),
                         (10.0, 10.0, 1, 1, 50.0))

    def test_rede_grande_em_rodizio(self):
        self.cfg.redes, self.cfg.internet_alvos = ["10.1.0.0/20"], []
        self.cfg.max_workers, self.cfg.intervalo = 50, 60
        ciclos = []

        def verificar(ip, portas):
            ciclos[-1].append(ip)
            return ip, ip == "10.0.0.1", 1.0
        with mock.patch.object(agente_rede, "verificar_ip", verificar), \
                mock.patch.object(agente_rede, "ler_arp", dict):
            for _ in range(3):
                ciclos.append([])
                self.assertTrue(agente_rede.executar_ciclo(self.conn, self.cfg, self.estado, None, False))
        for ciclo in ciclos:
            self.assertLessEqual(len(ciclo), 1801)
            self.assertIn("10.0.0.1", ciclo)
        self.assertEqual(len(set().union(*ciclos)), 4094 + 1)   # rede inteira + gateway

    def test_queda_do_provedor(self):
        self.varrer({}, internet=True)
        self.varrer({}, internet=False)
        self.varrer({}, internet=False)
        self.assertNotIn("INTERNET_CAIU", self.tipos())
        for _ in range(3):
            self.varrer({}, internet=False)
        self.assertEqual(self.tipos().count("INTERNET_CAIU"), 1)
        self.varrer({}, internet=True)
        self.assertEqual(self.tipos()[-1], "INTERNET_ONLINE")
        self.assertNotIn("GATEWAY_CAIU", self.tipos())

    def test_gateway_fora_nao_duplica_alerta_de_internet(self):
        self.varrer({}, internet=True)
        for _ in range(6):
            self.varrer({"10.0.0.1": (False, 0)}, internet=False)
        self.assertEqual(self.tipos().count("GATEWAY_CAIU"), 1)
        self.assertNotIn("INTERNET_CAIU", self.tipos())
        for _ in range(3):   # gateway voltou, provedor nao
            self.varrer({}, internet=False)
        self.assertEqual(self.tipos().count("INTERNET_CAIU"), 1)

    def test_erro_na_varredura_libera_o_banco(self):
        self.cfg.redes, self.cfg.internet_alvos = ["10.0.0.5/32"], []
        with mock.patch.object(agente_rede, "verificar_ip", lambda ip, portas: (ip, True, 1.0)), \
                mock.patch.object(agente_rede, "ler_arp", dict):
            with mock.patch.object(agente_rede, "registrar_evento", side_effect=RuntimeError("x")):
                self.assertFalse(agente_rede.executar_ciclo(self.conn, self.cfg, self.estado, None, False))
            self.assertFalse(self.conn.in_transaction)
            self.assertFalse(db.estado_agente(self.conn)["ativo"])
            self.assertTrue(agente_rede.executar_ciclo(self.conn, self.cfg, self.estado, None, False))
        self.assertTrue(db.estado_agente(self.conn)["ativo"])

    def test_telegram_escapa_html(self):
        self.varrer({"10.0.0.5": (True, 5.0)})
        self.conn.execute("UPDATE dispositivos SET nome='<b>A&B</b>' WHERE ip='10.0.0.5'")
        for _ in range(3):
            self.varrer({"10.0.0.5": (False, 0)})
        msg = self.notif.mensagens[-1]
        self.assertIn("&lt;b&gt;A&amp;B&lt;/b&gt;", msg)
        self.assertNotIn("<b>A&B</b>", msg)

    def test_ip_fantasma_nao_cria_linha(self):
        self.varrer({"10.0.0.9": (False, 0)})
        self.assertIsNone(db.obter_dispositivo(self.conn, "10.0.0.9"))
        self.varrer({"10.0.0.9": (False, 0)}, macs={"10.0.0.9": "AA:BB:CC:DD:EE:FF"})
        self.assertEqual(db.obter_dispositivo(self.conn, "10.0.0.9")["mac"], "AA:BB:CC:DD:EE:FF")


# ---------------------------------------------------------------------------
class TestePlataforma(unittest.TestCase):
    def test_ping_local(self):
        online, latencia = plataforma.ping("127.0.0.1")
        self.assertTrue(online)
        self.assertGreaterEqual(latencia, 0)
        self.assertEqual(plataforma.ping("nome.invalido."), (False, 0.0))

    def test_arp_metricas_e_discos(self):
        self.assertIsInstance(plataforma.tabela_arp(), dict)
        total, ocioso = plataforma.tempos_cpu()
        self.assertGreaterEqual(total, ocioso)
        total, livre, disponivel = plataforma.memoria()
        self.assertGreater(total, disponivel)
        self.assertGreater(disponivel, 0)
        self.assertGreater(plataforma.uptime(), 0)
        self.assertGreater(plataforma.uso_disco(plataforma.particoes_padrao()[0])[0], 0)
        self.assertIsInstance(plataforma.listar_discos(), list)

    def test_enderecos_e_unidades_deste_computador(self):
        # direto, sem o try de enderecos_locais: um erro na leitura das placas aparece aqui
        placas = plataforma._adaptadores_windows() if plataforma.WINDOWS else plataforma._adaptadores_linux()
        self.assertTrue(all(p["nome"] for p in placas))
        enderecos = plataforma.enderecos_locais()
        self.assertTrue(enderecos, "nenhum IPv4 encontrado neste computador")
        for e in enderecos:
            self.assertEqual(set(e), {"ip", "prefixo", "rede", "adaptador", "gateway", "principal"})
            self.assertFalse(e["ip"].startswith(("127.", "169.254.")))
        unidades = plataforma.unidades_disco()
        self.assertTrue(all(total > 0 for _, total in unidades))
        if plataforma.WINDOWS:   # o disco do sistema sempre aparece
            self.assertIn(plataforma.particoes_padrao()[0].upper(), [u for u, _ in unidades])

    def test_varios_ips_na_mesma_placa(self):
        placas = [
            {"nome": "vEthernet (WSL)", "ips": [("172.25.48.1", "255.255.240.0")], "gateways": [], "principal": False},
            {"nome": "Ethernet", "gateways": ["192.168.1.1"], "principal": True,
             "ips": [("172.20.20.1", "255.255.255.0"), ("192.168.1.200", "24"), ("169.254.3.4", "16")]},
            {"nome": "Loopback", "ips": [("127.0.0.1", "8")], "gateways": []},
            {"nome": "Desligada", "ips": [("0.0.0.0", "0.0.0.0")], "gateways": []},
        ]
        enderecos = plataforma.montar_enderecos(placas)
        self.assertEqual([(e["ip"], e["prefixo"], e["gateway"], e["principal"]) for e in enderecos], [
            ("192.168.1.200", 24, "192.168.1.1", True),     # placa principal primeiro, a rede do gateway antes
            ("172.20.20.1", 24, "", True),
            ("172.25.48.1", 20, "", False)])
        self.assertEqual(enderecos[1]["rede"], "172.20.20.0/24")
        self.assertEqual(enderecos[1]["adaptador"], "Ethernet")
        # sem a rota padrao, vale a primeira placa que tem gateway
        for placa in placas:
            placa["principal"] = False
        self.assertEqual([e["ip"] for e in plataforma.montar_enderecos(placas) if e["principal"]],
                         ["192.168.1.200", "172.20.20.1"])

    def test_montagens_do_linux(self):
        texto = ("sysfs /sys sysfs rw 0 0\n/dev/sda2 / ext4 rw 0 0\n/dev/sda1 /boot/efi vfat rw 0 0\n"
                 "/dev/loop3 /snap/core/1 squashfs ro 0 0\n/dev/sdb1 /mnt/Storage1 xfs rw 0 0\n"
                 "/dev/sdc1 /mnt/Meus\\040Dados ntfs3 rw 0 0\ntmpfs /run tmpfs rw 0 0\n"
                 "/dev/sda2 /var/lib/docker/overlay ext4 rw 0 0\n/dev/sdb1 /mnt/Storage1 xfs rw 0 0\n"
                 "/dev/sda2 /home ext4 rw 0 0\n")
        self.assertEqual(plataforma.interpretar_montagens(texto), ["/", "/mnt/Storage1", "/mnt/Meus Dados"])

    def test_tabela_arp_do_windows(self):
        def linha(ip, mac, tipo, tamanho=6):
            return struct.pack("<LL8s4sL", 7, tamanho, bytes.fromhex(mac), socket.inet_aton(ip), tipo)
        bruto = struct.pack("<L", 5) + linha("192.168.1.5", "aabbcc000001", 3) \
            + linha("192.168.1.6", "aabbcc000002", 2) + linha("192.168.1.255", "ffffffffffff", 4) \
            + linha("224.0.0.22", "01005e000016", 4) + linha("192.168.1.7", "000000000000", 3)
        self.assertEqual(plataforma.interpretar_tabela_ip(bruto), {"192.168.1.5": "AA:BB:CC:00:00:01"})

    def test_banco_em_pasta_com_caracteres_especiais(self):
        caminho = os.path.join(tempfile.mkdtemp(), "São João #1 50%", "b.db")
        conn = db.conectar(caminho)
        db.inicializar(conn, {"10.0.0.1": "R"})
        leitura = db.conectar(caminho, somente_leitura=True)
        self.assertEqual(len(db.listar_dispositivos(leitura)), 1)
        leitura.close()
        conn.close()

    def test_porta_livre(self):
        with socket.socket() as ocupante:
            ocupante.bind(("127.0.0.1", 0))
            ocupante.listen()
            porta = ocupante.getsockname()[1]
            self.assertFalse(plataforma.porta_livre("127.0.0.1", porta))
            self.assertFalse(plataforma.porta_livre("0.0.0.0", porta))
        self.assertTrue(plataforma.porta_livre("127.0.0.1", porta))
        self.assertFalse(plataforma.porta_livre("203.0.113.7", 0))

    @unittest.skipUnless(plataforma.WINDOWS, "so no Windows")
    def test_conta_do_servico_no_windows(self):
        sys.path.insert(0, os.path.join(RAIZ, "empacotar", "windows"))
        self.addCleanup(sys.path.pop, 0)
        import instalacao
        self.assertEqual(instalacao.sid_do_servico("TrustedInstaller"),   # valor publico e fixo
                         "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464")
        caminho = os.path.join(tempfile.mkdtemp(), "s.txt")
        for senha, serve in (("curta", False), (" espacos nas pontas", False), ("boa-senha-1", True), ("", None)):
            with open(caminho, "w", encoding="utf-8-sig") as f:
                f.write(senha + "\r\n")
            if serve is False:
                self.assertRaises(ValueError, instalacao.ler_senha, caminho)
            else:
                self.assertEqual(instalacao.ler_senha(caminho), senha or None)


# ---------------------------------------------------------------------------
class TestePrimeiraConfig(unittest.TestCase):
    def _detectar(self, ips, gateway, outras=()):
        placas = [{"nome": "Ethernet", "ips": ips, "gateways": [gateway], "principal": True}]
        placas += [{"nome": "Virtual", "ips": list(outras), "gateways": []}]
        return primeira_config.detectar_rede(lambda: plataforma.montar_enderecos(placas))

    def test_detecta_rede(self):
        self.assertEqual(self._detectar([("192.168.7.3", "24")], "192.168.7.1"),
                         {"REDES": "192.168.7.0/24", "GATEWAY": "192.168.7.1", "SERVIDOR": "192.168.7.3",
                          "DISPOSITIVOS_CONHECIDOS": "192.168.7.1=Roteador,192.168.7.3=Servidor"})
        self.assertEqual(self._detectar([("192.168.7.3", "255.255.255.0")], "192.168.7.1")["REDES"], "192.168.7.0/24")
        self.assertEqual(self._detectar([("10.1.2.3", "8")], "10.0.0.1")["REDES"], "10.1.2.0/24")
        self.assertEqual(self._detectar([("10.1.2.3", "24")], "192.168.0.1"), {})
        self.assertEqual(primeira_config.detectar_rede(lambda: []), {})

    def test_detecta_todas_as_redes_da_placa(self):
        # 192.168.1.200 e 172.20.20.1 na mesma placa; a placa virtual do WSL fica de fora
        achado = self._detectar([("172.20.20.1", "255.255.255.0"), ("192.168.1.200", "255.255.255.0")],
                                "192.168.1.1", outras=[("172.25.48.1", "20")])
        self.assertEqual(achado, {
            "REDES": "192.168.1.0/24,172.20.20.0/24", "GATEWAY": "192.168.1.1", "SERVIDOR": "192.168.1.200",
            "DISPOSITIVOS_CONHECIDOS": "192.168.1.1=Roteador,192.168.1.200=Servidor,172.20.20.1=Servidor"})
        cfg = mconfig.Config()
        cfg.redes = achado["REDES"].split(",")
        ips = cfg.ips_monitorados()
        self.assertEqual((len(ips), ips[0], ips[-1]), (508, "192.168.1.1", "172.20.20.254"))

    def test_opcoes_do_painel(self):
        enderecos = [{"ip": "192.168.1.200", "prefixo": 24, "adaptador": "Ethernet", "principal": True},
                     {"ip": "192.168.1.201", "prefixo": 24, "adaptador": "Ethernet", "principal": True},
                     {"ip": "172.20.20.1", "prefixo": 24, "adaptador": "Ethernet", "principal": True},
                     {"ip": "10.9.8.7", "prefixo": 8, "adaptador": "VPN", "principal": False}]
        unidades = [("%s:\\" % letra, 10 ** 12) for letra in "CDEFGHIJ"]   # mais de 5 unidades
        opcoes = ajustes.opcoes(lambda: enderecos, lambda: unidades)
        self.assertEqual([r["valor"] for r in opcoes["REDES"]], ["192.168.1.0/24", "172.20.20.0/24", "10.9.8.0/24"])
        self.assertEqual(opcoes["REDES"][1], {"valor": "172.20.20.0/24", "ip": "172.20.20.1",
                                              "adaptador": "Ethernet", "principal": True})
        self.assertEqual(len(opcoes["PARTICOES"]), 8)
        self.assertEqual(ajustes.validar({"PARTICOES": ",".join(u for u, _ in unidades)})["PARTICOES"],
                         "C:\\,D:\\,E:\\,F:\\,G:\\,H:\\,I:\\,J:\\")
        cfg = mconfig.Config()
        cfg.aplicar({"PARTICOES": "C:\\,D:\\,E:\\,F:\\,G:\\,H:\\,I:\\,J:\\"}, "teste")
        self.assertEqual(len(cfg.particoes), 8)

    def test_config_gerada_e_lida_de_volta(self):
        limpar_env()
        self.addCleanup(limpar_env)
        pasta = tempfile.mkdtemp()
        caminho = os.path.join(pasta, "c.env")
        with open(caminho, "w", encoding="utf-8") as f:
            f.write(primeira_config.gerar(os.path.join(RAIZ, ".env.example"), pasta, "senha#com espaço"))
        mconfig._carregar_dotenv_simples(caminho)
        cfg = mconfig.carregar_config(ler_env=False)
        self.assertEqual((cfg.base_dir, cfg.dash_pass, cfg.avisos), (pasta, "senha#com espaço", []))

    def test_preenche_modelo(self):
        with open(os.path.join(RAIZ, ".env.example"), encoding="utf-8") as f:
            texto = primeira_config.aplicar(f.read(), {"DASH_PASS": r"a\1b", "DB_PATH": "", "NOVA": "x"})
        linhas = texto.splitlines()
        self.assertEqual([l for l in linhas if l.startswith("DASH_PASS")], [r"DASH_PASS=a\1b"])
        self.assertIn("DB_PATH=", linhas)
        self.assertEqual(linhas[-1], "NOVA=x")


# ---------------------------------------------------------------------------
class TesteFilaTelegram(unittest.TestCase):
    def setUp(self):
        self.caminho = os.path.join(tempfile.mkdtemp(), "f.db")
        self.conn = db.conectar(self.caminho)
        self.addCleanup(self.conn.close)
        db.inicializar(self.conn)
        self.enviadas = []
        self.erro = None

    def notificador(self):
        with mock.patch.object(agente_rede.threading, "Thread"):   # sem thread: teste controla o envio
            return agente_rede.NotificadorTelegram("TOKEN", "1", True, self.caminho)

    def urlopen(self, requisicao, timeout=None):
        texto = json.loads(requisicao.data.decode())["text"]
        erro = self.erro(texto) if self.erro else None
        if erro:
            raise erro
        self.enviadas.append(texto)
        return io.BytesIO(b"{}")

    def processar(self, notif):
        with mock.patch.object(agente_rede.urllib.request, "urlopen", self.urlopen):
            return notif.enviar_pendentes(self.conn)

    @staticmethod
    def http(codigo, corpo):
        return urllib.error.HTTPError("http://x", codigo, "erro", {}, io.BytesIO(json.dumps(corpo).encode()))

    def test_sem_internet_guarda_e_entrega_depois_de_reiniciar(self):
        notif = self.notificador()
        notif.enviar("GATEWAY_CAIU")
        notif.enviar("SAIU")
        self.erro = lambda texto: urllib.error.URLError("rede fora")
        esperas = [self.processar(notif) for _ in range(8)]
        self.assertEqual(esperas[:3], [5, 10, 20])
        self.assertEqual(esperas[-1], 120)
        self.erro = None
        self.assertEqual(self.processar(self.notificador()), 0)    # "agente reiniciado"
        self.assertEqual(self.enviadas, ["GATEWAY_CAIU\n\nSAIU"])
        self.assertEqual(db.fila_telegram_listar(self.conn), [])

    def test_ajuste_do_painel_liga_o_telegram_e_troca_o_gateway(self):
        limpar_env()
        os.environ["BASE_DIR"] = os.path.dirname(self.caminho)
        self.addCleanup(limpar_env)
        cfg = mconfig.carregar_config(ler_env=False)
        with mock.patch.object(agente_rede.threading, "Thread") as thread:
            notif = agente_rede.NotificadorTelegram("", "", True, self.caminho)
            self.assertFalse(notif.ativo)
            estado = agente_rede.EstadoAgente()
            estado.gateway_online = True
            ajustes.salvar(cfg, {"BOT_TOKEN": "T", "CHAT_ID": "9", "GATEWAY": "10.0.0.9"})
            agente_rede.aplicar_ajustes(cfg, estado, notif)
            agente_rede.aplicar_ajustes(cfg, estado, notif)
            self.assertEqual(thread.call_count, 1)
        self.assertTrue(notif.ativo)
        self.assertEqual((notif.bot_token, cfg.gateway, estado.gateway_online), ("T", "10.0.0.9", None))

    def test_respeita_retry_after(self):
        notif = self.notificador()
        notif.enviar("x")
        self.erro = lambda texto: self.http(429, {"parameters": {"retry_after": 17}})
        self.assertEqual(self.processar(notif), 17)
        self.assertEqual(len(db.fila_telegram_listar(self.conn)), 1)

    def test_mensagem_invalida_nao_trava_as_outras(self):
        notif = self.notificador()
        for texto in ("boa1", "ruim", "boa2"):
            notif.enviar(texto)
        self.erro = lambda texto: self.http(400, {"description": "Bad Request: can't parse entities"}) \
            if "ruim" in texto else None
        self.assertEqual(self.processar(notif), 0)
        self.assertEqual(self.enviadas, ["boa1", "boa2"])

    def test_chat_errado_mantem_na_fila(self):
        notif = self.notificador()
        notif.enviar("x")
        self.erro = lambda texto: self.http(400, {"description": "Bad Request: chat not found"})
        self.assertGreater(self.processar(notif), 0)
        self.assertEqual(len(db.fila_telegram_listar(self.conn)), 1)

    def test_fila_limitada_e_lotes_no_tamanho(self):
        notif = self.notificador()
        notif.MAX_FILA = 3
        for letra in "abcd":
            notif.enviar(letra * 2000)
        self.assertEqual(self.processar(notif), 0)
        self.assertEqual([t[0] for t in self.enviadas], ["b", "c", "d"])

    def test_thread_entrega(self):
        with mock.patch.object(agente_rede.NotificadorTelegram, "JANELA_AGRUPAMENTO", 0.05), \
                mock.patch.object(agente_rede.urllib.request, "urlopen", self.urlopen):
            agente_rede.NotificadorTelegram("TOKEN", "1", True, self.caminho).enviar("oi")
            limite = time.time() + 5
            while (not self.enviadas or db.fila_telegram_listar(self.conn)) and time.time() < limite:
                time.sleep(0.02)
        self.assertEqual(self.enviadas, ["oi"])


# ---------------------------------------------------------------------------
class TesteSmartEPing(unittest.TestCase):
    def test_formato_oficial_smartctl(self):
        dados = {
            "model_name": "Samsung SSD 870", "serial_number": "S1",
            "smart_status": {"passed": True}, "temperature": {"current": 38},
            "ata_smart_attributes": {"table": [
                {"name": "Reallocated_Sector_Ct", "value": 100, "raw": {"value": 0}},
                {"name": "Wear_Leveling_Count", "value": 97, "raw": {"value": 12}}]},
        }
        snap = agente_rede._extrair_dados_smart(dados, "/dev/sda")
        self.assertEqual((snap["modelo"], snap["status"], snap["temperatura"]), ("Samsung SSD 870", "PASSED", 38.0))
        self.assertEqual(snap["desgaste_percentual"], 3.0)   # 97 = vida restante
        self.assertIn("REALLOCATED", snap["atributos_criticos"])

    def test_desgaste_ssd(self):
        def desgaste(nome, valor, **extra):
            return agente_rede._extrair_desgaste_smart(dict(
                {"ata_smart_attributes": {"table": [{"name": nome, "value": valor, "raw": {"value": 5}}]}}, **extra))
        self.assertEqual(desgaste("Wear_Leveling_Count", 100), 0.0)
        self.assertEqual(desgaste("Percent_Lifetime_Remain", 80), 20.0)
        self.assertEqual(desgaste("Media_Wearout_Indicator", 0), 100.0)
        self.assertIsNone(desgaste("Wear_Leveling_Count", 200))        # escala desconhecida
        self.assertIsNone(desgaste("Raw_Read_Error_Rate", 100))        # HD comum
        self.assertEqual(desgaste("Wear_Leveling_Count", 100, endurance_used={"current_percent": 12}), 12.0)

    def test_nvme_e_falha(self):
        dados = {"smart_status": {"passed": False},
                 "nvme_smart_health_information_log": {"percentage_used": 7}}
        snap = agente_rede._extrair_dados_smart(dados, "/dev/nvme0")
        self.assertEqual(snap["status"], "FAILED")
        self.assertEqual(snap["desgaste_percentual"], 7.0)

    def test_alerta_smart_cooldown(self):
        conn = db.conectar(os.path.join(tempfile.mkdtemp(), "s.db"))
        db.inicializar(conn)
        mon = agente_rede.MonitorSmart(mconfig.Config(smart_temp_max=50, smart_alerta_cooldown=3600), None)
        quente = {"dispositivo": "/dev/sda", "status": "PASSED", "temperatura": 60,
                  "desgaste_percentual": None, "modelo": "", "serial": "", "atributos_criticos": "[]"}
        self.assertTrue(mon.avaliar(conn, quente))
        self.assertFalse(mon.avaliar(conn, quente))

    def _smart(self, status="PASSED", temp=40, **setores):
        return {"dispositivo": "/dev/sda", "status": status, "temperatura": temp,
                "desgaste_percentual": None,
                "atributos_criticos": json.dumps([{"nome": n, "valor": v} for n, v in setores.items()])}

    def _monitor(self):
        conn = db.conectar(os.path.join(tempfile.mkdtemp(), "s.db"))
        self.addCleanup(conn.close)
        db.inicializar(conn)
        return conn, agente_rede.MonitorSmart(
            mconfig.Config(smart_temp_max=50, smart_alerta_cooldown=3600), None)

    def test_falha_nao_e_escondida_pelo_cooldown_de_temperatura(self):
        conn, mon = self._monitor()
        self.assertTrue(mon.avaliar(conn, self._smart(temp=60)))
        self.assertTrue(mon.avaliar(conn, self._smart("FAILED")))
        self.assertFalse(mon.avaliar(conn, self._smart("FAILED")))      # nao repete
        self.assertFalse(mon.avaliar(conn, self._smart("UNKNOWN")))
        self.assertFalse(mon.avaliar(conn, self._smart("FAILED")))      # leitura ruim nao rearma

    def test_alerta_quando_setores_defeituosos_aumentam(self):
        conn, mon = self._monitor()
        self.assertFalse(mon.avaliar(conn, self._smart(CURRENT_PENDING_SECTOR=0, RAW_READ_ERROR_RATE=999)))
        self.assertTrue(mon.avaliar(conn, self._smart(CURRENT_PENDING_SECTOR=8)))
        self.assertFalse(mon.avaliar(conn, self._smart(CURRENT_PENDING_SECTOR=8)))
        self.assertTrue(mon.avaliar(conn, self._smart(CURRENT_PENDING_SECTOR=9)))
        self.assertIn("CURRENT_PENDING_SECTOR: 9", db.listar_eventos(conn, 1)[0]["descricao"])

    def test_falha_reavisada_se_o_banco_falhar(self):
        conn, mon = self._monitor()
        with mock.patch.object(agente_rede, "registrar_evento", side_effect=sqlite3.OperationalError):
            with self.assertRaises(sqlite3.OperationalError):
                mon.avaliar(conn, self._smart("FAILED"))
        self.assertTrue(mon.avaliar(conn, self._smart("FAILED")))

    def test_parse_portas(self):
        self.assertEqual(agente_rede.parse_portas("554, 80;x,99999,0"), [554, 80])

    def test_testar_portas(self):
        servidor = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        porta = servidor.server_address[1]
        ok, lat = agente_rede.testar_portas("127.0.0.1", [1, porta], timeout=0.5)
        servidor.server_close()
        self.assertTrue(ok)
        self.assertGreaterEqual(lat, 0)


# ---------------------------------------------------------------------------
class TesteGeo(unittest.TestCase):
    """Mesmos casos documentados no README para o campo "Colar link" do dashboard."""

    def test_links_do_google_maps_e_coordenadas(self):
        esperado = (-8.2861218, -34.9487207)
        casos = [
            "https://www.google.com/maps/place/Reserva+do+Paiva/@-8.2861218,-34.9487207,3042m/data=!3m1!1e3",
            "https://www.google.com/maps/@-8.2861218,-34.9487207,17z",
            "https://www.google.com/maps?q=-8.2861218,-34.9487207",
            "https://maps.google.com/?q=-8.2861218,%20-34.9487207&z=17",
            "https://www.google.com/maps/search/?api=1&query=-8.2861218%2C-34.9487207",
            "https://www.google.com/maps/place/X/data=!4m6!3m5!1s0x0:0x0!8m2!3d-8.2861218!4d-34.9487207",
            "-8.2861218, -34.9487207",
            "-8.2861218,-34.9487207",
            "  (-8.2861218; -34.9487207) ",
        ]
        for texto in casos:
            self.assertEqual(geo.extrair_coordenadas(texto), esperado, texto)
        for texto in ("", None, "Reserva do Paiva", "https://maps.app.goo.gl/AbCdEf123",
                      "91, 10", "10, 181", "-8.28", "1234.5,10"):
            self.assertIsNone(geo.extrair_coordenadas(texto), texto)

    def test_origem_csp_dos_tiles(self):
        self.assertEqual(geo.origem_csp("https://tile.openstreetmap.org/{z}/{x}/{y}.png"),
                         "https://tile.openstreetmap.org")
        self.assertEqual(geo.origem_csp("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png"),
                         "https://*.tile.openstreetmap.org")
        self.assertEqual(geo.origem_csp("http://10.0.0.2:8080/tiles/{z}/{x}/{y}.png"), "http://10.0.0.2:8080")
        self.assertEqual(geo.origem_csp("/tiles/{z}/{x}/{y}.png"), "")
        self.assertEqual(geo.origem_csp("https://x.com;script-src*/{z}/{x}/{y}"), "")

    def test_normalizar_consulta_e_user_agent(self):
        self.assertEqual(geo.normalizar_consulta("  Reserva   DO\tPaiva "), "reserva do paiva")
        self.assertRegex(geo.user_agent(""), r"^MonitorRede/\d+\.\d+")
        self.assertEqual(geo.user_agent("ti@empresa.com.br"), "MonitorRede/%s (+ti@empresa.com.br)" % geo.__version__)

    def test_kml_escapa_xml(self):
        pontos = [{"mapa_id": 1, "mapa": "A & B", "ip": "10.0.0.5", "nome": 'Cam <1> & "x"\x01',
                   "tipo": "camera", "status": "offline", "lat": -8.5, "lng": -34.25}]
        raiz = ET.fromstring(exportacao.para_kml(pontos, "T<>"))
        ns = {"k": "http://www.opengis.net/kml/2.2"}
        self.assertEqual(raiz.find("k:Document/k:Folder/k:name", ns).text, "A & B")
        marca = raiz.find(".//k:Placemark", ns)
        self.assertEqual(marca.find("k:name", ns).text, 'Cam <1> & "x"')
        self.assertEqual(marca.find("k:Point/k:coordinates", ns).text, "-34.2500000,-8.5000000,0")
        self.assertEqual(marca.find("k:styleUrl", ns).text, "#offline")


# ---------------------------------------------------------------------------
# Nominatim falso: registra cada pedido (instante, parametros, User-Agent)
class NominatimFalso(BaseHTTPRequestHandler):
    pedidos = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        NominatimFalso.pedidos.append((time.monotonic(), dict(urllib.parse.parse_qsl(url.query)),
                                       self.headers.get("User-Agent", "")))
        corpo = json.dumps([
            {"place_id": 1, "lat": "-8.2861218", "lon": "-34.9487207", "category": "place",
             "type": "suburb", "display_name": "Reserva do Paiva, Cabo de Santo Agostinho, PE, Brasil"},
            {"place_id": 2, "lat": "nao-e-numero", "lon": "0", "display_name": "descartado"},
        ]).encode("utf-8")
        self.send_response(200 if url.path == "/search" else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(corpo)))
        self.end_headers()
        self.wfile.write(corpo)


# ---------------------------------------------------------------------------
# Camera falsa com autenticacao Digest (como a Hikvision)
class CameraFalsa(BaseHTTPRequestHandler):
    USUARIO, SENHA, REALM, NONCE = "visor", "cam123", "IP Camera", "abc123"
    chamadas = 0

    def log_message(self, *a):
        pass

    def do_GET(self):
        CameraFalsa.chamadas += 1
        if self.path != "/ISAPI/Streaming/channels/101/picture":
            self.send_response(404)
            self.end_headers()
            return
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Digest ") and self._digest_ok(auth[7:]):
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(JPEG_FAKE)))
            self.end_headers()
            self.wfile.write(JPEG_FAKE)
            return
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Digest realm="%s", nonce="%s", qop="auth"' % (self.REALM, self.NONCE))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _digest_ok(self, texto):
        campos = {}
        for parte in texto.split(","):
            k, _, v = parte.strip().partition("=")
            campos[k] = v.strip('"')
        md5 = lambda s: hashlib.md5(s.encode()).hexdigest()  # noqa: E731
        ha1 = md5("%s:%s:%s" % (self.USUARIO, self.REALM, self.SENHA))
        ha2 = md5("GET:%s" % campos.get("uri"))
        esperado = md5("%s:%s:%s:%s:%s:%s" % (ha1, campos.get("nonce"), campos.get("nc"),
                                              campos.get("cnonce"), campos.get("qop"), ha2))
        return campos.get("username") == self.USUARIO and campos.get("response") == esperado


class TesteApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        limpar_env()
        cls.pasta = tempfile.mkdtemp()
        cls.camera = ThreadingHTTPServer(("127.0.0.1", 0), CameraFalsa)
        threading.Thread(target=cls.camera.serve_forever, daemon=True).start()
        porta_cam = cls.camera.server_address[1]
        cls.nominatim = ThreadingHTTPServer(("127.0.0.1", 0), NominatimFalso)
        threading.Thread(target=cls.nominatim.serve_forever, daemon=True).start()
        os.environ.update({
            "MONITOR_ENV_FILE": "/nao/existe", "BASE_DIR": cls.pasta, "DASH_USER": "admin",
            "DASH_PASS": "senha-de-teste-123", "HOST_BIND": "127.0.0.1", "PORTA": "0",
            "CAMERA_USER": "visor", "CAMERA_PASS": "cam123",
            "SNAPSHOT_URL_PADRAO": "http://{ip}:%d/ISAPI/Streaming/channels/101/picture" % porta_cam,
            "NOMINATIM_URL": "http://127.0.0.1:%d/search" % cls.nominatim.server_address[1],
        })
        spec = importlib.util.spec_from_file_location("api_teste", os.path.join(RAIZ, "dashboard", "api.py"))
        cls.api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.api)
        conn = db.conectar(cls.api.CFG.caminho_banco)
        db.inicializar(conn)
        conn.execute("INSERT INTO dispositivos (ip, nome, status, primeira_vista, tipo) "
                     "VALUES ('127.0.0.1', 'Cam', 'online', 'x', 'camera')")
        conn.commit()
        conn.close()
        cls.servidor = ThreadingHTTPServer(("127.0.0.1", 0), cls.api.Manipulador)
        threading.Thread(target=cls.servidor.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.servidor.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.servidor.shutdown()
        cls.camera.shutdown()
        cls.nominatim.shutdown()
        shutil.rmtree(cls.pasta, ignore_errors=True)

    def req(self, metodo, caminho, corpo=None, auth=True, csrf=True, tipo="application/json", senha=None):
        cabecalhos = {}
        if auth:
            cred = "admin:%s" % (senha or "senha-de-teste-123")
            cabecalhos["Authorization"] = "Basic " + base64.b64encode(cred.encode()).decode()
        if csrf:
            cabecalhos["X-Monitor"] = "1"
        dados = None
        if corpo is not None:
            dados = corpo if isinstance(corpo, bytes) else json.dumps(corpo).encode()
            cabecalhos["Content-Type"] = tipo
        r = urllib.request.Request(self.base + caminho, data=dados, method=metodo, headers=cabecalhos)
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)

    def test_ip_do_cliente_atras_de_proxy(self):
        f = self.api.ip_do_cliente
        self.assertEqual(f("127.0.0.1", "6.6.6.6, 100.64.0.9", ["127.0.0.1"]), "100.64.0.9")
        self.assertEqual(f("127.0.0.1", "100.64.0.9", []), "127.0.0.1")            # nao configurado
        self.assertEqual(f("192.168.1.9", "1.2.3.4", ["127.0.0.1"]), "192.168.1.9")  # cabecalho forjado
        self.assertEqual(f("127.0.0.1", "lixo", ["127.0.0.1"]), "127.0.0.1")

    def test_bloqueio_por_cliente_atras_de_proxy(self):
        def tentar(cliente, senha):
            cred = base64.b64encode(("admin:" + senha).encode()).decode()
            r = urllib.request.Request(self.base + "/api/config", headers={
                "Authorization": "Basic " + cred, "X-Forwarded-For": cliente})
            try:
                with urllib.request.urlopen(r, timeout=10) as resp:
                    return resp.status
            except urllib.error.HTTPError as e:
                e.close()
                return e.code
        with mock.patch.object(self.api.CFG, "proxy_confiavel", ["127.0.0.1"]), \
                mock.patch.object(self.api, "CONTROLE_LOGIN", self.api.ControleLogin()):
            for _ in range(10):
                self.assertEqual(tentar("100.64.0.1", "errada"), 401)
            self.assertEqual(tentar("100.64.0.1", "senha-de-teste-123"), 429)
            self.assertEqual(tentar("100.64.0.2", "senha-de-teste-123"), 200)

    def test_senha_de_exemplo_recusada(self):
        self.assertIsNotNone(self.api.erro_senha(""))
        self.assertIsNotNone(self.api.erro_senha("curta"))
        self.assertIsNotNone(self.api.erro_senha("troque-por-uma-senha-forte"))
        self.assertIsNone(self.api.erro_senha("senha-de-teste-123"))

    def test_limite_de_conexoes_e_timeout(self):
        with mock.patch.object(self.api.Servidor, "MAX_CONEXOES", 2), \
                mock.patch.object(self.api.Manipulador, "timeout", 1):
            servidor = self.api.Servidor(("127.0.0.1", 0), self.api.Manipulador)
            threading.Thread(target=servidor.serve_forever, daemon=True).start()
            endereco = servidor.server_address
            paradas = [socket.create_connection(endereco, timeout=5) for _ in range(2)]
            try:
                time.sleep(0.2)
                with socket.create_connection(endereco, timeout=0.6) as extra:
                    self.assertEqual(extra.recv(1), b"")          # recusada na hora
                for s in paradas:
                    self.assertEqual(s.recv(1), b"")              # encerradas pelo timeout
                time.sleep(0.2)
                with socket.create_connection(endereco, timeout=5) as nova:   # vagas devolvidas
                    nova.sendall(b"GET / HTTP/1.0\r\n\r\n")
                    self.assertIn(b"401", nova.recv(100))
            finally:
                for s in paradas:
                    s.close()
                servidor.shutdown()
                servidor.server_close()

    def _limpar_ajustes(self):
        if os.path.exists(self.api.CFG.caminho_ajustes):
            os.remove(self.api.CFG.caminho_ajustes)
        self.api.CFG.recarregar()

    def test_configuracoes_pelo_painel(self):
        self.addCleanup(self._limpar_ajustes)
        rota = "/api/configuracoes"
        self.assertEqual(self.req("GET", rota, auth=False)[0], 401)
        self.assertEqual(self.req("PUT", rota, {"valores": {"INTERVALO": "30"}}, csrf=False)[0], 403)
        codigo, corpo, _ = self.req("GET", rota)
        self.assertEqual(codigo, 200)
        self.assertNotIn(b"senha-de-teste-123", corpo)
        self.assertNotIn(b"cam123", corpo)
        opcoes = json.loads(corpo)["opcoes"]   # redes e unidades deste computador, para marcar
        self.assertIsInstance(opcoes["REDES"], list)
        self.assertIsInstance(opcoes["PARTICOES"], list)
        codigo, corpo, _ = self.req("PUT", rota, {"valores": {"INTERVALO": "30", "MAPA_TILE_URL":
                                                              "https://mapas.exemplo.com/{z}/{x}/{y}.png"}})
        self.assertEqual((codigo, json.loads(corpo)["reiniciar"]), (200, False))
        self.assertEqual(self.api.CFG.intervalo, 30)
        self.assertIn("mapas.exemplo.com", self.req("GET", "/")[2]["Content-Security-Policy"])
        # um campo invalido: nada e salvo
        self.assertEqual(self.req("PUT", rota, {"valores": {"INTERVALO": "50", "REDES": "x"}})[0], 400)
        self.assertEqual(self.api.CFG.intervalo, 30)
        ocupada = self.camera.server_address[1]
        self.assertEqual(self.req("PUT", rota, {"valores": {"PORTA": str(ocupada)}})[0], 400)
        self.assertEqual(self.req("PUT", rota, {"valores": {"HOST_BIND": "203.0.113.7"}})[0], 400)

    def test_trocar_senha_pelo_painel(self):
        self.addCleanup(self._limpar_ajustes)
        rota, nova = "/api/configuracoes", {"DASH_PASS": "outra-senha-456"}
        self.assertEqual(self.req("PUT", rota, {"valores": nova})[0], 403)
        self.assertEqual(self.req("PUT", rota, {"valores": nova, "senha_atual": "errada"})[0], 403)
        self.assertEqual(self.req("PUT", rota, {"valores": {"DASH_PASS": "curta"},
                                                "senha_atual": "senha-de-teste-123"})[0], 400)
        self.assertEqual(self.req("PUT", rota, {"valores": nova, "senha_atual": "senha-de-teste-123"})[0], 200)
        self.assertEqual(self.req("GET", rota)[0], 401)
        self.assertEqual(self.req("GET", rota, senha="outra-senha-456")[0], 200)

    def test_arquivos_estaticos(self):
        for caminho, tipo in (("/", "text/html"), ("/app.js", "application/javascript"),
                              ("/vendor/leaflet/leaflet.css", "text/css")):
            codigo, _, cabecalhos = self.req("GET", caminho)
            self.assertEqual((codigo, cabecalhos["Content-Type"]), (200, tipo + "; charset=utf-8"))
        for caminho in ("/api.py", "/api.PY", "/../monitor/config.py", "/%2e%2e/README.md", "/..%5cREADME.md",
                        "/C:/Windows/win.ini", "/C:api.py", "/api.py::$DATA", "/vendor/../api.py", "/.env", "/vendor"):
            self.assertEqual(self.req("GET", caminho)[0], 404, caminho)

    def test_agente_sinal_de_vida(self):
        self.assertEqual(self.req("GET", "/api/agente", auth=False)[0], 401)
        conn = db.conectar(self.api.CFG.caminho_banco)
        db.registrar_varredura(conn, 60, 5)
        conn.close()
        codigo, corpo, _ = self.req("GET", "/api/agente")
        self.assertEqual(codigo, 200)
        self.assertTrue(json.loads(corpo)["ativo"])

    def j(self, *a, **k):
        codigo, corpo, _ = self.req(*a, **k)
        return codigo, json.loads(corpo or b"{}")

    def test_exige_autenticacao(self):
        codigo, _, cab = self.req("GET", "/api/dispositivos", auth=False)
        self.assertEqual(codigo, 401)
        self.assertIn("Basic", cab.get("WWW-Authenticate", ""))
        self.assertEqual(self.req("GET", "/", auth=False)[0], 401)

    def test_paginas_e_cabecalhos_de_seguranca(self):
        codigo, corpo, cab = self.req("GET", "/")
        self.assertEqual(codigo, 200)
        self.assertIn(b"Monitor de Rede", corpo)
        self.assertIn("default-src 'self'", cab["Content-Security-Policy"])
        self.assertNotIn("Access-Control-Allow-Origin", cab)
        self.assertEqual(self.req("GET", "/api.py")[0], 404)
        self.assertEqual(self.req("GET", "/../monitor/config.py")[0], 404)
        _, js, _ = self.req("GET", "/app.js")
        self.assertNotIn(b"senha-de-teste", js)

    def test_crud_dispositivo_e_validacao(self):
        self.assertEqual(self.req("POST", "/api/dispositivos", {"ip": "10.9.9.9"}, csrf=False)[0], 403)
        self.assertEqual(self.j("POST", "/api/dispositivos", {"ip": "999.1.1.1"})[0], 400)
        self.assertEqual(self.j("POST", "/api/dispositivos", {"ip": "10.9.9.9", "mac": "zz"})[0], 400)
        codigo, r = self.j("POST", "/api/dispositivos", {"ip": "10.9.9.9", "nome": "<script>x</script>",
                                                          "tipo": "camera", "portas": "554,80",
                                                          "camera_senha": "s3gredo"})
        self.assertEqual(codigo, 201, r)
        self.assertEqual(self.j("POST", "/api/dispositivos", {"ip": "10.9.9.9"})[0], 409)
        codigo, d = self.j("GET", "/api/dispositivos/10.9.9.9")
        self.assertEqual((d["nome"], d["tipo"], d["portas"], d["tem_senha_camera"]),
                         ("<script>x</script>", "camera", "554,80", 1))
        self.assertNotIn("camera_senha", d)
        self.assertEqual(self.j("PUT", "/api/dispositivos/10.9.9.9", {"tipo": "torradeira"})[0], 400)
        self.assertEqual(self.j("PUT", "/api/dispositivos/10.9.9.9", {"limite_latencia": "500"})[0], 200)
        self.assertEqual(self.j("GET", "/api/dispositivos/10.9.9.9")[1]["limite_latencia"], 500.0)
        self.assertEqual(self.j("DELETE", "/api/dispositivos/10.9.9.9")[0], 200)
        self.assertEqual(self.j("GET", "/api/dispositivos/10.9.9.9")[0], 404)

    def test_parametros_invalidos(self):
        self.assertEqual(self.j("GET", "/api/latencia?ip=1.2.3&horas=1")[0], 400)
        self.assertEqual(self.j("GET", "/api/latencia?ip=1.2.3.4&horas=999")[0], 400)
        self.assertEqual(self.j("GET", "/api/eventos?limite=abc")[0], 400)
        self.assertEqual(self.j("GET", "/api/export/eventos?limite=abc")[0], 400)
        self.assertEqual(self.j("GET", "/api/export/xyz")[0], 400)

    def test_exportacao(self):
        codigo, corpo, cab = self.req("GET", "/api/export/dispositivos?formato=csv")
        self.assertEqual(codigo, 200)
        self.assertIn("attachment", cab["Content-Disposition"])
        self.assertTrue(corpo.decode().startswith("ip,mac,nome"))
        self.assertNotIn(b"camera_senha", corpo)
        codigo, dados = self.j("GET", "/api/export/eventos?formato=json&limite=5")
        self.assertEqual(codigo, 200)
        self.assertIsInstance(dados, list)

    def test_mapa_upload_pontos_e_exclusao(self):
        self.assertEqual(self.j("POST", "/api/mapas?nome=Teste", b"nao e imagem", tipo="image/png")[0], 400)
        codigo, r = self.j("POST", "/api/mapas?nome=T%C3%A9rreo", PNG_1PX, tipo="image/png")
        self.assertEqual(codigo, 201, r)
        mapa_id = r["id"]
        codigo, img, cab = self.req("GET", "/api/mapas/%d/imagem" % mapa_id)
        self.assertEqual((codigo, img, cab["Content-Type"]), (200, PNG_1PX, "image/png"))
        self.assertEqual(self.j("PUT", "/api/pontos/127.0.0.1", {"mapa_id": mapa_id, "x": 150, "y": 1})[0], 400)
        self.assertEqual(self.j("PUT", "/api/pontos/127.0.0.1", {"mapa_id": mapa_id, "x": 25.5, "y": 70})[0], 200)
        mapas = self.j("GET", "/api/mapas")[1]
        self.assertEqual(mapas[0]["nome"], "Térreo")
        self.assertEqual(mapas[0]["tipo"], "planta")
        self.assertEqual(mapas[0]["pontos"], [{"ip": "127.0.0.1", "mapa_id": mapa_id, "x": 25.5, "y": 70.0,
                                               "lat": None, "lng": None}])
        self.assertEqual(self.j("PUT", "/api/mapas/%d" % mapa_id, {"nome": "Bloco A"})[0], 200)
        self.assertEqual(self.j("DELETE", "/api/mapas/%d" % mapa_id)[0], 200)
        self.assertEqual(self.j("GET", "/api/mapas")[1], [])
        self.assertEqual(os.listdir(os.path.join(self.pasta, "dados", "mapas")), [])

    def test_mapa_osm_pontos_e_exportacao_kml(self):
        ip = "10.8.8.8"
        nome = 'Câm <Portão> & "Saída"'
        self.assertEqual(self.j("POST", "/api/dispositivos", {"ip": ip, "nome": nome, "tipo": "camera"})[0], 201)
        criados = []
        try:
            base = {"tipo": "osm", "nome": "Reserva do Paiva", "centro_lat": -8.2861218,
                    "centro_lng": -34.9487207, "zoom": 16, "endereco": "Cabo de Santo Agostinho - PE"}
            for errado in ({"centro_lat": 91}, {"centro_lat": -90.5}, {"centro_lng": -181}, {"centro_lng": 180.1},
                           {"centro_lat": "abc"}, {"centro_lat": True}, {"zoom": 0}, {"zoom": 20},
                           {"nome": "x" * 61}, {"endereco": "x" * 201}, {"tipo": "planta"}):
                self.assertEqual(self.j("POST", "/api/mapas", dict(base, **errado))[0], 400, errado)
            self.assertEqual(self.j("POST", "/api/mapas", {"tipo": "osm", "nome": "Sem centro"})[0], 400)
            codigo, r = self.j("POST", "/api/mapas", base)
            self.assertEqual(codigo, 201, r)
            geo_id = r["id"]
            criados.append(geo_id)
            codigo, r = self.j("POST", "/api/mapas?nome=Terreo", PNG_1PX, tipo="image/png")
            self.assertEqual(codigo, 201, r)
            planta_id = r["id"]
            criados.append(planta_id)
            self.assertEqual(self.req("GET", "/api/mapas/%d/imagem" % geo_id)[0], 404)

            # Pontos: osm exige lat/lng validos; planta continua com x/y; mesmo IP nos dois
            url = "/api/pontos/" + ip
            self.assertEqual(self.j("PUT", url, {"mapa_id": geo_id, "x": 10, "y": 10})[0], 400)
            self.assertEqual(self.j("PUT", url, {"mapa_id": geo_id, "lat": -91, "lng": 0})[0], 400)
            self.assertEqual(self.j("PUT", url, {"mapa_id": geo_id, "lat": 0, "lng": 181})[0], 400)
            self.assertEqual(self.j("PUT", url, {"mapa_id": geo_id, "lat": "x", "lng": 0})[0], 400)
            self.assertEqual(self.j("PUT", url, {"mapa_id": geo_id, "lat": -8.2855, "lng": -34.9481})[0], 200)
            self.assertEqual(self.j("PUT", url, {"mapa_id": planta_id, "x": 40, "y": 60})[0], 200)
            self.assertEqual(self.j("PUT", url, {"mapa_id": planta_id, "lat": 1, "lng": 1})[0], 400)
            mapas = {m["id"]: m for m in self.j("GET", "/api/mapas")[1]}
            g = mapas[geo_id]
            self.assertEqual((g["tipo"], g["nome"], g["centro_lat"], g["centro_lng"], g["zoom"], g["arquivo"], g["endereco"]),
                             ("osm", "Reserva do Paiva", -8.2861218, -34.9487207, 16, "", "Cabo de Santo Agostinho - PE"))
            self.assertEqual(g["pontos"], [{"ip": ip, "mapa_id": geo_id, "x": None, "y": None,
                                            "lat": -8.2855, "lng": -34.9481}])
            self.assertEqual(mapas[planta_id]["tipo"], "planta")
            self.assertEqual(mapas[planta_id]["pontos"], [{"ip": ip, "mapa_id": planta_id, "x": 40.0, "y": 60.0,
                                                           "lat": None, "lng": None}])

            # "Salvar esta visao como padrao": centro/zoom so no mapa geografico
            visao = {"centro_lat": -8.29, "centro_lng": -34.95, "zoom": 18}
            self.assertEqual(self.j("PUT", "/api/mapas/%d" % geo_id, visao)[0], 200)
            self.assertEqual(self.j("PUT", "/api/mapas/%d" % geo_id, {"zoom": 20})[0], 400)  # > MAPA_ZOOM_MAX
            self.assertEqual(self.j("PUT", "/api/mapas/%d" % geo_id, {"centro_lat": 95})[0], 400)
            self.assertEqual(self.j("PUT", "/api/mapas/%d" % planta_id, {"zoom": 10})[0], 400)
            g = {m["id"]: m for m in self.j("GET", "/api/mapas")[1]}[geo_id]
            self.assertEqual((g["centro_lat"], g["centro_lng"], g["zoom"]), (-8.29, -34.95, 18))

            # KML para o Google Earth (XML valido, texto escapado, longitude primeiro)
            codigo, corpo, cab = self.req("GET", "/api/export/pontos?formato=kml&mapa_id=%d" % geo_id)
            self.assertEqual(codigo, 200, corpo[:200])
            self.assertTrue(cab["Content-Type"].startswith("application/vnd.google-earth.kml+xml"))
            self.assertIn("attachment", cab["Content-Disposition"])
            self.assertIn("&lt;Portão&gt; &amp; &quot;Saída&quot;".encode("utf-8"), corpo)
            self.assertNotIn("<Portão>".encode("utf-8"), corpo)
            ns = {"k": "http://www.opengis.net/kml/2.2"}
            marcas = ET.fromstring(corpo).findall(".//k:Placemark", ns)
            self.assertEqual(len(marcas), 1)
            self.assertEqual(marcas[0].find("k:name", ns).text, nome)
            self.assertIn(ip, marcas[0].find("k:description", ns).text)
            self.assertEqual(marcas[0].find("k:Point/k:coordinates", ns).text, "-34.9481000,-8.2855000,0")
            codigo, dados = self.j("GET", "/api/export/pontos?formato=json")
            self.assertEqual([(p["ip"], p["nome"], p["lat"], p["lng"]) for p in dados], [(ip, nome, -8.2855, -34.9481)])
            codigo, corpo, _ = self.req("GET", "/api/export/pontos?formato=csv&mapa_id=%d" % geo_id)
            self.assertTrue(corpo.decode("utf-8").startswith("mapa_id,mapa,ip,nome,tipo,status,lat,lng"))
            self.assertEqual(self.j("GET", "/api/export/pontos?formato=kml&mapa_id=%d" % planta_id)[0], 400)
            self.assertEqual(self.j("GET", "/api/export/pontos?formato=xls")[0], 400)
            self.assertEqual(self.j("GET", "/api/export/pontos?mapa_id=99999")[0], 404)

            # DELETE com mapa_id: so daquele mapa
            self.assertEqual(self.j("DELETE", "%s?mapa_id=%d" % (url, geo_id))[0], 200)
            mapas = {m["id"]: m for m in self.j("GET", "/api/mapas")[1]}
            self.assertEqual((len(mapas[geo_id]["pontos"]), len(mapas[planta_id]["pontos"])), (0, 1))
            # sem mapa_id: de todos (compativel com a versao anterior)
            self.assertEqual(self.j("PUT", url, {"mapa_id": geo_id, "lat": 1, "lng": 1})[0], 200)
            self.assertEqual(self.j("DELETE", url)[0], 200)
            mapas = {m["id"]: m for m in self.j("GET", "/api/mapas")[1]}
            self.assertEqual((mapas[geo_id]["pontos"], mapas[planta_id]["pontos"]), ([], []))
        finally:
            for mapa_id in criados:
                self.j("DELETE", "/api/mapas/%d" % mapa_id)
            self.j("DELETE", "/api/dispositivos/" + ip)
        self.assertEqual(self.j("GET", "/api/mapas")[1], [])

    def test_geocodificacao_user_agent_formato_e_cache(self):
        antes = len(NominatimFalso.pedidos)
        codigo, r = self.j("GET", "/api/geocodificar?q=Reserva%20do%20Paiva")
        self.assertEqual(codigo, 200, r)
        self.assertEqual(r, [{"nome": "Reserva do Paiva, Cabo de Santo Agostinho, PE, Brasil",
                              "lat": -8.2861218, "lng": -34.9487207, "tipo": "suburb"}])
        self.assertEqual(len(NominatimFalso.pedidos), antes + 1)
        _, parametros, agente = NominatimFalso.pedidos[-1]
        self.assertTrue(agente.startswith("MonitorRede/"), agente)
        self.assertNotIn("Python-urllib", agente)
        self.assertEqual((parametros["q"], parametros["format"], parametros["limit"], parametros["accept-language"]),
                         ("reserva do paiva", "jsonv2", "5", "pt-BR"))
        # Mesma consulta com outra caixa/espacos: vem do cache, nao chega ao servidor
        codigo, r2 = self.j("GET", "/api/geocodificar?q=%20%20RESERVA%20do%20%20%20paiva%20")
        self.assertEqual((codigo, r2), (200, r))
        self.assertEqual(len(NominatimFalso.pedidos), antes + 1)
        self.assertEqual(self.j("GET", "/api/geocodificar?q=ab")[0], 400)
        self.assertEqual(self.j("GET", "/api/geocodificar?q=" + "x" * 201)[0], 400)
        self.assertEqual(self.req("GET", "/api/geocodificar?q=Reserva", auth=False)[0], 401)

    def test_geocodificacao_no_maximo_1_por_segundo(self):
        antes = len(NominatimFalso.pedidos)
        inicio = time.monotonic()
        self.assertEqual(self.j("GET", "/api/geocodificar?q=rua%20um%20recife")[0], 200)
        self.assertEqual(self.j("GET", "/api/geocodificar?q=rua%20dois%20recife")[0], 200)
        self.assertGreaterEqual(time.monotonic() - inicio, 1.0)
        # Trava global: duas consultas ao mesmo tempo (threads diferentes) tambem saem espacadas
        threads = [threading.Thread(target=self.j, args=("GET", "/api/geocodificar?q=rua%%20%s%%20olinda" % n))
                   for n in ("tres", "quatro")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        instantes = [p[0] for p in NominatimFalso.pedidos[antes:]]
        self.assertEqual(len(instantes), 4)
        for anterior, seguinte in zip(instantes, instantes[1:]):
            self.assertGreaterEqual(seguinte - anterior, 1.0)

    def test_geocodificacao_desativada(self):
        antes = len(NominatimFalso.pedidos)
        self.api.CFG.nominatim_ativo = False
        try:
            codigo, r = self.j("GET", "/api/geocodificar?q=qualquer%20lugar")
            config = self.j("GET", "/api/config")[1]
        finally:
            self.api.CFG.nominatim_ativo = True
        self.assertEqual(codigo, 503)
        self.assertIn("NOMINATIM_ATIVO=0", r["erro"])
        self.assertFalse(config["nominatim_ativo"])
        self.assertEqual(len(NominatimFalso.pedidos), antes)

    def test_cabecalhos_e_leaflet_local(self):
        codigo, html, cab = self.req("GET", "/")
        self.assertEqual(cab["Referrer-Policy"], "strict-origin-when-cross-origin")
        csp = cab["Content-Security-Policy"]
        img_src = [d.strip() for d in csp.split(";") if d.strip().startswith("img-src")][0]
        self.assertIn("https://tile.openstreetmap.org", img_src)
        self.assertIn("script-src 'self';", csp)
        self.assertIn("style-src 'self' 'unsafe-inline'", csp)
        self.assertIn(b"/vendor/leaflet/leaflet.js", html)
        self.assertNotIn(b"unpkg", html)
        codigo, js, _ = self.req("GET", "/vendor/leaflet/leaflet.js")
        self.assertEqual(codigo, 200)
        self.assertIn(b"Leaflet 1.9.4", js[:200])
        self.assertEqual(self.req("GET", "/vendor/leaflet/images/layers.png")[0], 200)
        config = self.j("GET", "/api/config")[1]
        self.assertEqual((config["mapa_zoom_max"], config["mapa_centro_padrao"], config["nominatim_ativo"]),
                         (19, None, True))
        self.assertIn("OpenStreetMap", config["mapa_tile_atribuicao"])
        self.assertNotIn("nominatim_url", config)

    def test_snapshot_digest_hikvision(self):
        codigo, corpo, cab = self.req("GET", "/api/camera/127.0.0.1/snapshot")
        self.assertEqual(codigo, 200, corpo[:200])
        self.assertEqual(cab["Content-Type"], "image/jpeg")
        self.assertEqual(corpo, JPEG_FAKE)
        # cache de 1 s: segunda chamada nao vai a camera
        antes = CameraFalsa.chamadas
        self.req("GET", "/api/camera/127.0.0.1/snapshot")
        self.assertEqual(CameraFalsa.chamadas, antes)

    def test_snapshot_senha_errada_por_dispositivo(self):
        self.j("POST", "/api/dispositivos", {"ip": "127.0.0.2", "tipo": "camera",
                                             "camera_usuario": "visor", "camera_senha": "errada",
                                             "snapshot_url": self.api.CFG.snapshot_url_padrao.replace("{ip}", "127.0.0.1")})
        codigo, r = self.j("GET", "/api/camera/127.0.0.2/snapshot")
        self.assertEqual(codigo, 502)
        self.assertIn("401", r["erro"])
        self.assertEqual(self.j("GET", "/api/camera/10.1.1.1/snapshot")[0], 404)

    def test_bloqueio_forca_bruta(self):
        controle = self.api.ControleLogin()
        for _ in range(controle.MAX_FALHAS - 1):
            self.assertFalse(controle.falhou("1.2.3.4"))
        self.assertTrue(controle.falhou("1.2.3.4"))
        self.assertTrue(controle.bloqueado("1.2.3.4"))
        self.assertFalse(controle.bloqueado("5.6.7.8"))

    def test_metricas_e_config(self):
        codigo, m = self.j("GET", "/api/metricas")
        self.assertEqual(codigo, 200)
        self.assertIn("cpu", m)
        self.assertEqual(self.j("GET", "/api/config")[1]["limite_latencia"], 200.0)


if __name__ == "__main__":
    unittest.main()
