# 🌐 Monitor de Rede

Monitoramento de rede local em **Python puro** (somente biblioteca padrão), para Debian.
Varre uma ou várias redes a cada 60 s (ping paralelo + teste de portas TCP + tabela ARP),
guarda tudo em **SQLite**, avisa pelo **Telegram** e mostra um **dashboard web** com
métricas do servidor, saúde dos discos (S.M.A.R.T.), histórico de latência e **mapas** com
câmeras e equipamentos — a **planta** do local (imagem) ou um **mapa geográfico** (OpenStreetMap).
Clique numa câmera e veja o snapshot ao vivo.

---

## 📐 Arquitetura

```
             Redes monitoradas (REDES=192.168.1.0/24,10.0.0.0/24,...)
                                   │ ping + TCP (portas) + ip neigh
                                   ▼
┌───────────────────────────────────────────────────────────────────────┐
│ agente_rede.py  (systemd, root por causa do smartctl)                 │
│  • ThreadPoolExecutor: ping em paralelo; TCP se o ping falhar         │
│  • Histerese: SAIU só após N falhas; INSTABILIDADE após N leituras    │
│  • Thread S.M.A.R.T. (conexão própria)  • Limpeza horária do banco    │
│  • Fila do Telegram no SQLite: reenvia quando a internet volta        │
└──────────────────────────────┬────────────────────────────────────────┘
                               │ SQLite em modo WAL (rede_monitor.db)
            ┌──────────────────┼──────────────────────┐
            ▼                  ▼                      ▼
     rede_cli.py         exportar.py        dashboard/api.py (usuário "monitor")
     (consulta)          (CSV/JSON)         Basic Auth + anti força bruta
                                            JSON API + estáticos + proxy de snapshot
                                                      │
                                                      ▼  navegador (LAN ou VPN)
                                            dashboard/index.html + app.js
                                            mapa · dispositivos · discos · latência · eventos

monitor/  ← pacote comum: config.py (configuração única), db.py (schema, migrações,
            consultas), exportacao.py (CSV/JSON/KML), geo.py (OSM/Nominatim), constantes.py
```

## 🗂️ Estrutura

```
monitor-rede/
├── agente_rede.py           # coleta (ping/TCP/ARP, S.M.A.R.T., eventos, Telegram)
├── rede_cli.py              # consulta pelo terminal
├── exportar.py              # exportação CSV/JSON
├── monitor/                 # código compartilhado
│   ├── config.py            #   leitura de .env / config.json / CLI
│   ├── db.py                #   schema, migrações, consultas, limpeza
│   ├── exportacao.py        #   geração de CSV/JSON/KML
│   ├── geo.py               #   link do Google Maps, CSP dos tiles, cliente Nominatim
│   └── constantes.py
├── dashboard/
│   ├── api.py               # API + servidor web
│   ├── index.html · app.js · style.css
│   └── vendor/leaflet/      # Leaflet 1.9.4 (npm), servido localmente — sem CDN
├── tests/test_monitor.py    # testes automatizados
├── agente_rede.service      # systemd
├── dashboard_api.service    # systemd
├── .env.example             # modelo de configuração
└── .gitignore
(gerados em produção: .env, rede_monitor.db*, dados/mapas/)
```

---

## 🚀 Instalação nova

```bash
sudo apt install python3 iputils-ping iproute2 smartmontools
sudo mkdir -p /opt/monitor-rede && sudo cp -r ./* ./.env.example ./.gitignore /opt/monitor-rede/
cd /opt/monitor-rede

# Usuário de sistema para a API (sem login, sem home)
sudo useradd --system --no-create-home --shell /usr/sbin/nologin monitor

# Configuração
sudo cp .env.example .env
sudo nano .env            # DASH_PASS (obrigatória), REDES, GATEWAY, BOT_TOKEN, CAMERA_USER...

# Permissões: código do root, dados graváveis pelo grupo "monitor"
sudo chown -R root:monitor /opt/monitor-rede
sudo chmod 2770 /opt/monitor-rede            # setgid: arquivos novos herdam o grupo
sudo chmod 640 /opt/monitor-rede/.env

# Serviços
sudo cp agente_rede.service dashboard_api.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now agente_rede dashboard_api
```

Acesse `http://IP-DO-SERVIDOR:8081` e entre com `DASH_USER` / `DASH_PASS`.

## 🔄 Atualizando a versão anterior

O banco atual é **migrado automaticamente** (colunas novas, tabelas do mapa, modo WAL,
renomeação `atribuidos_criticos → atributos_criticos`). Nada é apagado.

Na versão 2.1 (mapa geográfico) a migração também: marca os mapas existentes como
`tipo='planta'`, troca a chave de `mapa_pontos` de `ip` para `(ip, mapa_id)` — a mesma câmera
pode ficar na planta **e** no mapa geográfico — copiando os pontos numa transação, e cria a
tabela `cache_geocodificacao`. Rodar de novo não altera nada. Copie também a pasta
`dashboard/vendor/` e libere saída HTTPS do servidor para `nominatim.openstreetmap.org`
(só a busca de endereço passa pelo servidor; os tiles vão direto do navegador ao OSM).

```bash
sudo systemctl stop agente_rede dashboard_api
sudo cp /opt/monitor-rede/rede_monitor.db ~/rede_monitor.db.backup   # backup antes!

# Copie os arquivos novos por cima (mantenha .env e rede_monitor.db)
sudo cp -r agente_rede.py rede_cli.py exportar.py monitor dashboard tests \
           .env.example .gitignore requirements.txt README.md *.service /opt/monitor-rede/
sudo rm -rf /opt/monitor-rede/dashboard/style.css.bak /opt/monitor-rede/__pycache__ \
            /opt/monitor-rede/dashboard/__pycache__

# Acrescente ao .env (veja .env.example):  DASH_PASS, REDES, CAMERA_USER/CAMERA_PASS,
# FALHAS_PARA_OFFLINE, LEITURAS_INSTABILIDADE, PARTICOES
sudo nano /opt/monitor-rede/.env

# Usuário, permissões e serviços novos (passos da instalação acima)
sudo useradd --system --no-create-home --shell /usr/sbin/nologin monitor
sudo chown -R root:monitor /opt/monitor-rede && sudo chmod 2770 /opt/monitor-rede
sudo chmod 660 /opt/monitor-rede/rede_monitor.db* && sudo chmod 640 /opt/monitor-rede/.env
sudo cp /opt/monitor-rede/*.service /etc/systemd/system/ && sudo systemctl daemon-reload
sudo systemctl start agente_rede dashboard_api
sudo journalctl -u dashboard_api -n 20      # confira se subiu
```

> ⚠️ **Revogue o token antigo do Telegram** no @BotFather (`/revoke`) — ele estava escrito
> no código da versão anterior. Coloque o novo token **só** no `.env`.

---

## ⚙️ Configuração

Precedência: **argumento CLI > `.env` / ambiente > `config.json` > padrão**.
Todos os scripts leem a mesma configuração (`monitor/config.py`). Lista completa em `.env.example`.

| Variável | Padrão | Descrição |
|----------|--------|-----------|
| `DASH_USER` / `DASH_PASS` | `admin` / — | Login do dashboard. **`DASH_PASS` é obrigatória** (mín. 8 caracteres; a senha de exemplo é recusada) |
| `HOST_BIND` / `PORTA` | `0.0.0.0` / `8081` | Interface e porta da API |
| `PROXY_CONFIAVEL` | — | IP do proxy reverso cujo `X-Forwarded-For` é aceito (ex.: `127.0.0.1` com `tailscale serve`) |
| `REDES` | `192.168.1.0/24` | Uma ou mais redes, separadas por vírgula (máx. 4096 IPs) |
| `GATEWAY` / `SERVIDOR` | `192.168.1.1` / `.3` | Gateway (eventos `GATEWAY_*`) e IP do servidor |
| `INTERNET_ALVOS` | `1.1.1.1,8.8.8.8` | Alvos externos testados a cada varredura (eventos `INTERNET_*`); `0` desliga |
| `INTERVALO` / `MAX_WORKERS` | `60` / `50` | Segundos entre varreduras / threads de ping |
| `SEGUIR_MAC` | `1` | Quando um aparelho troca de IP (DHCP), o cadastro segue o MAC; `0` desliga |
| `LIMITE_LATENCIA` | `200` | ms (cada dispositivo pode ter o seu limite) |
| `FALHAS_PARA_OFFLINE` | `3` | Varreduras seguidas sem resposta antes de marcar offline e avisar |
| `LEITURAS_INSTABILIDADE` | `3` | Leituras seguidas acima do limite antes de avisar |
| `BOT_TOKEN` / `CHAT_ID` | — | Telegram (opcional). `TELEGRAM_ATIVO=0` desliga |
| `CAMERA_USER` / `CAMERA_PASS` | — | Login padrão das câmeras para o snapshot |
| `SNAPSHOT_URL_PADRAO` | Hikvision ISAPI | `{ip}` é trocado pelo IP da câmera |
| `MAPA_TILE_URL` | `https://tile.openstreetmap.org/{z}/{x}/{y}.png` | Servidor de tiles do mapa geográfico (o host entra no CSP automaticamente) |
| `MAPA_TILE_ATRIBUICAO` | `© OpenStreetMap contributors` | Crédito exibido no mapa (obrigatório; HTML) |
| `MAPA_ZOOM_MAX` | `19` | Zoom máximo (1–22) |
| `MAPA_CENTRO_PADRAO` | — | `lat,lng` (ou link do Google Maps) onde o modal "Novo mapa geográfico" abre |
| `NOMINATIM_ATIVO` / `NOMINATIM_URL` | `1` / nominatim.openstreetmap.org | Busca de endereço (`0` desliga; continua dando para colar link/coordenadas) |
| `NOMINATIM_CONTATO` | — | E-mail ou URL enviado no User-Agent (recomendado pela política do Nominatim) |
| `PARTICOES` | `/` | Partições no card de armazenamento |
| `RETENCAO_DIAS` / `_SMART_` / `_EVENTOS_` | `7` / `30` / `180` | Dias guardados de latência, S.M.A.R.T. e eventos |
| `DISPOSITIVOS_CONHECIDOS` | — | `IP=Nome,...` — não geram evento NOVO |

O `.env` antigo continua funcionando: `REDE=` vira `REDES`, e `PREFIXO`/`IP_INICIO`/`IP_FIM`
são convertidos automaticamente.

---

## 🗺️ Mapa e câmeras

1. **Mapa → Nova planta**: envie a planta do local (PNG/JPG/WEBP, até 15 MB). Pode ter várias
   (andares, blocos) — troque pelo seletor.
2. **Editar posições**: escolha um dispositivo na lista da direita e clique na planta onde ele
   fica. Arraste um ponto para mover; clique num ponto para tirá-lo do mapa. A posição é salva
   em % da imagem, então funciona igual no celular e no PC.
3. Cores: 🟢 online · 🟡 instável · 🔴 offline (pisca) · ⚪ bloqueado.
4. Fora do modo edição, **clique num ponto**: abre os detalhes. Se for câmera/NVR, mostra o
   **snapshot ao vivo** (atualiza a cada 1,5 s) e um link para a interface web da câmera.

### Configurando as câmeras Hikvision

- Crie em cada câmera (ou no NVR) um **usuário só de visualização** e ponha em `CAMERA_USER` /
  `CAMERA_PASS` no `.env`. Câmeras com outro login: edite o dispositivo e preencha usuário/senha.
- URL padrão: `http://{ip}/ISAPI/Streaming/channels/101/picture` (canal 1, stream principal;
  `102` = sub-stream, imagem menor e mais leve).
- **Pelo NVR**: se as câmeras estiverem numa rede isolada atrás do NVR, edite a câmera e use
  `http://IP-DO-NVR/ISAPI/Streaming/channels/301/picture` (canal 3 = `301`).
- Algumas versões de firmware exigem habilitar *ISAPI* / *autenticação Digest* em
  **Configuração → Rede → Avançado**.
- Em **Tipo**, marque `Câmera`; em **Portas TCP**, `554,80`: assim a câmera é considerada
  online mesmo se bloquear ping.
- A senha da câmera **nunca** sai do servidor: a API busca a imagem e repassa ao navegador.
  Por isso o snapshot funciona de qualquer lugar, enquanto o link "interface web" só funciona
  de dentro da rede ou pela VPN.

---

## 🌍 Mapa geográfico (OpenStreetMap)

Além das plantas em imagem, dá para criar mapas sobre o **OpenStreetMap** e posicionar câmeras
e equipamentos por latitude/longitude. Tudo fica salvo no SQLite junto com os pontos; as
plantas continuam funcionando como antes, e a mesma câmera pode estar nos dois.

1. **Mapa → ➕ Novo mapa → 🌍 Novo mapa geográfico**.
2. Encontre o local de um destes jeitos:
   - **Buscar endereço**: digite e clique em **Buscar** (ou Enter); clique num resultado.
   - **Colar link do Google Maps ou coordenadas**: no Google Maps, abra o local e copie o
     endereço da barra do navegador (ou clique com o botão direito no mapa e copie as
     coordenadas). O mapa centraliza na hora e, se o link tiver o nome do lugar, sugere o nome.
   - Arraste e dê zoom no mini-mapa: a **mira vermelha** marca o centro que será salvo.
3. Dê um nome (ex.: *Reserva do Paiva*) e **Salvar**.
4. **✏️ Editar posições**: escolha um dispositivo na lista e clique no mapa onde ele fica.
   Arraste um marcador para mover; clique num marcador para tirá-lo **deste** mapa.
   A lista mostra em quais mapas cada dispositivo já está.
5. Fora da edição, as cores são as mesmas da planta (🟢 online · 🟡 instável · 🔴 offline
   piscando · ⚪ bloqueado) e o clique numa câmera abre o snapshot ao vivo.
6. Botões do mapa geográfico: **🎯 Enquadrar pontos** (zoom para mostrar todos),
   **📌 Salvar esta visão como padrão** (o mapa passa a abrir com o centro/zoom atuais) e
   **⬇️ Exportar KML** (abre no Google Earth; também em `exportar.py pontos`).

**Formatos aceitos no campo "Colar link"** (mesma lógica no navegador e em `MAPA_CENTRO_PADRAO`):

| Exemplo | Usa |
|---------|-----|
| `https://www.google.com/maps/place/Reserva+do+Paiva/@-8.2861218,-34.9487207,3042m/data=...` | centro `@lat,lng` (e `3042m`/`17z` para o zoom) |
| `https://www.google.com/maps/@-8.2861218,-34.9487207,17z` | centro e zoom 17 |
| `https://www.google.com/maps/place/.../data=!3m1!4b1!...!3d-8.2861218!4d-34.9487207` | pino do lugar (`!3d…!4d…`) |
| `https://www.google.com/maps?q=-8.2861218,-34.9487207` · `...search/?api=1&query=-8.2861218%2C-34.9487207` | parâmetros `q`, `query`, `ll`, `center` |
| `-8.2861218, -34.9487207` · `-8.2861218,-34.9487207` · `(-8.2861218; -34.9487207)` | coordenadas puras (lat, lng) |
| `https://maps.app.goo.gl/...` | ❌ link curto não tem coordenadas: abra-o e copie o endereço completo |

**Regras de uso do OpenStreetMap que o sistema respeita**

- *Tiles* ([política](https://operations.osmfoundation.org/policies/tiles/)): só são baixados os
  tiles da área visível na tela (sem "baixar área", sem pré-carregar outros níveis de zoom);
  o crédito **© OpenStreetMap contributors** fica sempre visível; o navegador envia o
  `Referer` (só a origem, via `Referrer-Policy: strict-origin-when-cross-origin`). O OSM não
  oferece garantia nem SLA — para uso intenso, aponte `MAPA_TILE_URL` para um provedor
  comercial ou servidor próprio (e ajuste `MAPA_TILE_ATRIBUICAO`).
- *Nominatim* ([política](https://operations.osmfoundation.org/policies/nominatim/)): a busca
  passa pelo servidor (`/api/geocodificar`) com **User-Agent próprio**
  (`MonitorRede/<versão> (+NOMINATIM_CONTATO)`), **no máximo 1 requisição por segundo no
  servidor inteiro**, **sem autocompletar** (só ao clicar em Buscar) e com **cache de 30 dias**
  no SQLite. `NOMINATIM_ATIVO=0` desliga a busca.

> 🛰️ **O OpenStreetMap não tem imagem de satélite.** Para ver o terreno por satélite, use uma
> **planta**: no **Google Earth Pro** (gratuito), enquadre o local, *Arquivo → Salvar → Salvar
> imagem* e envie o arquivo em **Nova planta (imagem)** (respeite os termos de uso do Google
> para o uso da imagem). Dá para ter os dois: o mapa geográfico para a visão geral e a planta
> de satélite/arquitetônica para o detalhe.

---

## 🌍 Acesso de fora da empresa

**Não abra a porta 8081 no roteador.** Use uma VPN:

- **Tailscale** (mais simples): `curl -fsSL https://tailscale.com/install.sh | sh && sudo tailscale up`
  no servidor e o app no celular/notebook. Acesse `http://NOME-DO-SERVIDOR:8081`. Para HTTPS:
  `sudo tailscale serve --bg 8081` e use `HOST_BIND=127.0.0.1` e `PROXY_CONFIAVEL=127.0.0.1`.
  Com `--advertise-routes=192.168.1.0/24` o link "interface web" das câmeras também funciona remotamente.
- **WireGuard no MikroTik** (RouterOS 7): sem depender de terceiros.
- **Cloudflare Tunnel + Access**: acesso pelo navegador, sem instalar nada, exige domínio.

---

## 🔒 Segurança

- Nenhum segredo no código: token, senhas e logins vêm só do `.env` (`chmod 640`).
- Login HTTP Basic comparado em tempo constante; **10 erros em 5 min bloqueiam o IP por 10 min**.
- No máximo 64 conexões simultâneas; conexão parada por 30 s é encerrada.
- Escritas exigem o cabeçalho `X-Monitor: 1` (bloqueia CSRF); sem CORS aberto.
- Cabeçalhos `Content-Security-Policy`, `X-Frame-Options`, `nosniff`; todo texto exibido no
  dashboard é escapado (correção de XSS); erros internos não são enviados ao navegador.
- CSP: scripts só do próprio servidor (`script-src 'self'`; o Leaflet é servido de
  `dashboard/vendor/`, sem CDN); imagens só do próprio servidor e do host de `MAPA_TILE_URL`.
  `Referrer-Policy: strict-origin-when-cross-origin` (exigência da política de tiles do OSM:
  envia apenas a origem, nunca caminho ou parâmetros).
- Validação de IP, MAC, portas, tamanhos e tipos de imagem (só PNG/JPG/WEBP pelo conteúdo).
- API roda sem root (usuário `monitor`), ambos os serviços com endurecimento do systemd.
- Basic Auth não criptografa: fora da LAN, use sempre VPN ou HTTPS (Tailscale serve, proxy reverso).

---

## 📡 API

Todas as rotas exigem Basic Auth. POST/PUT/DELETE exigem também `X-Monitor: 1`.

| Método | Rota | Descrição |
|--------|------|-----------|
| GET | `/api/dispositivos` · `/api/dispositivos/<ip>` | Dispositivos (a senha da câmera nunca é devolvida) |
| POST | `/api/dispositivos` | Cria: `{"ip","nome","tipo","portas","snapshot_url",...}` |
| PUT / DELETE | `/api/dispositivos/<ip>` | Edita (`nome, mac, tipo, portas, limite_latencia, silenciado, bloqueado, manual, snapshot_url, camera_usuario, camera_senha`) / remove |
| GET | `/api/eventos?limite=50` | Últimos eventos (máx. 1000) |
| GET | `/api/agente` | Sinal de vida do agente: `ativo`, `ultima_varredura`, `segundos` |
| GET | `/api/metricas` · `/api/discos` · `/api/config` | Servidor, S.M.A.R.T., parâmetros |
| GET | `/api/latencia?ip=<ip>&horas=<1-168>` | Série de latência + estatísticas |
| GET | `/api/export/<dispositivos\|eventos\|discos\|latencia>?formato=csv\|json&limite=&ip=&horas=` | Exportação |
| GET | `/api/mapas` | Mapas (`tipo`: `planta` ou `osm`, `centro_lat`, `centro_lng`, `zoom`, `endereco`) com os pontos (`ip, mapa_id, x, y, lat, lng`) |
| POST | `/api/mapas?nome=X` (corpo = imagem) | Envia planta (`tipo='planta'`) |
| POST | `/api/mapas` (`Content-Type: application/json`) | Cria mapa geográfico: `{"tipo":"osm","nome","centro_lat","centro_lng","zoom","endereco"}` |
| PUT / DELETE | `/api/mapas/<id>` | Atualiza `{"nome","ordem"}` — no mapa geográfico também `centro_lat`, `centro_lng`, `zoom`, `endereco` / exclui o mapa e seus pontos |
| GET | `/api/mapas/<id>/imagem` | Imagem da planta (404 para mapa geográfico) |
| PUT | `/api/pontos/<ip>` | Planta: `{"mapa_id","x","y"}` (x,y em %, 0–100) · geográfico: `{"mapa_id","lat","lng"}` |
| DELETE | `/api/pontos/<ip>?mapa_id=N` | Tira só do mapa N (sem `mapa_id`: de todos os mapas) |
| GET | `/api/geocodificar?q=texto` | Endereço → `[{"nome","lat","lng","tipo"}]` (proxy do Nominatim, 1 req/s, cache 30 dias) |
| GET | `/api/export/pontos?formato=kml\|csv\|json&mapa_id=N` | Pontos dos mapas geográficos (KML abre no Google Earth) |
| GET | `/api/camera/<ip>/snapshot` | JPEG ao vivo da câmera |

Validações: `lat` −90..90, `lng` −180..180, `zoom` 1..`MAPA_ZOOM_MAX`, `nome` ≤ 60, `endereco` ≤ 200
caracteres (fora disso, HTTP 400).

```bash
curl -u admin:SENHA "http://192.168.1.3:8081/api/export/eventos?formato=csv&limite=50" -o eventos.csv
curl -u admin:SENHA -H "X-Monitor: 1" -H "Content-Type: application/json" -X PUT \
     -d '{"tipo":"camera","portas":"554,80","silenciado":1}' http://192.168.1.3:8081/api/dispositivos/192.168.1.60
curl -u admin:SENHA -H "X-Monitor: 1" -H "Content-Type: application/json" -X POST \
     -d '{"tipo":"osm","nome":"Reserva do Paiva","centro_lat":-8.2861218,"centro_lng":-34.9487207,"zoom":16}' \
     http://192.168.1.3:8081/api/mapas
curl -u admin:SENHA "http://192.168.1.3:8081/api/export/pontos?formato=kml" -o cameras.kml
```

## 🖥️ CLI

```bash
python3 rede_cli.py                       # resumo + detalhes + eventos
python3 rede_cli.py --resumo | --detalhes | --eventos | --discos
python3 rede_cli.py --latencia --ip 192.168.1.1 --horas 6
python3 exportar.py dispositivos --formato csv --saida dispositivos.csv
python3 exportar.py latencia --ip 192.168.1.1 --horas 24 --formato json
python3 exportar.py pontos --formato kml --saida cameras.kml   # mapas geográficos → Google Earth
python3 agente_rede.py --help             # todas as opções do agente
```

## 🗄️ Banco de dados

SQLite em modo WAL (`rede_monitor.db`). Tabelas: `dispositivos`, `eventos`,
`historico_latencia`, `discos_smart`, `mapas` (`tipo` planta/osm, centro e zoom do mapa
geográfico), `mapa_pontos` (chave `(ip, mapa_id)`; `x,y` na planta, `lat,lng` no geográfico) e
`cache_geocodificacao` (respostas do Nominatim, apagadas após 30 dias pela limpeza do agente),
`fila_telegram` (alertas ainda não entregues; até 500, por no máximo 7 dias) e `estado_agente`
(hora da última varredura). Horários gravados em **hora local**;
as consultas de janela de tempo também usam hora local (corrigido: antes misturavam UTC e
"perdiam" as últimas horas).

Tipos de evento: `NOVO`, `SAIU`, `RETORNOU`, `INSTABILIDADE`, `GATEWAY_CAIU`,
`GATEWAY_ONLINE`, `INTERNET_CAIU`, `INTERNET_ONLINE`, `IP_ALTERADO`, `SERVIDOR_INICIADO`, `SMART_ALERTA`.

**Troca de IP (DHCP).** Se um MAC cadastrado aparece em outro IP e o antigo parou de responder, nome,
configuração, pontos nos mapas e histórico passam para o IP novo (`IP_ALTERADO`). Não acontece com o
gateway, o servidor e os `DISPOSITIVOS_CONHECIDOS`, com MAC repetido (roteador com vários IPs), nem se
o IP novo já tiver outro dispositivo configurado. Só funciona na mesma rede do servidor (o MAC vem do
ARP) e celulares com MAC aleatório continuam aparecendo como novos.

**Redes grandes.** Dispositivos conhecidos são verificados em todo ciclo. IPs vazios são varridos em
rodízio quando não cabem no intervalo (com o padrão, acima de ~1800), então a descoberta de um
aparelho novo pode levar alguns ciclos. Aumentar `MAX_WORKERS` acelera.

**Histórico de latência.** Verificações sem resposta também são gravadas (`status='offline'`, latência
vazia na API e nas exportações) e contam na disponibilidade.

`SMART_ALERTA` é gerado por falha S.M.A.R.T., aumento de setores realocados/pendentes/irrecuperáveis
ou temperatura acima de `SMART_TEMP_MAX`. `SMART_ALERTA_COOLDOWN` limita só o alerta de temperatura.
Problemas que continuam são avisados de novo quando o agente reinicia.

Se o agente ficar cerca de 3 ciclos sem concluir uma varredura, o topo do dashboard mostra
**"Agente parado — dados de ..."** em vermelho.

## 🧪 Testes

```bash
cd /opt/monitor-rede && python3 -m unittest discover -s tests -v
```

Cobrem configuração, migração do banco antigo (inclusive a chave nova de `mapa_pontos`),
fuso horário, histerese dos alertas, escape do Telegram, S.M.A.R.T., validações da API,
planta, mapa geográfico, exportação KML, leitura de links do Google Maps, cabeçalhos de
segurança, geocodificação com um Nominatim simulado (User-Agent, cache e limite de 1 req/s)
e snapshot com autenticação Digest (câmera simulada no padrão Hikvision).

## 🛠️ Próximos passos

- [ ] Ler ARP e métricas do MikroTik pela API REST (RouterOS 7): MACs de outras VLANs, CPU, links
- [ ] Agrupar alertas ("5 câmeras offline no bloco B")
- [ ] Vídeo ao vivo opcional via go2rtc (RTSP → WebRTC)
- [ ] Usuários individuais no dashboard
