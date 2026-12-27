/* Monitor de Rede - dashboard
 *
 * Autenticacao: o navegador pede usuario/senha (HTTP Basic) na primeira
 * visita e reenvia sozinho nas chamadas fetch. Nenhuma senha fica aqui.
 * Requisicoes que alteram dados enviam "X-Monitor: 1" (protecao CSRF).
 */
(function () {
  "use strict";

  var INTERVALO = 5000;
  var INTERVALO_SNAPSHOT = 1500;

  var ICONES = {
    NOVO: "🆕", SAIU: "🔴", RETORNOU: "🟢",
    INSTABILIDADE: "⚠️", GATEWAY_CAIU: "🌐❌",
    GATEWAY_ONLINE: "🌐✅", INTERNET_CAIU: "🌍❌", INTERNET_ONLINE: "🌍✅", IP_ALTERADO: "🔀", SERVIDOR_INICIADO: "🚀",
    SMART_ALERTA: "💾"
  };
  var ICONE_TIPO = {
    camera: "📷", nvr: "🎥", roteador: "🛜", switch: "🔀",
    ap: "📶", servidor: "🖥️", computador: "💻",
    impressora: "🖨️", celular: "📱", outro: "🔵", "": "🔵"
  };
  var NOME_TIPO = {
    "": "—", camera: "Câmera", nvr: "NVR/DVR", roteador: "Roteador", switch: "Switch", ap: "Access point",
    servidor: "Servidor", computador: "Computador", impressora: "Impressora", celular: "Celular", outro: "Outro"
  };

  var config = { limite_latencia: 200, tipos: Object.keys(NOME_TIPO).filter(Boolean) };
  var todos = [];               // todos os dispositivos (sem filtro)
  var porIp = {};
  var mapas = [];
  var mapaAtualId = null;
  var editandoMapa = false;
  var selecionadoParaMapa = null;
  var filtroAtual = "todos";
  var janelaLatenciaHoras = 24;
  var temaEscuro = true;

  // ------------------------------------------------------------------ util
  function porId(id) { return document.getElementById(id); }

  function escapar(valor) {
    return String(valor === null || valor === undefined ? "" : valor)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function mostrarToast(mensagem, erro) {
    var toast = porId("toast");
    toast.textContent = mensagem;
    toast.classList.toggle("erro", !!erro);
    toast.classList.add("mostrar");
    clearTimeout(mostrarToast._t);
    mostrarToast._t = setTimeout(function () { toast.classList.remove("mostrar"); }, 3500);
  }

  async function buscar(url) {
    var resposta = await fetch(url, { cache: "no-store", credentials: "same-origin" });
    if (!resposta.ok) throw new Error("HTTP " + resposta.status);
    return resposta.json();
  }

  async function enviar(metodo, url, corpo, tipoConteudo) {
    var opcoes = {
      method: metodo,
      credentials: "same-origin",
      headers: { "X-Monitor": "1" }
    };
    if (corpo !== undefined) {
      if (tipoConteudo) {
        opcoes.headers["Content-Type"] = tipoConteudo;
        opcoes.body = corpo;
      } else {
        opcoes.headers["Content-Type"] = "application/json";
        opcoes.body = JSON.stringify(corpo);
      }
    }
    var resposta = await fetch(url, opcoes);
    var dados = {};
    try { dados = await resposta.json(); } catch (e) { /* sem corpo */ }
    if (!resposta.ok) throw new Error(dados.erro || ("HTTP " + resposta.status));
    return dados;
  }

  function situacao(d) {
    if (d.bloqueado == 1) return "bloqueado";
    if (d.status !== "online") return "offline";
    var limite = Number(d.limite_latencia) || config.limite_latencia;
    return Number(d.latencia || 0) > limite ? "instavel" : "online";
  }

  function ehCamera(d) { return d && (d.tipo === "camera" || d.tipo === "nvr"); }

  function numeroIp(ip) {
    return String(ip || "").split(".").reduce(function (acc, p) { return acc * 256 + (Number(p) || 0); }, 0);
  }

  function formatarUptime(segundos) {
    if (!segundos || isNaN(segundos)) return "0m";
    var d = Math.floor(segundos / 86400), h = Math.floor((segundos % 86400) / 3600),
        m = Math.floor((segundos % 3600) / 60);
    if (d > 0) return d + "d " + h + "h " + m + "m";
    if (h > 0) return h + "h " + m + "m";
    return m + "m";
  }

  function copiar(texto) {
    var feito = function () { mostrarToast("Copiado: " + texto); };
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(texto).then(feito, function () { copiarAntigo(texto); feito(); });
    } else {
      copiarAntigo(texto);
      feito();
    }
  }

  function copiarAntigo(texto) {
    var campo = document.createElement("textarea");
    campo.value = texto;
    campo.style.position = "fixed";
    campo.style.opacity = "0";
    document.body.appendChild(campo);
    campo.select();
    try { document.execCommand("copy"); } catch (e) { /* ignora */ }
    document.body.removeChild(campo);
  }

  // ------------------------------------------------------------- metricas
  function classeUso(valor) { return valor >= 85 ? "critico" : (valor >= 60 ? "elevado" : "normal"); }

  function corBarra(valor) {
    if (valor >= 85) return "linear-gradient(90deg,#f59e0b,#ef4444)";
    if (valor >= 60) return "linear-gradient(90deg,#3b82f6,#f59e0b)";
    return "linear-gradient(90deg,#22c55e,#3b82f6)";
  }

  function definirBadge(id, valor) {
    var el = porId(id);
    var classe = classeUso(valor);
    el.textContent = classe.toUpperCase();
    el.className = "badge-status " + classe;
  }

  function atualizarMetrica(prefixo, dados, detalhe) {
    var valor = Number(dados && dados.percentual) || 0;
    porId(prefixo + "-valor").textContent = valor.toFixed(1) + "%";
    var barra = porId(prefixo + "-barra");
    barra.style.width = Math.max(0, Math.min(100, valor)) + "%";
    barra.style.background = corBarra(valor);
    porId(prefixo + "-detalhe").textContent = detalhe;
    definirBadge("badge-" + prefixo, valor);
  }

  function atualizarMetricas(dados) {
    porId("ultima-atualizacao").textContent = "Atualizado às " + (dados.timestamp || "--") +
      " · uptime " + formatarUptime(dados.uptime_segundos);
    porId("hostname-servidor").textContent = dados.hostname || "desconhecido";
    porId("ip-servidor").textContent = dados.ip_servidor || "";
    atualizarMetrica("cpu", dados.cpu, "Uso atual do processador");
    atualizarMetrica("memoria", dados.memoria,
      (dados.memoria.usada_fmt || "?") + " de " + (dados.memoria.total_fmt || "?"));

    var lista = Array.isArray(dados.armazenamento) ? dados.armazenamento : [];
    // Muitas unidades: o card ocupa a linha inteira e as unidades viram uma grade
    var caixa = porId("armazenamento-valor"), muitas = lista.length > 2;
    caixa.classList.toggle("storage-lista", muitas);
    caixa.closest(".card").classList.toggle("card-largo", muitas);
    caixa.closest(".cards").classList.toggle("muitas-unidades", muitas);
    caixa.innerHTML = lista.map(function (s) {
      var p = Number(s.percentual) || 0;
      return '<div class="storage-item"><div><strong>' + escapar(s.particao) + '</strong></div>' +
        '<div class="storage-percentual">' + p.toFixed(1) + '%</div>' +
        '<div class="storage-barra"><div class="storage-barra-preenchimento" style="width:' +
        Math.max(0, Math.min(100, p)) + '%"></div></div>' +
        '<div class="storage-detalhes">' + escapar(s.usada_fmt) + " de " + escapar(s.total_fmt) +
        "</div></div>";
    }).join("") || '<div class="storage-item">Nenhum dado disponível</div>';
    var maior = lista.reduce(function (m, s) { return Math.max(m, Number(s.percentual) || 0); }, 0);
    definirBadge("badge-armazenamento", maior);
  }

  // A API pode responder com o agente parado: nesse caso os dados estao velhos
  function atualizarStatus(online, agente) {
    var texto = "Monitoramento ativo";
    if (!online || !agente) texto = "API indisponível";
    else if (!agente.ultima_varredura) texto = "Agente ainda não fez nenhuma varredura";
    else if (!agente.ativo) texto = "Agente parado — dados de " + agente.ultima_varredura;
    porId("status-servidor").classList.toggle("offline", !(online && agente && agente.ativo));
    porId("status-texto").textContent = texto;
  }

  // --------------------------------------------------------- dispositivos
  function renderizarDispositivos() {
    var corpo = porId("corpo-dispositivos");
    var termo = (porId("busca-dispositivo").value || "").trim().toLowerCase();
    var contagem = { online: 0, offline: 0, instavel: 0, bloqueado: 0 };

    todos.forEach(function (d) {
      var s = situacao(d);
      if (s === "bloqueado") contagem.bloqueado += 1;
      else if (s === "offline") contagem.offline += 1;
      else { contagem.online += 1; if (s === "instavel") contagem.instavel += 1; }
    });

    var lista = todos.filter(function (d) {
      var s = situacao(d);
      if (filtroAtual === "online" && !(s === "online" || s === "instavel")) return false;
      if (filtroAtual === "offline" && s !== "offline") return false;
      if (filtroAtual === "instaveis" && s !== "instavel") return false;
      if (filtroAtual === "bloqueados" && s !== "bloqueado") return false;
      if (filtroAtual === "cameras" && !ehCamera(d)) return false;
      if (!termo) return true;
      return [d.ip, d.mac, d.nome, NOME_TIPO[d.tipo || ""]].some(function (v) {
        return String(v || "").toLowerCase().indexOf(termo) !== -1;
      });
    }).sort(function (a, b) {
      var oa = a.status === "online" ? 0 : 1, ob = b.status === "online" ? 0 : 1;
      return oa !== ob ? oa - ob : numeroIp(a.ip) - numeroIp(b.ip);
    });

    porId("total-disp").textContent = todos.length;
    porId("online-disp").textContent = contagem.online;
    porId("offline-disp").textContent = contagem.offline;
    porId("instaveis-disp").textContent = contagem.instavel;
    porId("bloqueados-disp").textContent = contagem.bloqueado;

    if (!lista.length) {
      corpo.innerHTML = '<tr><td colspan="8" class="vazio">' +
        (todos.length ? "Nenhum dispositivo corresponde ao filtro." : "Nenhum dispositivo registrado ainda.") +
        "</td></tr>";
      return;
    }

    corpo.innerHTML = lista.map(function (d) {
      var s = situacao(d);
      var latencia = Number(d.latencia) || 0;
      var online = s === "online" || s === "instavel";
      var texto = { online: "ONLINE", instavel: "INSTÁVEL", offline: "OFFLINE", bloqueado: "BLOQUEADO" }[s];
      var largura = !online || latencia <= 0 ? 0 : (latencia >= 100 ? 100 : latencia >= 50 ? 66 : latencia >= 20 ? 33 : 10);
      var ip = escapar(d.ip);
      var marcas = (d.silenciado == 1 ? ' <span title="Notificações silenciadas">🔕</span>' : "");
      return "<tr>" +
        '<td class="ip copiavel" data-copiar="' + ip + '" title="Clique para copiar o IP">' + ip + "</td>" +
        '<td class="mac copiavel" data-copiar="' + escapar(d.mac || "") + '">' + escapar(d.mac || "—") + "</td>" +
        "<td>" + escapar(d.nome || "—") + marcas + "</td>" +
        "<td>" + escapar(ICONE_TIPO[d.tipo || ""] + " " + NOME_TIPO[d.tipo || ""]) + "</td>" +
        '<td><span class="badge ' + s + '">' + texto + "</span></td>" +
        '<td class="latencia"><span class="td-latencia-mini"><span class="preenchimento" style="width:' +
          largura + '%"></span></span>' + (online ? latencia.toFixed(1) + " ms" : "-- ms") + "</td>" +
        '<td class="visto">' + escapar(d.ultimo_visto || "--") + "</td>" +
        '<td class="td-acao-botoes">' +
          (ehCamera(d) ? '<button type="button" class="btn-editar" data-acao="ver" data-ip="' + ip + '">Ver</button>' : "") +
          '<button type="button" class="btn-editar" data-acao="editar" data-ip="' + ip + '">Editar</button>' +
          '<button type="button" class="btn-bloquear' + (d.bloqueado == 1 ? " ativo" : "") +
            '" data-acao="bloquear" data-ip="' + ip + '">' + (d.bloqueado == 1 ? "Desbloquear" : "Bloquear") + "</button>" +
        "</td></tr>";
    }).join("");
  }

  function atualizarSelectLatencia() {
    var select = porId("select-latencia-ip");
    var atual = select.value;
    var ordenados = todos.slice().sort(function (a, b) { return numeroIp(a.ip) - numeroIp(b.ip); });
    select.innerHTML = '<option value="">Selecionar dispositivo...</option>' + ordenados.map(function (d) {
      return '<option value="' + escapar(d.ip) + '">' + escapar((d.nome || d.ip) + " — " + d.ip + " (" + d.status + ")") + "</option>";
    }).join("");
    select.value = atual;
  }

  // -------------------------------------------------------------- eventos
  function atualizarEventos(lista) {
    var ul = porId("lista-eventos");
    porId("eventos-count").textContent = Array.isArray(lista) ? lista.length : 0;
    if (!Array.isArray(lista) || !lista.length) {
      ul.innerHTML = '<li class="vazio">Nenhum evento registrado ainda.</li>';
      return;
    }
    ul.innerHTML = lista.map(function (e) {
      var tipo = String(e.tipo || "");
      var nome = porIp[e.ip] && porIp[e.ip].nome ? porIp[e.ip].nome + " · " : "";
      return '<li class="evento ' + escapar(tipo.toLowerCase().replace(/_/g, "-")) + '">' +
        '<span class="icone">' + (ICONES[tipo] || "🔔") + "</span>" +
        '<div class="evento-corpo"><div class="evento-titulo"><strong>' + escapar(tipo) + "</strong>" +
        (e.ip ? '<span class="evento-ip">' + escapar(nome + e.ip) + "</span>" : "") + "</div>" +
        "<p>" + escapar(e.descricao) + "</p></div>" +
        "<time>" + escapar(e.timestamp) + "</time></li>";
    }).join("");
  }

  // --------------------------------------------------------------- discos
  function atualizarDiscos(dados) {
    var corpo = porId("corpo-discos");
    if (!Array.isArray(dados) || !dados.length) {
      corpo.innerHTML = '<tr><td colspan="5" class="vazio">Nenhum disco S.M.A.R.T. detectado.</td></tr>';
      return;
    }
    corpo.innerHTML = dados.map(function (d) {
      var status = d.status || "UNKNOWN";
      var classe = status === "PASSED" ? "passed" : "falha";
      var texto = status === "PASSED" ? "SAUDÁVEL" : (status === "FAILED" ? "FALHA" : status);
      var temp = d.temperatura == null ? "--" : d.temperatura + "°C";
      var desgaste = d.desgaste_percentual == null ? "--" : d.desgaste_percentual + "%";
      return '<tr><td class="ip">' + escapar(d.dispositivo) + "</td><td>" + escapar(d.modelo || "-") +
        '</td><td><span class="badge ' + classe + '">' + escapar(texto) + "</span></td><td>" +
        escapar(temp) + "</td><td>" + escapar(desgaste) + "</td></tr>";
    }).join("");
    porId("discos-atualizacao").textContent = "Última leitura: " + (dados[0].timestamp || "");
  }

  // ------------------------------------------------------------- latencia
  // Horarios do servidor ("AAAA-MM-DD HH:MM:SS") viram ms "como se fossem UTC": so
  // servem para medir distancias e nao dependem do fuso do navegador.
  function instante(texto) { return Date.parse(String(texto).replace(" ", "T") + "Z"); }

  function doisDigitos(n) { return (n < 10 ? "0" : "") + n; }

  function rotuloHora(ms) {
    var d = new Date(ms);
    var h = d.getUTCHours(), m = d.getUTCMinutes();
    return h === 0 && m === 0 ? doisDigitos(d.getUTCDate()) + "/" + doisDigitos(d.getUTCMonth() + 1)
      : doisDigitos(h) + ":" + doisDigitos(m);
  }

  function passoRedondo(maximo, divisoes) {
    var bruto = maximo / divisoes, base = Math.pow(10, Math.floor(Math.log(bruto) / Math.LN10));
    var fator = [1, 2, 5, 10].filter(function (f) { return f * base >= bruto; })[0];
    return fator * base;
  }

  function svgEl(pai, nome, atributos, texto) {
    var el = document.createElementNS("http://www.w3.org/2000/svg", nome);
    Object.keys(atributos).forEach(function (k) { el.setAttribute(k, atributos[k]); });
    if (texto !== undefined) el.textContent = texto;
    pai.appendChild(el);
    return el;
  }

  // Separa a serie em trechos continuos com resposta e faixas sem resposta.
  // Buraco nos dados (agente parado) nao vira nem linha nem queda: fica vazio.
  function separarSerie(serie, buraco) {
    var trechos = [], quedas = [], trecho = null, queda = null, anterior = null;
    serie.forEach(function (p) {
      var ponto = { t: instante(p.timestamp), v: Number(p.latencia_ms) || 0, online: p.status === "online" };
      if (anterior !== null && ponto.t - anterior > buraco) trecho = queda = null;
      if (ponto.online) {
        if (queda) { queda.fim = ponto.t; queda = null; }
        if (!trecho) { trecho = []; trechos.push(trecho); }
        trecho.push(ponto);
      } else {
        trecho = null;
        if (!queda) { queda = { ini: ponto.t, fim: ponto.t }; quedas.push(queda); }
        queda.fim = ponto.t;
      }
      anterior = ponto.t;
    });
    return { trechos: trechos, quedas: quedas };
  }

  var ultimoGrafico = null;   // para redesenhar quando a janela muda de tamanho

  function desenharGrafico(dados, limite) {
    ultimoGrafico = dados ? { dados: dados, limite: limite } : null;
    var container = porId("grafico-container");
    container.textContent = "";
    var serie = (dados && dados.serie) || [];
    if (!serie.length) {
      var aviso = document.createElement("p");
      aviso.className = "vazio";
      aviso.textContent = dados ? "Sem dados deste dispositivo no período." : "Selecione um dispositivo.";
      container.appendChild(aviso);
      return;
    }
    var W = Math.max(280, container.clientWidth - 24), H = 260, PL = 52, PR = 14, PT = 22, PB = 26;
    var t0 = instante(dados.inicio), t1 = instante(dados.fim);
    var partes = separarSerie(serie, Math.max(180, 3 * (Number(config.intervalo) || 60)) * 1000);
    var maior = serie.reduce(function (m, p) { return Math.max(m, Number(p.latencia_ms) || 0); }, 0);
    var passoY = passoRedondo(Math.max(maior * 1.1, 1), 4);
    var topo = Math.ceil(Math.max(maior * 1.1, 1) / passoY) * passoY;
    var x = function (t) { return PL + Math.max(0, Math.min(1, (t - t0) / (t1 - t0))) * (W - PL - PR); };
    var y = function (v) { return PT + (1 - v / topo) * (H - PT - PB); };

    var svg = svgEl(container, "svg", { width: W, height: H, viewBox: "0 0 " + W + " " + H, role: "img",
      "aria-label": "Latência ao longo do tempo; os mesmos dados estão na tabela abaixo" });

    for (var v = 0; v <= topo + passoY / 2; v += passoY) {
      svgEl(svg, "line", { "class": "g-grade", x1: PL, x2: W - PR, y1: y(v), y2: y(v) });
      svgEl(svg, "text", { "class": "g-texto", x: PL - 8, y: y(v) + 4, "text-anchor": "end" },
        String(Math.round(v * 100) / 100).replace(".", ","));
    }
    svgEl(svg, "text", { "class": "g-texto", x: PL - 8, y: 10, "text-anchor": "end" }, "ms");

    var passoX = [5, 10, 15, 30, 60, 120, 180, 240, 360, 720, 1440].filter(function (min) {
      return (t1 - t0) / (min * 60000) <= (W - PL - PR) / 64;
    })[0] || 1440;
    passoX *= 60000;
    for (var t = Math.ceil(t0 / passoX) * passoX; t <= t1; t += passoX) {
      if (x(t) < PL + 14 || x(t) > W - PR - 14) continue;
      svgEl(svg, "text", { "class": "g-texto", x: x(t), y: H - 8, "text-anchor": "middle" }, rotuloHora(t));
    }

    partes.quedas.forEach(function (q) {
      svgEl(svg, "rect", { "class": "g-queda", x: x(q.ini), y: PT, height: H - PT - PB,
        width: Math.max(2, x(q.fim) - x(q.ini)) });
    });
    if (partes.quedas.length) {
      svgEl(svg, "rect", { "class": "g-queda", x: W - PR - 92, y: 3, width: 10, height: 10 });
      svgEl(svg, "text", { "class": "g-texto", x: W - PR, y: 12, "text-anchor": "end" }, "sem resposta");
    }
    if (limite > 0 && limite <= topo) {
      svgEl(svg, "line", { "class": "g-limite", x1: PL, x2: W - PR, y1: y(limite), y2: y(limite) });
      svgEl(svg, "text", { "class": "g-texto", x: PL + 4, y: y(limite) - 5 }, "limite " + limite + " ms");
    }
    partes.trechos.forEach(function (trecho) {
      if (trecho.length === 1) {
        svgEl(svg, "circle", { "class": "g-ponto", cx: x(trecho[0].t), cy: y(trecho[0].v), r: 2 });
        return;
      }
      svgEl(svg, "polyline", { "class": "g-linha", points: trecho.map(function (p) {
        return x(p.t).toFixed(1) + "," + y(p.v).toFixed(1);
      }).join(" ") });
    });

    // Cursor + dica com o ponto mais proximo
    var cursor = svgEl(svg, "line", { "class": "g-cursor", y1: PT, y2: H - PB, visibility: "hidden" });
    var marca = svgEl(svg, "circle", { "class": "g-marca", r: 4, visibility: "hidden" });
    var dica = document.createElement("div");
    dica.className = "g-dica";
    dica.hidden = true;
    container.appendChild(dica);
    var tempos = serie.map(function (p) { return instante(p.timestamp); });
    svg.addEventListener("pointermove", function (e) {
      var px = e.clientX - svg.getBoundingClientRect().left;
      var alvo = t0 + (px - PL) / (W - PL - PR) * (t1 - t0), i = 0;
      tempos.forEach(function (t, k) { if (Math.abs(t - alvo) < Math.abs(tempos[i] - alvo)) i = k; });
      var p = serie[i], online = p.status === "online", cx = x(tempos[i]);
      cursor.setAttribute("x1", cx); cursor.setAttribute("x2", cx);
      cursor.setAttribute("visibility", "visible");
      marca.setAttribute("visibility", online ? "visible" : "hidden");
      marca.setAttribute("cx", cx); marca.setAttribute("cy", y(Number(p.latencia_ms) || 0));
      dica.textContent = (online ? Number(p.latencia_ms).toFixed(1) + " ms" : "Sem resposta") + " · " + p.timestamp;
      dica.hidden = false;
      dica.style.left = Math.max(12, Math.min(12 + W - dica.offsetWidth, 12 + cx - dica.offsetWidth / 2)) + "px";
    });
    svg.addEventListener("pointerleave", function () {
      cursor.setAttribute("visibility", "hidden");
      marca.setAttribute("visibility", "hidden");
      dica.hidden = true;
    });
  }

  var pedidoLatencia = 0;

  async function carregarLatencia() {
    var ip = porId("select-latencia-ip").value;
    var pedido = ++pedidoLatencia;
    if (!ip) {
      desenharGrafico(null);
      porId("latencia-stats").textContent = "Selecione um dispositivo para ver o histórico.";
      porId("corpo-historico-latencia").innerHTML =
        '<tr><td colspan="4" class="vazio">Sem dados de latência no período.</td></tr>';
      return;
    }
    var dados;
    try {
      dados = await buscar("/api/latencia?ip=" + encodeURIComponent(ip) + "&horas=" + janelaLatenciaHoras);
    } catch (e) { return; }
    if (pedido !== pedidoLatencia) return;   // o usuario ja trocou de dispositivo ou periodo
    var serie = dados.serie || [];
    var limite = Number(porIp[ip] && porIp[ip].limite_latencia) || Number(config.limite_latencia);
    desenharGrafico(dados, limite);
    var st = dados.estatisticas || {};
    porId("latencia-stats").textContent = !serie.length ? "Sem dados no período." :
      "Disponibilidade: " + st.disponibilidade + "% (" + st.sem_resposta + " de " + serie.length +
      " verificações sem resposta) | Mín: " + st.min + " ms | Média: " + st.media + " ms | Máx: " + st.max +
      " ms | Última: " + st.ultima + " ms";
    porId("corpo-historico-latencia").innerHTML = serie.length ? serie.slice(-100).reverse().map(function (a) {
      var v = Number(a.latencia_ms) || 0, online = a.status === "online";
      return "<tr><td>" + escapar(a.timestamp) + '</td><td class="ip">' + escapar(ip) + "</td>" +
        '<td><span class="badge ' + (online ? "passed" : "falha") + '">' +
        (online ? "ONLINE" : "SEM RESPOSTA") + "</span></td>" +
        '<td class="' + (v > limite ? "pico" : "") + '">' + (online ? v.toFixed(1) + " ms" : "--") + "</td></tr>";
    }).join("") : '<tr><td colspan="4" class="vazio">Sem dados de latência no período.</td></tr>';
  }

  // ------------------------------------------------------------------ mapa
  // Dois tipos de mapa: "planta" (imagem, pontos em % x/y) e "osm" (mapa
  // geografico do OpenStreetMap com Leaflet, pontos em lat/lng).
  function mapaAtual() {
    for (var i = 0; i < mapas.length; i++) if (mapas[i].id === mapaAtualId) return mapas[i];
    return null;
  }

  function ehGeo(mapa) { return !!mapa && mapa.tipo === "osm"; }

  function iconeMapa(mapa) { return ehGeo(mapa) ? "🌍" : "🖼️"; }

  function pontoNoMapa(mapa, ip) {
    if (!mapa) return null;
    for (var i = 0; i < mapa.pontos.length; i++) if (mapa.pontos[i].ip === ip) return mapa.pontos[i];
    return null;
  }

  // ip -> lista de mapas em que o dispositivo ja esta
  function mapasPorDispositivo() {
    var resultado = {};
    mapas.forEach(function (m) {
      m.pontos.forEach(function (p) { (resultado[p.ip] = resultado[p.ip] || []).push(m); });
    });
    return resultado;
  }

  function leafletDisponivel() {
    return typeof window.L === "object" && window.L !== null && typeof window.L.map === "function";
  }

  function zoomMax() { return Number(config.mapa_zoom_max) || 19; }

  function limitarZoom(z) { return Math.max(1, Math.min(zoomMax(), Math.round(Number(z) || 17))); }

  function arredondar7(v) { return Math.round(Number(v) * 1e7) / 1e7; }

  async function carregarMapas(manterSelecao) {
    try { mapas = await buscar("/api/mapas"); } catch (e) { return; }
    if (!manterSelecao || !mapaAtual()) {
      var salvo = null;
      try { salvo = Number(localStorage.getItem("monitor-mapa")); } catch (e) { /* ignora */ }
      mapaAtualId = mapas.some(function (m) { return m.id === salvo; }) ? salvo : (mapas[0] ? mapas[0].id : null);
    }
    var select = porId("select-mapa");
    select.innerHTML = mapas.map(function (m) {
      return '<option value="' + m.id + '">' + iconeMapa(m) + " " + escapar(m.nome) + " (" + m.pontos.length + ")</option>";
    }).join("");
    if (mapaAtualId) select.value = String(mapaAtualId);
    var mapa = mapaAtual();
    var tem = !!mapa;
    var geografico = ehGeo(mapa);
    porId("mapa-vazio").hidden = tem;
    porId("mapa-palco").hidden = !tem || geografico;
    porId("mapa-geo").hidden = !geografico;
    porId("mapa-geo-acoes").hidden = !geografico;
    ["select-mapa", "btn-mapa-editar", "btn-mapa-renomear", "btn-mapa-excluir"].forEach(function (id) {
      porId(id).hidden = !tem;
    });
    if (!tem && editandoMapa) alternarEdicaoMapa(false);
    if (tem && !geografico) {
      var img = porId("mapa-imagem");
      var url = "/api/mapas/" + mapaAtualId + "/imagem";
      if (img.getAttribute("src") !== url) img.setAttribute("src", url);
    }
    if (geografico) {
      porId("link-exportar-kml").setAttribute("href", "/api/export/pontos?formato=kml&mapa_id=" + mapa.id);
      prepararMapaGeo(mapa);
    }
    atualizarDicaEdicao();
    renderizarMapa();
  }

  function tituloPonto(d, s) { return (d.nome || d.ip) + " — " + d.ip + " — " + s; }

  function renderizarMapa() {
    var mapa = mapaAtual();
    var camada = porId("mapa-pontos");
    if (!mapa) { camada.innerHTML = ""; porId("mapa-resumo").textContent = ""; return; }
    var resumo = { online: 0, offline: 0, instavel: 0 };
    mapa.pontos.forEach(function (p) {
      var s = situacao(porIp[p.ip] || { status: "offline" });
      if (resumo[s] !== undefined) resumo[s] += 1;
    });
    if (ehGeo(mapa)) {
      camada.innerHTML = "";
      sincronizarMarcadoresGeo(mapa);
    } else {
      camada.innerHTML = mapa.pontos.filter(function (p) { return p.x != null && p.y != null; }).map(function (p) {
        var d = porIp[p.ip] || { ip: p.ip, nome: p.ip, status: "offline", tipo: "" };
        var s = situacao(d);
        return '<button type="button" class="ponto-mapa ' + s + '" data-ip="' + escapar(p.ip) +
          '" style="left:' + Number(p.x) + "%;top:" + Number(p.y) + '%" title="' + escapar(tituloPonto(d, s)) + '">' +
          '<span class="ponto-icone">' + (ICONE_TIPO[d.tipo || ""] || ICONE_TIPO[""]) + "</span>" +
          '<span class="ponto-rotulo">' + escapar(d.nome || d.ip) + "</span></button>";
      }).join("");
    }
    porId("mapa-resumo").textContent = mapa.pontos.length + " no mapa · " + resumo.online + " online · " +
      resumo.instavel + " instáveis · " + resumo.offline + " offline";
    if (editandoMapa) renderizarListaMapa();
  }

  function renderizarListaMapa() {
    var mapa = mapaAtual();
    var termo = (porId("mapa-busca").value || "").trim().toLowerCase();
    var soCameras = porId("mapa-so-cameras").checked;
    var onde = mapasPorDispositivo();
    var lista = todos.filter(function (d) {
      if (soCameras && !ehCamera(d)) return false;
      if (!termo) return true;
      return (d.ip + " " + (d.nome || "")).toLowerCase().indexOf(termo) !== -1;
    }).sort(function (a, b) {
      // primeiro os que ainda nao estao NESTE mapa
      var pa = pontoNoMapa(mapa, a.ip) ? 1 : 0, pb = pontoNoMapa(mapa, b.ip) ? 1 : 0;
      if (pa !== pb) return pa - pb;
      var ca = ehCamera(a) ? 0 : 1, cb = ehCamera(b) ? 0 : 1;
      return ca !== cb ? ca - cb : numeroIp(a.ip) - numeroIp(b.ip);
    });
    porId("mapa-lista").innerHTML = lista.map(function (d) {
      var emMapas = (onde[d.ip] || []).map(function (m) {
        var texto = escapar(iconeMapa(m) + " " + m.nome);
        return mapa && m.id === mapa.id ? "<b>" + texto + "</b>" : texto;
      }).join(" · ");
      return '<li class="' + (selecionadoParaMapa === d.ip ? "selecionado" : "") + '" data-ip="' + escapar(d.ip) + '">' +
        '<span class="leg ' + situacao(d) + '"></span>' + (ICONE_TIPO[d.tipo || ""] || "") + " " +
        "<span>" + escapar(d.nome || d.ip) + (d.nome ? " <small>" + escapar(d.ip) + "</small>" : "") +
        (emMapas ? '<small class="mapa-onde">em: ' + emMapas + "</small>" : "") + "</span></li>";
    }).join("") || '<li class="vazio">Nada encontrado.</li>';
  }

  function atualizarDicaEdicao() {
    porId("mapa-dica").innerHTML = ehGeo(mapaAtual())
      ? "1. Escolha um dispositivo abaixo.<br>2. Clique no mapa onde ele fica.<br>" +
        "Arraste um marcador para mover. Clique num marcador para tirá-lo deste mapa."
      : "1. Escolha um dispositivo abaixo.<br>2. Clique na planta onde ele fica.<br>" +
        "Arraste um ponto para mover. Clique num ponto para tirá-lo deste mapa.";
  }

  function alternarEdicaoMapa(forcar) {
    editandoMapa = typeof forcar === "boolean" ? forcar : !editandoMapa;
    selecionadoParaMapa = null;
    porId("mapa-painel").hidden = !editandoMapa;
    porId("btn-mapa-editar").classList.toggle("ativo", editandoMapa);
    porId("btn-mapa-editar").textContent = editandoMapa ? "✔ Concluir edição" : "✏️ Editar posições";
    porId("mapa-palco").classList.toggle("editando", editandoMapa);
    porId("mapa-geo").classList.toggle("editando", editandoMapa);
    geo.marcadores.forEach(function (marcador) {
      if (!marcador.dragging) return;
      if (editandoMapa) marcador.dragging.enable(); else marcador.dragging.disable();
    });
    atualizarDicaEdicao();
    if (editandoMapa) renderizarListaMapa();
    // O painel lateral muda a largura do mapa: o Leaflet precisa recalcular o tamanho
    if (geo.mapa && !porId("mapa-geo").hidden) geo.mapa.invalidateSize({ pan: false });
  }

  function posicaoRelativa(evento) {
    var r = porId("mapa-imagem").getBoundingClientRect();
    return {
      x: Math.max(0, Math.min(100, ((evento.clientX - r.left) / r.width) * 100)),
      y: Math.max(0, Math.min(100, ((evento.clientY - r.top) / r.height) * 100))
    };
  }

  // posicao: {x, y} (planta, em %) ou {lat, lng} (mapa geografico)
  async function salvarPonto(ip, posicao) {
    try {
      await enviar("PUT", "/api/pontos/" + encodeURIComponent(ip), Object.assign({ mapa_id: mapaAtualId }, posicao));
    } catch (e) { mostrarToast("Erro ao salvar posição: " + e.message, true); }
    await carregarMapas(true);   // em caso de erro, devolve o ponto ao lugar salvo
  }

  // Tira so deste mapa (o mesmo dispositivo pode estar em outros)
  function removerPonto(ip, mapaId) {
    enviar("DELETE", "/api/pontos/" + encodeURIComponent(ip) + "?mapa_id=" + encodeURIComponent(mapaId))
      .then(function () { return carregarMapas(true); })
      .catch(function (err) { mostrarToast("Erro: " + err.message, true); });
  }

  // ----------------------------------------------------- mapa geografico
  // Um unico L.map e reaproveitado entre os mapas geograficos; os marcadores
  // ficam num Map ip -> L.marker e no ciclo de 5 s so mudam classe/rotulo/titulo.
  var geo = { mapa: null, camada: null, marcadores: new Map(), mapaId: null, vistaMapaId: null, arrastando: null };

  function criarCamadaTiles() {
    // So os tiles da area visivel (padrao do Leaflet): sem pre-carregamento e sem
    // "baixar area"; updateWhenZooming:false evita os niveis intermediarios
    // durante a animacao de zoom. O controle de atribuicao nunca e removido.
    return L.tileLayer(config.mapa_tile_url || "https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      maxZoom: zoomMax(),
      attribution: config.mapa_tile_atribuicao ||
        '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
      updateWhenZooming: false
    });
  }

  function prepararMapaGeo(mapa) {
    var div = porId("mapa-geo");
    if (!leafletDisponivel()) {
      div.textContent = "Não foi possível carregar a biblioteca de mapas (dashboard/vendor/leaflet).";
      return;
    }
    var centro = [Number(mapa.centro_lat) || 0, Number(mapa.centro_lng) || 0];
    var zoom = limitarZoom(mapa.zoom);
    if (!geo.mapa) {
      geo.mapa = L.map(div, { center: centro, zoom: zoom, minZoom: 1, maxZoom: zoomMax() });
      criarCamadaTiles().addTo(geo.mapa);
      L.control.scale({ imperial: false }).addTo(geo.mapa);
      geo.camada = L.layerGroup().addTo(geo.mapa);
      geo.mapa.on("click", aoClicarMapaGeo);
    } else {
      geo.mapa.invalidateSize({ pan: false });   // o div pode ter ficado oculto (planta selecionada)
      if (geo.vistaMapaId !== mapa.id) geo.mapa.setView(centro, zoom, { animate: false });
    }
    geo.vistaMapaId = mapa.id;
    if (geo.mapaId !== mapa.id) {
      geo.camada.clearLayers();
      geo.marcadores.clear();
      geo.mapaId = mapa.id;
    }
  }

  function htmlMarcador(d, s) {
    return '<span class="ponto-mapa ' + s + '" title="' + escapar(tituloPonto(d, s)) + '">' +
      '<span class="ponto-icone">' + escapar(ICONE_TIPO[d.tipo || ""] || ICONE_TIPO[""]) + "</span>" +
      '<span class="ponto-rotulo">' + escapar(d.nome || d.ip) + "</span></span>";
  }

  function criarMarcador(ip, lat, lng, html) {
    var marcador = L.marker([lat, lng], {
      icon: L.divIcon({ className: "marcador-geo", html: html, iconSize: [0, 0], iconAnchor: [0, 0] }),
      draggable: editandoMapa,
      riseOnHover: true
    });
    marcador.on("click", function () { aoClicarMarcador(ip); });
    marcador.on("dragstart", function () { geo.arrastando = ip; });
    marcador.on("dragend", function () {
      geo.arrastando = null;
      var pos = marcador.getLatLng().wrap();
      salvarPonto(ip, { lat: arredondar7(pos.lat), lng: arredondar7(pos.lng) });
    });
    marcador.addTo(geo.camada);
    return marcador;
  }

  function sincronizarMarcadoresGeo(mapa) {
    if (!geo.mapa || geo.mapaId !== mapa.id) return;
    var presentes = {};
    mapa.pontos.forEach(function (p) {
      if (p.lat == null || p.lng == null) return;
      presentes[p.ip] = true;
      var d = porIp[p.ip] || { ip: p.ip, nome: p.ip, status: "offline", tipo: "" };
      var s = situacao(d);
      var html = htmlMarcador(d, s);
      var marcador = geo.marcadores.get(p.ip);
      if (!marcador) {
        geo.marcadores.set(p.ip, criarMarcador(p.ip, p.lat, p.lng, html));
        return;
      }
      if (marcador.options.icon.options.html !== html) {
        // So classe/rotulo/titulo mudam; o marcador nao e recriado
        marcador.options.icon.options.html = html;
        var el = marcador.getElement();
        var span = el && el.querySelector(".ponto-mapa");
        if (span) {
          span.className = "ponto-mapa " + s;
          span.title = tituloPonto(d, s);
          span.querySelector(".ponto-icone").textContent = ICONE_TIPO[d.tipo || ""] || ICONE_TIPO[""];
          span.querySelector(".ponto-rotulo").textContent = d.nome || d.ip;
        }
      }
      if (geo.arrastando !== p.ip) {
        var atual = marcador.getLatLng();
        if (atual.lat !== p.lat || atual.lng !== p.lng) marcador.setLatLng([p.lat, p.lng]);
      }
    });
    geo.marcadores.forEach(function (marcador, ip) {
      if (presentes[ip]) return;
      geo.camada.removeLayer(marcador);
      geo.marcadores.delete(ip);
    });
  }

  function aoClicarMarcador(ip) {
    if (!editandoMapa) { abrirDetalhes(ip); return; }
    var d = porIp[ip] || { ip: ip };
    if (window.confirm("Tirar “" + (d.nome || d.ip) + "” deste mapa?")) removerPonto(ip, mapaAtualId);
  }

  function aoClicarMapaGeo(e) {
    if (!editandoMapa || !selecionadoParaMapa || !ehGeo(mapaAtual())) return;
    var ip = selecionadoParaMapa;
    var pos = e.latlng.wrap();
    selecionadoParaMapa = null;
    salvarPonto(ip, { lat: arredondar7(pos.lat), lng: arredondar7(pos.lng) });
  }

  function enquadrarPontos() {
    var mapa = mapaAtual();
    if (!geo.mapa || !ehGeo(mapa)) return;
    var pontos = mapa.pontos.filter(function (p) { return p.lat != null && p.lng != null; })
      .map(function (p) { return [p.lat, p.lng]; });
    if (!pontos.length) { mostrarToast("Nenhum ponto neste mapa ainda."); return; }
    geo.mapa.fitBounds(L.latLngBounds(pontos), { padding: [40, 40], maxZoom: Math.min(18, zoomMax()) });
  }

  async function salvarVisaoPadrao() {
    var mapa = mapaAtual();
    if (!geo.mapa || !ehGeo(mapa)) return;
    var centro = geo.mapa.getCenter().wrap();
    try {
      await enviar("PUT", "/api/mapas/" + mapa.id, {
        centro_lat: arredondar7(centro.lat), centro_lng: arredondar7(centro.lng), zoom: limitarZoom(geo.mapa.getZoom())
      });
      mostrarToast("Visão salva: o mapa “" + mapa.nome + "” vai abrir assim.");
      await carregarMapas(true);
    } catch (e) { mostrarToast("Erro ao salvar a visão: " + e.message, true); }
  }

  // ------------------------------------------ link do Google Maps / coordenadas
  // Mesmo algoritmo de monitor/geo.py (extrair_coordenadas). Casos no README.
  var NUM_COORD = "([-+]?\\d{1,3}(?:\\.\\d+)?)";
  var PADROES_COORD = [
    new RegExp("@" + NUM_COORD + ",\\s*" + NUM_COORD),                       // .../@lat,lng,17z
    new RegExp("!3d" + NUM_COORD + "!4d" + NUM_COORD),                       // pino do lugar
    new RegExp("[?&](?:q|query|ll|sll|center|destination|daddr)=(?:loc:)?\\s*" + NUM_COORD + "\\s*,\\s*" + NUM_COORD),
    new RegExp("^\\s*[(\\[]?\\s*" + NUM_COORD + "\\s*[,;\\s]\\s*" + NUM_COORD + "\\s*[)\\]]?\\s*$")  // lat, lng
  ];

  function extrairCoordenadas(texto) {
    var bruto = String(texto || "").trim();
    if (!bruto || bruto.length > 4096) return null;
    var candidatos = [bruto];
    try {
      var decodificado = decodeURIComponent(bruto.replace(/\+/g, " "));
      if (decodificado !== bruto) candidatos.push(decodificado);
    } catch (e) { /* % malformado: usa so o texto bruto */ }
    for (var i = 0; i < PADROES_COORD.length; i++) {
      for (var j = 0; j < candidatos.length; j++) {
        var achado = PADROES_COORD[i].exec(candidatos[j]);
        if (!achado) continue;
        var lat = parseFloat(achado[1]), lng = parseFloat(achado[2]);
        if (isFinite(lat) && isFinite(lng) && Math.abs(lat) <= 90 && Math.abs(lng) <= 180) {
          return { lat: lat, lng: lng, zoom: zoomDoLink(candidatos[j], lat), nome: nomeDoLink(candidatos[j]) };
        }
      }
    }
    return null;
  }

  function zoomDoLink(texto, lat) {
    var z = /@[-+]?[\d.]+,\s*[-+]?[\d.]+,(\d+(?:\.\d+)?)z/.exec(texto);
    if (z) return limitarZoom(parseFloat(z[1]));
    // Vista de satelite: "3042m" = altura visivel em metros -> zoom aproximado (tela de ~700 px)
    var metros = /@[-+]?[\d.]+,\s*[-+]?[\d.]+,(\d+(?:\.\d+)?)m/.exec(texto);
    if (metros && parseFloat(metros[1]) > 0) {
      return limitarZoom(Math.log(156543.03 * Math.cos(lat * Math.PI / 180) * 700 / parseFloat(metros[1])) / Math.LN2);
    }
    var param = /[?&]z=(\d{1,2})(?:&|$)/.exec(texto);
    return param ? limitarZoom(Number(param[1])) : null;
  }

  function nomeDoLink(texto) {
    var lugar = /\/maps\/place\/([^\/@?]+)/.exec(texto);
    return lugar ? lugar[1].replace(/\+/g, " ").trim().slice(0, 60) : "";
  }

  // --------------------------------------------- modal "novo mapa geografico"
  var modalGeo = { mapa: null, resultados: [] };

  function abrirModalGeo() {
    if (!leafletDisponivel()) { mostrarToast("A biblioteca de mapas não carregou (vendor/leaflet).", true); return; }
    ["geo-nome", "geo-busca", "geo-link", "geo-endereco"].forEach(function (id) { porId(id).value = ""; });
    porId("geo-link-msg").textContent = "";
    porId("geo-resultados").innerHTML = "";
    modalGeo.resultados = [];
    porId("geo-grupo-busca").hidden = config.nominatim_ativo === false;
    porId("modal-geo").classList.add("mostrar");

    var inicio = { centro: [-14.235, -51.925], zoom: 4 };   // Brasil inteiro
    if (geo.mapa && ehGeo(mapaAtual())) {
      var c = geo.mapa.getCenter();
      inicio = { centro: [c.lat, c.lng], zoom: geo.mapa.getZoom() };
    } else if (Array.isArray(config.mapa_centro_padrao) && config.mapa_centro_padrao.length === 2) {
      inicio = { centro: config.mapa_centro_padrao, zoom: 16 };
    }
    if (!modalGeo.mapa) {
      modalGeo.mapa = L.map("geo-minimapa", { center: inicio.centro, zoom: inicio.zoom, minZoom: 1, maxZoom: zoomMax() });
      criarCamadaTiles().addTo(modalGeo.mapa);
      modalGeo.mapa.on("moveend", atualizarCentroModal);
    } else {
      modalGeo.mapa.invalidateSize({ pan: false });
      modalGeo.mapa.setView(inicio.centro, inicio.zoom, { animate: false });
    }
    atualizarCentroModal();
    porId(config.nominatim_ativo === false ? "geo-nome" : "geo-busca").focus();
  }

  function atualizarCentroModal() {
    if (!modalGeo.mapa) return;
    var c = modalGeo.mapa.getCenter().wrap();
    porId("geo-centro").textContent = "Centro (mira): " + c.lat.toFixed(6) + ", " + c.lng.toFixed(6) +
      " · zoom " + modalGeo.mapa.getZoom() + " — arraste e dê zoom para ajustar.";
  }

  async function buscarEndereco() {
    var texto = porId("geo-busca").value.trim();
    var lista = porId("geo-resultados");
    if (texto.length < 3) { mostrarToast("Digite pelo menos 3 caracteres.", true); return; }
    var botao = porId("geo-buscar");
    if (botao.disabled) return;
    botao.disabled = true;
    lista.innerHTML = '<li class="vazio">Buscando...</li>';
    try {
      var resposta = await fetch("/api/geocodificar?q=" + encodeURIComponent(texto),
        { cache: "no-store", credentials: "same-origin" });
      var dados = null;
      try { dados = await resposta.json(); } catch (e) { /* sem corpo */ }
      if (!resposta.ok) throw new Error((dados && dados.erro) || ("HTTP " + resposta.status));
      modalGeo.resultados = Array.isArray(dados) ? dados : [];
      lista.innerHTML = modalGeo.resultados.map(function (r, i) {
        return '<li data-i="' + i + '"><b>' + escapar(r.nome) + "</b><small>" +
          escapar((r.tipo ? r.tipo + " · " : "") + Number(r.lat).toFixed(5) + ", " + Number(r.lng).toFixed(5)) +
          "</small></li>";
      }).join("") || '<li class="vazio">Nada encontrado. Tente outro termo ou cole o link do Google Maps.</li>';
    } catch (e) {
      lista.innerHTML = '<li class="vazio erro">' + escapar(e.message) + "</li>";
    } finally {
      botao.disabled = false;
    }
  }

  async function salvarMapaGeo() {
    var nome = porId("geo-nome").value.trim();
    if (!nome) { mostrarToast("Dê um nome ao mapa (ex.: Reserva do Paiva).", true); porId("geo-nome").focus(); return; }
    if (!modalGeo.mapa) return;
    var centro = modalGeo.mapa.getCenter().wrap();
    var botao = porId("geo-salvar");
    botao.disabled = true;
    try {
      var r = await enviar("POST", "/api/mapas", {
        tipo: "osm", nome: nome, centro_lat: arredondar7(centro.lat), centro_lng: arredondar7(centro.lng),
        zoom: limitarZoom(modalGeo.mapa.getZoom()), endereco: porId("geo-endereco").value.trim()
      });
      fecharModal("modal-geo");
      mapaAtualId = r.id;
      try { localStorage.setItem("monitor-mapa", String(r.id)); } catch (e) { /* ignora */ }
      await carregarMapas(true);
      mostrarToast("Mapa criado. Clique em “Editar posições” para colocar câmeras e equipamentos.");
    } catch (e) {
      mostrarToast("Erro ao criar o mapa: " + e.message, true);
    } finally {
      botao.disabled = false;
    }
  }

  function configurarModalGeo() {
    porId("geo-buscar").addEventListener("click", buscarEndereco);
    porId("geo-busca").addEventListener("keydown", function (e) {
      // So busca ao confirmar (Enter ou botao): a politica do Nominatim proibe autocompletar
      if (e.key === "Enter") { e.preventDefault(); buscarEndereco(); }
    });
    porId("geo-resultados").addEventListener("click", function (e) {
      var li = e.target.closest("li[data-i]");
      var r = li ? modalGeo.resultados[Number(li.getAttribute("data-i"))] : null;
      if (!r || !modalGeo.mapa) return;
      modalGeo.mapa.setView([r.lat, r.lng], limitarZoom(17));
      porId("geo-endereco").value = String(r.nome || "").slice(0, 200);
      if (!porId("geo-nome").value.trim()) porId("geo-nome").value = String(r.nome || "").split(",")[0].trim().slice(0, 60);
      porId("geo-resultados").querySelectorAll("li").forEach(function (item) {
        item.classList.toggle("selecionado", item === li);
      });
    });
    porId("geo-link").addEventListener("input", function () {
      var texto = this.value.trim();
      var msg = porId("geo-link-msg");
      msg.className = "dica-campo";
      if (!texto) { msg.textContent = ""; return; }
      var r = extrairCoordenadas(texto);
      if (r && modalGeo.mapa) {
        modalGeo.mapa.setView([r.lat, r.lng], r.zoom || limitarZoom(17));
        if (r.nome && !porId("geo-nome").value.trim()) porId("geo-nome").value = r.nome;
        msg.textContent = "✔ Coordenadas reconhecidas: " + r.lat + ", " + r.lng;
        msg.classList.add("ok");
      } else if (/goo\.gl|maps\.app/i.test(texto)) {
        msg.textContent = "Link curto não traz coordenadas: abra-o no navegador e copie o endereço completo da barra (com @lat,lng).";
        msg.classList.add("erro");
      } else {
        msg.textContent = "Não reconheci coordenadas. Ex.: link com “@-8.2861218,-34.9487207” ou “-8.2861218, -34.9487207”.";
        msg.classList.add("erro");
      }
    });
    porId("geo-salvar").addEventListener("click", salvarMapaGeo);
  }

  // ------------------------------------------------------ eventos do mapa
  function configurarMapa() {
    var palco = porId("mapa-palco");
    var arrastando = null;
    var menu = porId("menu-novo-mapa");

    porId("select-mapa").addEventListener("change", function () {
      mapaAtualId = Number(this.value);
      selecionadoParaMapa = null;
      try { localStorage.setItem("monitor-mapa", String(mapaAtualId)); } catch (e) { /* ignora */ }
      carregarMapas(true);
    });
    porId("btn-mapa-editar").addEventListener("click", function () { alternarEdicaoMapa(); });

    // Menu "Novo mapa": planta (imagem) ou mapa geografico (OpenStreetMap)
    function abrirMenuNovo(abrir) {
      menu.hidden = !abrir;
      porId("btn-mapa-nova").setAttribute("aria-expanded", abrir ? "true" : "false");
    }
    porId("btn-mapa-nova").addEventListener("click", function () { abrirMenuNovo(menu.hidden); });
    menu.addEventListener("click", function (e) {
      var item = e.target.closest("[data-novo]");
      if (!item) return;
      abrirMenuNovo(false);
      if (item.getAttribute("data-novo") === "osm") abrirModalGeo(); else novaPlanta();
    });
    document.addEventListener("click", function (e) {
      if (!menu.hidden && !e.target.closest(".menu-novo")) abrirMenuNovo(false);
    });
    document.addEventListener("keydown", function (e) { if (e.key === "Escape") abrirMenuNovo(false); });

    function novaPlanta() { porId("arquivo-planta").click(); }
    porId("btn-mapa-nova-2").addEventListener("click", novaPlanta);
    porId("btn-mapa-geo-2").addEventListener("click", abrirModalGeo);
    porId("arquivo-planta").addEventListener("change", async function () {
      var arquivo = this.files[0];
      this.value = "";
      if (!arquivo) return;
      var nome = window.prompt("Nome da planta (ex: Térreo, Bloco B):", arquivo.name.replace(/\.[^.]+$/, ""));
      if (nome === null) return;
      try {
        var r = await enviar("POST", "/api/mapas?nome=" + encodeURIComponent(nome || "Planta"),
          arquivo, arquivo.type || "application/octet-stream");
        mapaAtualId = r.id;
        try { localStorage.setItem("monitor-mapa", String(r.id)); } catch (e) { /* ignora */ }
        await carregarMapas(true);
        mostrarToast("Planta enviada. Clique em “Editar posições” para posicionar os dispositivos.");
      } catch (e) { mostrarToast("Erro ao enviar planta: " + e.message, true); }
    });
    porId("btn-mapa-renomear").addEventListener("click", async function () {
      var mapa = mapaAtual();
      if (!mapa) return;
      var nome = window.prompt("Novo nome do mapa:", mapa.nome);
      if (!nome) return;
      try { await enviar("PUT", "/api/mapas/" + mapa.id, { nome: nome }); await carregarMapas(true); }
      catch (e) { mostrarToast("Erro: " + e.message, true); }
    });
    porId("btn-mapa-excluir").addEventListener("click", async function () {
      var mapa = mapaAtual();
      if (!mapa) return;
      if (!window.confirm("Excluir o mapa “" + mapa.nome + "” e tirar seus " + mapa.pontos.length +
          " pontos? (Os dispositivos continuam cadastrados e nos outros mapas.)")) return;
      try { await enviar("DELETE", "/api/mapas/" + mapa.id); mapaAtualId = null; await carregarMapas(false); }
      catch (e) { mostrarToast("Erro: " + e.message, true); }
    });
    porId("btn-geo-enquadrar").addEventListener("click", enquadrarPontos);
    porId("btn-geo-salvar-visao").addEventListener("click", salvarVisaoPadrao);

    porId("mapa-busca").addEventListener("input", renderizarListaMapa);
    porId("mapa-so-cameras").addEventListener("change", renderizarListaMapa);
    porId("mapa-lista").addEventListener("click", function (e) {
      var li = e.target.closest("li[data-ip]");
      if (!li) return;
      selecionadoParaMapa = li.getAttribute("data-ip");
      renderizarListaMapa();
      var d = porIp[selecionadoParaMapa] || { ip: selecionadoParaMapa };
      mostrarToast("Agora clique " + (ehGeo(mapaAtual()) ? "no mapa" : "na planta") + " onde fica " + (d.nome || d.ip));
    });

    // Clique na planta (modo edicao): posiciona o selecionado
    porId("mapa-imagem").addEventListener("click", function (e) {
      if (!editandoMapa || !selecionadoParaMapa) return;
      var pos = posicaoRelativa(e);
      var ip = selecionadoParaMapa;
      selecionadoParaMapa = null;
      salvarPonto(ip, { x: pos.x, y: pos.y });
    });

    // Pontos da planta: clique (ver/remover) e arrastar (mover)
    palco.addEventListener("pointerdown", function (e) {
      var ponto = e.target.closest(".ponto-mapa");
      if (!ponto || !editandoMapa) return;
      e.preventDefault();
      ponto.setPointerCapture(e.pointerId);
      arrastando = { el: ponto, ip: ponto.getAttribute("data-ip"), moveu: false, x0: e.clientX, y0: e.clientY };
    });
    palco.addEventListener("pointermove", function (e) {
      if (!arrastando) return;
      if (Math.abs(e.clientX - arrastando.x0) + Math.abs(e.clientY - arrastando.y0) > 4) arrastando.moveu = true;
      if (!arrastando.moveu) return;
      var pos = posicaoRelativa(e);
      arrastando.el.style.left = pos.x + "%";
      arrastando.el.style.top = pos.y + "%";
      arrastando.pos = pos;
    });
    palco.addEventListener("pointerup", function () {
      if (!arrastando) return;
      var a = arrastando;
      arrastando = null;
      if (a.moveu && a.pos) {
        salvarPonto(a.ip, { x: a.pos.x, y: a.pos.y });
      } else {
        var d = porIp[a.ip] || { ip: a.ip };
        if (window.confirm("Tirar “" + (d.nome || d.ip) + "” deste mapa?")) removerPonto(a.ip, mapaAtualId);
      }
    });
    palco.addEventListener("click", function (e) {
      var ponto = e.target.closest(".ponto-mapa");
      if (!ponto || editandoMapa) return;
      abrirDetalhes(ponto.getAttribute("data-ip"));
    });

    configurarModalGeo();
  }

  // ---------------------------------------------- detalhes / snapshot
  // sessao muda a cada abertura/fechamento: resposta de uma sessao antiga e ignorada
  var snapshot = { ip: null, timer: null, url: null, pausado: false, carregando: false, sessao: 0 };

  function abrirDetalhes(ip) {
    var d = porIp[ip];
    if (!d) return;
    var s = situacao(d);
    porId("camera-titulo").textContent = (ICONE_TIPO[d.tipo || ""] || "") + " " + (d.nome || d.ip);
    porId("camera-info").innerHTML =
      '<span class="badge ' + s + '">' + escapar(s.toUpperCase()) + "</span>" +
      "<span><b>IP:</b> " + escapar(d.ip) + "</span>" +
      "<span><b>Tipo:</b> " + escapar(NOME_TIPO[d.tipo || ""]) + "</span>" +
      "<span><b>Latência:</b> " + (d.status === "online" ? Number(d.latencia || 0).toFixed(1) + " ms" : "--") + "</span>" +
      "<span><b>Último visto:</b> " + escapar(d.ultimo_visto || "--") + "</span>" +
      (d.mac ? "<span><b>MAC:</b> " + escapar(d.mac) + "</span>" : "");
    var web = porId("camera-web");
    web.href = "http://" + d.ip + "/";
    web.title = "Abre a interface da câmera (de fora da empresa, só funciona pela VPN)";
    porId("camera-editar").setAttribute("data-ip", d.ip);

    var mostrarImagem = ehCamera(d) && d.bloqueado != 1;
    porId("camera-quadro").hidden = !mostrarImagem;
    porId("camera-pausar").hidden = !mostrarImagem;
    porId("modal-camera").classList.add("mostrar");
    pararSnapshot();
    if (mostrarImagem) {
      snapshot.ip = d.ip;
      snapshot.pausado = false;
      porId("camera-pausar").textContent = "⏸ Pausar";
      porId("camera-imagem").removeAttribute("src");
      porId("camera-imagem").hidden = true;
      porId("camera-msg").hidden = false;
      porId("camera-msg").textContent = s === "offline"
        ? "Câmera offline — tentando mesmo assim..." : "Carregando imagem...";
      atualizarSnapshot();
    }
  }

  async function atualizarSnapshot() {
    if (!snapshot.ip || snapshot.carregando) return;
    var ip = snapshot.ip, sessao = snapshot.sessao;
    snapshot.carregando = true;
    try {
      var resposta = await fetch("/api/camera/" + encodeURIComponent(ip) + "/snapshot",
        { cache: "no-store", credentials: "same-origin" });
      if (snapshot.sessao !== sessao) return;
      if (!resposta.ok) {
        var erro = {};
        try { erro = await resposta.json(); } catch (e) { /* ignora */ }
        throw new Error(erro.erro || ("HTTP " + resposta.status));
      }
      var blob = await resposta.blob();
      if (snapshot.sessao !== sessao) return;
      var url = URL.createObjectURL(blob);
      porId("camera-imagem").src = url;
      porId("camera-imagem").hidden = false;
      if (snapshot.url) URL.revokeObjectURL(snapshot.url);
      snapshot.url = url;
      porId("camera-msg").hidden = true;
    } catch (e) {
      if (snapshot.sessao !== sessao) return;
      porId("camera-msg").hidden = false;
      porId("camera-msg").textContent = "Sem imagem: " + e.message;
    } finally {
      if (snapshot.sessao === sessao) {
        snapshot.carregando = false;
        if (!snapshot.pausado) {
          snapshot.timer = setTimeout(atualizarSnapshot, document.hidden ? 5000 : INTERVALO_SNAPSHOT);
        }
      }
    }
  }

  function pararSnapshot() {
    clearTimeout(snapshot.timer);
    snapshot.ip = null;
    snapshot.sessao += 1;
    snapshot.carregando = false;
    if (snapshot.url) { URL.revokeObjectURL(snapshot.url); snapshot.url = null; }
  }

  // ------------------------------------------------------------ modais
  function fecharModal(id) {
    porId(id).classList.remove("mostrar");
    if (id === "modal-camera") pararSnapshot();
  }

  var modoCriacao = false;

  function abrirModalEditar(ip) {
    var d = ip ? porIp[ip] : null;
    modoCriacao = !d;
    porId("modal-titulo").textContent = modoCriacao ? "Adicionar dispositivo" : "Editar dispositivo";
    porId("edit-ip").value = d ? d.ip : "";
    porId("edit-ip").readOnly = !modoCriacao;
    porId("edit-nome").value = d ? (d.nome || "") : "";
    porId("edit-mac").value = d ? (d.mac || "") : "";
    porId("edit-tipo").value = d ? (d.tipo || "") : "camera";
    porId("edit-portas").value = d ? (d.portas || "") : "554,80";
    porId("edit-limite").value = d && d.limite_latencia ? d.limite_latencia : "";
    porId("edit-snapshot").value = d ? (d.snapshot_url || "") : "";
    porId("edit-cam-usuario").value = d ? (d.camera_usuario || "") : "";
    porId("edit-cam-senha").value = "";
    porId("edit-cam-senha").placeholder = d && d.tem_senha_camera ? "•••••• (deixe vazio para manter)" : "senha (opcional)";
    porId("edit-limpar-senha").checked = false;
    porId("edit-silenciado").checked = d ? d.silenciado == 1 : false;
    porId("edit-manual").checked = d ? d.manual == 1 : true;
    porId("edit-bloqueado").checked = d ? d.bloqueado == 1 : false;
    porId("modal-excluir").hidden = modoCriacao;
    atualizarGrupoCamera();
    porId("modal-editar").classList.add("mostrar");
    (modoCriacao ? porId("edit-ip") : porId("edit-nome")).focus();
  }

  function atualizarGrupoCamera() {
    var tipo = porId("edit-tipo").value;
    porId("grupo-camera").hidden = !(tipo === "camera" || tipo === "nvr");
  }

  async function salvarDispositivo() {
    var ip = porId("edit-ip").value.trim();
    var dados = {
      nome: porId("edit-nome").value,
      mac: porId("edit-mac").value,
      tipo: porId("edit-tipo").value,
      portas: porId("edit-portas").value,
      limite_latencia: porId("edit-limite").value.trim(),
      snapshot_url: porId("edit-snapshot").value,
      camera_usuario: porId("edit-cam-usuario").value,
      silenciado: porId("edit-silenciado").checked,
      manual: porId("edit-manual").checked,
      bloqueado: porId("edit-bloqueado").checked
    };
    if (porId("edit-cam-senha").value) dados.camera_senha = porId("edit-cam-senha").value;
    if (porId("edit-limpar-senha").checked) { dados.limpar_senha_camera = true; dados.camera_usuario = ""; }
    try {
      if (modoCriacao) {
        dados.ip = ip;
        await enviar("POST", "/api/dispositivos", dados);
      } else {
        await enviar("PUT", "/api/dispositivos/" + encodeURIComponent(ip), dados);
      }
      fecharModal("modal-editar");
      mostrarToast("Dispositivo salvo: " + ip);
      recarregar();
    } catch (e) { mostrarToast("Erro ao salvar: " + e.message, true); }
  }

  async function excluirDispositivo() {
    var ip = porId("edit-ip").value;
    if (!window.confirm("Excluir " + ip + " do monitor? O histórico de eventos continua guardado. " +
        "Se ele estiver na rede, será redescoberto na próxima varredura (use Bloquear para ignorar).")) return;
    try {
      await enviar("DELETE", "/api/dispositivos/" + encodeURIComponent(ip));
      fecharModal("modal-editar");
      mostrarToast("Dispositivo excluído: " + ip);
      recarregar();
    } catch (e) { mostrarToast("Erro: " + e.message, true); }
  }

  async function alternarBloqueio(ip) {
    var d = porIp[ip];
    if (!d) return;
    var bloquear = d.bloqueado != 1;
    try {
      await enviar("PUT", "/api/dispositivos/" + encodeURIComponent(ip), { bloqueado: bloquear });
      mostrarToast((bloquear ? "Bloqueado: " : "Desbloqueado: ") + ip);
      recarregar();
    } catch (e) { mostrarToast("Erro: " + e.message, true); }
  }

  // ----------------------------------------------------- configuracoes
  var configOriginal = {};   // chave -> valor exibido ao abrir: so vai o que mudou
  var configOpcoes = {};     // chave -> redes/unidades deste computador, para marcar

  function formatarBytes(valor) {
    var nomes = ["B", "KiB", "MiB", "GiB", "TiB"], i = 0;
    valor = Number(valor) || 0;
    while (valor >= 1024 && i < nomes.length - 1) { valor /= 1024; i++; }
    return (i ? valor.toFixed(1) : String(valor)) + " " + nomes[i];
  }

  function itensLista(texto) {
    return String(texto || "").split(",").map(function (s) { return s.trim(); }).filter(Boolean);
  }

  // "c:" e "C:\" sao a mesma unidade
  function mesmoItem(a, b) {
    function normal(s) { return String(s).toLowerCase().replace(/[\\/]+$/, ""); }
    return normal(a) === normal(b);
  }

  function opcoesConfig(c) {
    var lista = configOpcoes[c.chave];
    if (!Array.isArray(lista) || !lista.length) return "";
    var atuais = itensLista(c.valor), redes = c.chave === "REDES";
    return '<div class="cfg-opcoes"><div class="cfg-opcoes-topo"><small>' +
      (redes ? "Redes deste computador" : "Unidades deste computador") + " (" + lista.length + ")</small>" +
      (!redes && lista.length > 1
        ? '<button type="button" class="cfg-marcar" data-marcar-todas="' + c.chave + '">Marcar todas</button>' : "") +
      "</div>" + lista.map(function (o) {
        var detalhe = redes ? "IP " + o.ip + " · " + o.adaptador + (o.principal ? " (principal)" : "")
          : formatarBytes(o.total);
        var marcado = atuais.some(function (a) { return mesmoItem(a, o.valor); });
        return '<label class="cfg-opcao"><input type="checkbox" data-opcao="' + c.chave + '" value="' +
          escapar(o.valor) + '"' + (marcado ? " checked" : "") + "><b>" + escapar(o.valor) + "</b><small>" +
          escapar(detalhe) + "</small></label>";
      }).join("") + "</div>";
  }

  // Marcar uma opcao reescreve o campo de texto; o que foi digitado a mais continua no fim
  function aplicarOpcoes(chave) {
    var campo = porId("cfg-" + chave);
    var caixas = Array.prototype.slice.call(porId("form-config").querySelectorAll('[data-opcao="' + chave + '"]'));
    var digitados = itensLista(campo.value).filter(function (a) {
      return !caixas.some(function (el) { return mesmoItem(a, el.value); });
    });
    campo.value = caixas.filter(function (el) { return el.checked; })
      .map(function (el) { return el.value; }).concat(digitados).join(",");
  }

  function sincronizarOpcoes(chave) {
    var atuais = itensLista(porId("cfg-" + chave).value);
    porId("form-config").querySelectorAll('[data-opcao="' + chave + '"]').forEach(function (el) {
      el.checked = atuais.some(function (a) { return mesmoItem(a, el.value); });
    });
  }

  function campoConfig(c) {
    var id = "cfg-" + c.chave;
    var ajuda = c.ajuda ? '<small class="dica-campo">' + escapar(c.ajuda) + "</small>" : "";
    if (c.tipo === "sim_nao") {
      return '<div class="campo-form checkbox"><input type="checkbox" id="' + id + '" data-cfg="' + c.chave + '"' +
        (c.valor === "1" ? " checked" : "") + '><label for="' + id + '">' + escapar(c.rotulo) + "</label></div>";
    }
    var atributos = c.tipo === "numero" ? ' type="number" step="any" min="' + c.min + '" max="' + c.max + '"'
      : c.tipo === "segredo" ? ' type="password" autocomplete="new-password"' : ' type="text"';
    return '<div class="campo-form"><label for="' + id + '">' + escapar(c.rotulo) + "</label><input" + atributos +
      ' id="' + id + '" data-cfg="' + c.chave + '" value="' + escapar(c.valor || "") + '" placeholder="' +
      (c.definido ? "•••••• (deixe vazio para manter)" : "") + '">' + ajuda + opcoesConfig(c) +
      (c.tipo === "segredo" && c.definido && c.chave !== "DASH_PASS"
        ? '<label class="cfg-apagar"><input type="checkbox" data-apagar="' + c.chave + '"> Apagar o valor salvo</label>' : "") +
      "</div>";
  }

  async function abrirConfiguracoes() {
    var dados;
    try { dados = await buscar("/api/configuracoes"); }
    catch (e) { mostrarToast("Erro ao abrir as configurações: " + e.message, true); return; }
    configOriginal = {};
    configOpcoes = dados.opcoes || {};
    porId("form-config").innerHTML = dados.grupos.map(function (g, i) {
      g.campos.forEach(function (c) { configOriginal[c.chave] = c.tipo === "segredo" ? "" : c.valor; });
      return '<details class="cfg-grupo"' + (i === 0 ? " open" : "") + "><summary>" + escapar(g.nome) + "</summary>" +
        g.campos.map(campoConfig).join("") +
        (g.campos.some(function (c) { return c.chave === "DASH_PASS"; })
          ? '<div class="campo-form"><label for="cfg-senha-atual">Senha atual</label>' +
            '<input type="password" id="cfg-senha-atual" autocomplete="current-password">' +
            '<small class="dica-campo">Só para mudar o usuário ou a senha</small></div>' : "") + "</details>";
    }).join("");
    porId("config-msg").textContent = "";
    porId("config-msg").classList.remove("erro");
    porId("modal-config").classList.add("mostrar");
  }

  async function salvarConfiguracoes() {
    var valores = {}, msg = porId("config-msg"), botao = porId("config-salvar");
    porId("form-config").querySelectorAll("[data-cfg]").forEach(function (el) {
      var chave = el.getAttribute("data-cfg");
      var valor = el.type === "checkbox" ? (el.checked ? "1" : "0") : el.value;
      if (valor !== configOriginal[chave]) valores[chave] = valor;
    });
    porId("form-config").querySelectorAll("[data-apagar]:checked").forEach(function (el) {
      valores[el.getAttribute("data-apagar")] = "";
    });
    msg.classList.remove("erro");
    if (!Object.keys(valores).length) { msg.textContent = "Nada foi alterado."; return; }
    botao.disabled = true;
    try {
      var r = await enviar("PUT", "/api/configuracoes", { valores: valores, senha_atual: porId("cfg-senha-atual").value });
      if (r.reiniciar) {
        await abrirConfiguracoes();
        msg.textContent = "Salvo. A porta e o endereço mudam quando o serviço do painel for reiniciado.";
      } else {
        msg.textContent = "Salvo. Recarregando...";
        setTimeout(function () { window.location.reload(); }, 1000);
      }
    } catch (e) {
      msg.textContent = e.message;
      msg.classList.add("erro");
    } finally { botao.disabled = false; }
  }

  // -------------------------------------------------------------- ciclo
  // A cada 5 s so vao as metricas do servidor e o sinal do agente. A rede (dispositivos,
  // eventos, mapas, discos, latencia) e buscada quando ha varredura nova, depois de uma
  // edicao ou, por garantia, a cada minuto.
  var ciclo = { varredura: null, completoEm: 0, emCurso: false, repetir: false };

  function recarregar() { return atualizar(true); }

  async function atualizar(tudo) {
    if (ciclo.emCurso) { ciclo.repetir = ciclo.repetir || tudo; return; }
    ciclo.emCurso = true;
    try { await umCiclo(tudo); } finally { ciclo.emCurso = false; }
    if (ciclo.repetir) { ciclo.repetir = false; await atualizar(true); }
  }

  async function umCiclo(tudo) {
    var ok = true, agente = null;
    try { agente = await buscar("/api/agente"); } catch (e) { ok = false; }
    if (tudo || !agente || agente.ultima_varredura !== ciclo.varredura || Date.now() - ciclo.completoEm > 60000) {
      if (await buscarRede()) {
        ciclo.varredura = agente && agente.ultima_varredura;
        ciclo.completoEm = Date.now();
      } else ok = false;
    }
    try { atualizarMetricas(await buscar("/api/metricas")); } catch (e) { ok = false; }
    atualizarStatus(ok, agente);
  }

  async function buscarRede() {
    var ok = true;
    try {
      todos = await buscar("/api/dispositivos");
      porIp = {};
      todos.forEach(function (d) { porIp[d.ip] = d; });
      renderizarDispositivos();
      atualizarSelectLatencia();
      // Os pontos mudam de IP junto com o dispositivo; durante a edicao, nao recarrega
      if (editandoMapa) renderizarMapa(); else await carregarMapas(true);
    } catch (e) { ok = false; }
    try { atualizarEventos(await buscar("/api/eventos")); } catch (e) { ok = false; }
    try { atualizarDiscos(await buscar("/api/discos")); } catch (e) { /* opcional */ }
    if (porId("select-latencia-ip").value) await carregarLatencia();
    return ok;
  }

  function aplicarTema() {
    document.documentElement.classList.toggle("escuro", temaEscuro);
    document.documentElement.classList.toggle("claro", !temaEscuro);
    porId("btn-tema").textContent = temaEscuro ? "🌙" : "☀️";
  }

  document.addEventListener("DOMContentLoaded", async function () {
    try { temaEscuro = localStorage.getItem("monitor-tema") !== "claro"; } catch (e) { /* ignora */ }
    aplicarTema();
    porId("btn-tema").addEventListener("click", function () {
      temaEscuro = !temaEscuro;
      aplicarTema();
      try { localStorage.setItem("monitor-tema", temaEscuro ? "escuro" : "claro"); } catch (e) { /* ignora */ }
    });

    // Filtros e busca (renderizam do cache, sem nova requisicao)
    document.querySelectorAll("[data-filtro]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        document.querySelectorAll("[data-filtro]").forEach(function (b) { b.classList.remove("ativo"); });
        btn.classList.add("ativo");
        filtroAtual = btn.getAttribute("data-filtro");
        renderizarDispositivos();
      });
    });
    porId("busca-dispositivo").addEventListener("input", renderizarDispositivos);

    // Acoes da tabela (delegacao: nada de onclick inline)
    porId("corpo-dispositivos").addEventListener("click", function (e) {
      var alvo = e.target.closest("[data-acao], [data-copiar]");
      if (!alvo) return;
      var acao = alvo.getAttribute("data-acao");
      var ip = alvo.getAttribute("data-ip");
      if (acao === "editar") abrirModalEditar(ip);
      else if (acao === "bloquear") alternarBloqueio(ip);
      else if (acao === "ver") abrirDetalhes(ip);
      else if (alvo.getAttribute("data-copiar")) copiar(alvo.getAttribute("data-copiar"));
    });
    porId("btn-adicionar").addEventListener("click", function () { abrirModalEditar(null); });

    // Latencia
    porId("select-latencia-ip").addEventListener("change", carregarLatencia);
    document.querySelectorAll("[data-horas]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        document.querySelectorAll("[data-horas]").forEach(function (b) { b.classList.remove("ativo"); });
        btn.classList.add("ativo");
        janelaLatenciaHoras = Number(btn.getAttribute("data-horas"));
        carregarLatencia();
      });
    });

    // Modais
    document.querySelectorAll("[data-fechar]").forEach(function (btn) {
      btn.addEventListener("click", function () { fecharModal(btn.getAttribute("data-fechar")); });
    });
    ["modal-editar", "modal-camera", "modal-geo", "modal-config"].forEach(function (id) {
      porId(id).addEventListener("click", function (e) { if (e.target === porId(id)) fecharModal(id); });
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape") { fecharModal("modal-editar"); fecharModal("modal-camera"); fecharModal("modal-geo"); fecharModal("modal-config"); }
    });
    porId("btn-config").addEventListener("click", abrirConfiguracoes);
    porId("config-salvar").addEventListener("click", salvarConfiguracoes);
    porId("form-config").addEventListener("submit", function (e) { e.preventDefault(); salvarConfiguracoes(); });
    porId("form-config").addEventListener("change", function (e) {
      var chave = e.target.getAttribute("data-opcao");
      if (chave) aplicarOpcoes(chave);
    });
    porId("form-config").addEventListener("input", function (e) {
      var chave = e.target.getAttribute("data-cfg");
      if (chave && configOpcoes[chave]) sincronizarOpcoes(chave);
    });
    porId("form-config").addEventListener("click", function (e) {
      var chave = e.target.getAttribute("data-marcar-todas");
      if (!chave) return;
      porId("form-config").querySelectorAll('[data-opcao="' + chave + '"]').forEach(function (el) { el.checked = true; });
      aplicarOpcoes(chave);
    });
    porId("modal-salvar").addEventListener("click", salvarDispositivo);
    porId("modal-excluir").addEventListener("click", excluirDispositivo);
    porId("edit-tipo").addEventListener("change", atualizarGrupoCamera);
    porId("camera-editar").addEventListener("click", function () {
      var ip = this.getAttribute("data-ip");
      fecharModal("modal-camera");
      abrirModalEditar(ip);
    });
    porId("camera-pausar").addEventListener("click", function () {
      snapshot.pausado = !snapshot.pausado;
      this.textContent = snapshot.pausado ? "▶ Continuar" : "⏸ Pausar";
      if (!snapshot.pausado) atualizarSnapshot(); else clearTimeout(snapshot.timer);
    });

    try {
      var cfg = await buscar("/api/config");
      config = Object.assign(config, cfg);
      porId("redes-monitoradas").textContent = (cfg.redes || []).join(", ");
    } catch (e) { /* usa padrao */ }
    porId("edit-tipo").innerHTML = '<option value="">—</option>' + config.tipos.map(function (t) {
      return '<option value="' + escapar(t) + '">' + escapar((ICONE_TIPO[t] || "") + " " + (NOME_TIPO[t] || t)) + "</option>";
    }).join("");

    configurarMapa();
    await recarregar();
    setInterval(function () { if (!document.hidden) atualizar(false); }, INTERVALO);
    document.addEventListener("visibilitychange", function () { if (!document.hidden) atualizar(false); });
    var redesenho = null;
    window.addEventListener("resize", function () {
      clearTimeout(redesenho);
      redesenho = setTimeout(function () {
        if (ultimoGrafico) desenharGrafico(ultimoGrafico.dados, ultimoGrafico.limite);
      }, 150);
    });
  });
})();
