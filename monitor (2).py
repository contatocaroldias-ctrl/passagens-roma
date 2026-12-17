"""Monitor de passagens: Goiânia e Brasília -> Roma (FCO), só ida, 2 adultos,
LATAM, janeiro e fevereiro de 2027.

Roda de hora em hora no GitHub Actions. Não usa IA nem serviço pago.
Para mudar metas ou datas, edite o bloco "AJUSTES".
"""
import json
import os
import random
import re
import statistics
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fast_flights import FlightQuery, Passengers, create_query
from fast_flights.exceptions import FlightsNotFound
from fast_flights.fetcher import URL as URL_GOOGLE_VOOS
from fast_flights.parser import parse_js
from primp import Client
from selectolax.lexbor import LexborHTMLParser

# ---------------- AJUSTES ----------------
ORIGENS = ("GYN", "BSB")
DESTINO = "FCO"
INICIO, FIM = date(2027, 1, 1), date(2027, 2, 28)
ADULTOS = 2
META_PESSOA = 2900
META_TOTAL = META_PESSOA * ADULTOS
FAIXA_PROXIMA = 1.15        # até 15% acima da meta = "acompanhável"
QUEDA_ALERTA = 0.03         # repete um alerta só se cair mais 3%
QUEDA_RECORDE = 0.05        # avisa novo menor preço se cair 5%
DATAS_BARATAS = 10          # por origem: as mais baratas, revistas toda hora
DATAS_RODIZIO = 17          # por origem: rodízio das demais (todas em ~3 h)
FALHAS_PARA_DESISTIR = 8    # falhas seguidas: para e tenta na próxima hora
PAUSA = (1.0, 2.5)          # segundos entre buscas
VALIDADE_HORAS = 6          # preço mais velho que isso não conta como atual
# -----------------------------------------

FUSO = ZoneInfo("America/Sao_Paulo")
ARQUIVO = Path(__file__).parent / "docs" / "dados.json"
NOMES = {"GYN": "Goiânia", "BSB": "Brasília"}
DIAS = ["seg", "ter", "qua", "qui", "sex", "sáb", "dom"]


# ---------- busca ----------
# Cookies de "aceito" do Google: sem eles, o Google pode mostrar uma página de
# consentimento no lugar dos voos.
COOKIES_GOOGLE = {"SOCS": "CAESEwgDEgk0ODE3Nzk3MjQaAmVuIAEaBgiA_LyaBg", "CONSENT": "YES+"}
TENTATIVAS = 3  # o Google às vezes mostra "Verifying..." no lugar dos voos: tenta de novo
_diagnosticos = set()


class BuscaFalhou(Exception):
    """A página do Google não veio como esperado. A mensagem diz o que veio."""


class PaginaDeVerificacao(BuscaFalhou):
    """O Google mostrou a página de verificação em vez dos voos. Vale tentar de novo."""


def _texto_visivel(html):
    html = re.sub(r"(?is)<(script|style).*?</\1>", " ", html)
    return re.sub(r"\s+", " ", re.sub(r"(?s)<[^>]+>", " ", html)).strip()


def _diagnosticar(chave, texto):
    if chave not in _diagnosticos:  # cada tipo de aviso aparece uma vez por rodada
        _diagnosticos.add(chave)
        print(texto)


def _descrever(resposta, html, causa):
    titulo = re.search(r"(?is)<title[^>]*>(.*?)</title>", html)
    titulo = re.sub(r"\s+", " ", titulo.group(1)).strip()[:80] if titulo else "sem título"
    _diagnosticar(f"trecho-{titulo}", "Trecho da página recebida: " + _texto_visivel(html)[:400])
    site = urllib.parse.urlparse(str(resposta.url)).netloc
    return (f"HTTP {resposta.status_code}, site {site}, título '{titulo}', "
            f"{len(html)} caracteres, {'com' if 'ds:1' in html else 'sem'} dados de voos ({causa})")


def _resultados_vazios(js):
    """True se a página é uma busca válida em que o Google não achou voos para o filtro."""
    try:
        bloco = json.loads(js.split("data:", 1)[1].rsplit(",", 1)[0])[3]
        return not bloco or not bloco[0]
    except Exception:
        return False  # formato desconhecido: tratar como falha de verdade


def _ler_pagina(resposta, html):
    script = LexborHTMLParser(html).css_first(r"script.ds\:1")
    if script is None:
        raise PaginaDeVerificacao(_descrever(resposta, html, "sem os dados dos voos"))
    js = script.text()
    try:
        return parse_js(js)
    except FlightsNotFound:
        return []
    except Exception as erro:
        if _resultados_vazios(js):
            _diagnosticar("vazio", "Página válida, mas sem voos LATAM nessa data "
                                   "(normal em datas sem esse voo).")
            return []
        raise BuscaFalhou(_descrever(resposta, html, type(erro).__name__)) from None


def buscar(consulta, pausar=time.sleep):
    """Baixa a página do Google Voos e lê os voos. Se falhar, diz o motivo."""
    for tentativa in range(1, TENTATIVAS + 1):
        cliente = Client(impersonate="chrome_145", impersonate_os="macos", referer=True,
                         cookie_store=True, timeout=30)
        resposta = cliente.get(URL_GOOGLE_VOOS, params=consulta.params(), cookies=COOKIES_GOOGLE)
        try:
            return _ler_pagina(resposta, resposta.text or "")
        except PaginaDeVerificacao:
            if tentativa == TENTATIVAS:
                raise
            pausar(random.uniform(3, 6))


def montar_consulta(origem, dia, adultos):
    return create_query(
        flights=[FlightQuery(date=dia.isoformat(), from_airport=origem,
                             to_airport=DESTINO, airlines=["LA"])],
        trip="one-way",
        seat="economy",
        passengers=Passengers(adults=adultos),
        language="pt-BR",
        currency="BRL",
    )


def _quando(t):
    return datetime(*t.date, *t.time)


def _resumir(voo):
    trechos = voo.flights
    duracao = sum(t.duration for t in trechos)
    troca = False
    rota = trechos[0].from_airport.code
    for antes, depois in zip(trechos, trechos[1:]):
        # espera em solo: chegada e partida estão no mesmo fuso
        duracao += int((_quando(depois.departure) - _quando(antes.arrival)).total_seconds() // 60)
    for i, t in enumerate(trechos):
        if i and trechos[i - 1].to_airport.code != t.from_airport.code:
            troca = True
            rota += f" / {t.from_airport.code}"
        rota += f"→{t.to_airport.code}"
    return {
        "preco": voo.price,
        "cias": list(voo.airlines),
        "rota": rota,
        "escalas": len(trechos) - 1,
        "duracao": duracao,
        "partida": _quando(trechos[0].departure).strftime("%Y-%m-%d %H:%M"),
        "chegada": _quando(trechos[-1].arrival).strftime("%Y-%m-%d %H:%M"),
        "troca_aeroporto": troca,
    }


def consultar(origem, dia, adultos):
    """Ofertas com LATAM, da mais barata para a mais cara. Levanta erro se a busca falhar."""
    ofertas = []
    for voo in buscar(montar_consulta(origem, dia, adultos)):
        if not voo.price or not voo.flights:
            continue
        primeiro, ultimo = voo.flights[0], voo.flights[-1]
        # nunca aceitar outro aeroporto ou outra data
        if primeiro.from_airport.code != origem or ultimo.to_airport.code != DESTINO:
            continue
        if _quando(primeiro.departure).date() != dia:
            continue
        if not any("latam" in c.lower() for c in voo.airlines):
            continue
        ofertas.append(_resumir(voo))
    return sorted(ofertas, key=lambda o: o["preco"])


def descobrir_modo(origem, dia, ofertas_dois):
    """O preço devolvido é o total dos 2 ou o de 1 pessoa? Compara com a busca de 1 adulto."""
    um = {(o["rota"], o["partida"]): o["preco"] for o in consultar(origem, dia, 1)}
    razoes = [o["preco"] / um[(o["rota"], o["partida"])]
              for o in ofertas_dois if (o["rota"], o["partida"]) in um]
    if not razoes:
        return None
    return "total" if statistics.median(razoes) >= 1.6 else "por_pessoa"


def link_google(origem, dia):
    # codifica o endereço: um "+" solto quebraria o link
    return ("https://www.google.com/travel/flights/search?"
            + urllib.parse.urlencode(montar_consulta(origem, dia, ADULTOS).params()))


def link_latam(origem, dia):
    return "https://www.latamairlines.com/br/pt/oferta-voos?" + urllib.parse.urlencode({
        "origin": origem, "destination": DESTINO, "outbound": f"{dia}T15:00:00.000Z",
        "adt": ADULTOS, "chd": 0, "inf": 0, "trip": "OW", "cabin": "Economy",
        "redemption": "false", "sort": "RECOMMENDED"})


# ---------- estado ----------
def carregar():
    estado = {}
    if ARQUIVO.exists():
        try:
            estado = json.loads(ARQUIVO.read_text(encoding="utf-8"))
        except ValueError:
            print("dados.json ilegível; começando de novo")
    for chave, padrao in (("datas", {}), ("tentado", {}), ("recorde", {}), ("historico", []),
                          ("alertas", []), ("avisado", {}), ("falhas_seguidas", 0)):
        estado.setdefault(chave, padrao)
    for origem in ORIGENS:
        estado["datas"].setdefault(origem, {})
        estado["tentado"].setdefault(origem, {})
    return estado


def salvar(estado):
    ARQUIVO.parent.mkdir(exist_ok=True)
    ARQUIVO.write_text(json.dumps(estado, ensure_ascii=False, separators=(",", ":")),
                       encoding="utf-8")


def datas_validas(hoje):
    dia = max(INICIO, hoje + timedelta(days=1))
    datas = []
    while dia <= FIM:
        datas.append(dia)
        dia += timedelta(days=1)
    return datas


def escolher_datas(estado, origem, validas):
    conhecidas = estado["datas"][origem]
    tentado = estado["tentado"][origem]
    baratas = sorted((d for d in validas if d.isoformat() in conhecidas),
                     key=lambda d: conhecidas[d.isoformat()]["total"])[:DATAS_BARATAS]
    resto = sorted((d for d in validas if d not in baratas),
                   key=lambda d: tentado.get(d.isoformat(), ""))
    return baratas + resto[:DATAS_RODIZIO]


def melhor_atual(estado, origem, agora):
    limite = agora - timedelta(hours=VALIDADE_HORAS)
    frescas = [{**r, "data": d} for d, r in estado["datas"][origem].items()
               if datetime.fromisoformat(r["visto"]) >= limite]
    return min(frescas, key=lambda r: r["total"], default=None)


# ---------- mensagens ----------
def reais(v):
    return f"R$ {v:,.0f}".replace(",", ".")


def data_br(iso):
    d = date.fromisoformat(iso[:10])
    return f"{DIAS[d.weekday()]} {d:%d/%m/%Y}"


def classificar(total):
    if total < META_TOTAL:
        return "✅ EXCELENTE OPORTUNIDADE"
    if total <= META_TOTAL * FAIXA_PROXIMA:
        return "🟡 ACOMPANHÁVEL"
    return "🔴 FORA DA META"


def bloco(origem, iso, r):
    parceiras = [c for c in r["cias"] if "latam" not in c.lower()]
    horas, minutos = divmod(r["duracao"], 60)
    linhas = [
        f"{classificar(r['total'])}",
        f"{NOMES[origem]} ({origem}) → Roma ({DESTINO}), só ida",
        f"Data: {data_br(iso)} · sai {r['partida'][11:]}, chega {data_br(r['chegada'])} {r['chegada'][11:]}",
        "Companhia: LATAM" + (f" · parceiras no itinerário: {', '.join(parceiras)}" if parceiras else ""),
        f"Escalas: {r['escalas']} ({r['rota']}) · duração {horas}h{minutos:02d}",
        f"{reais(r['total'] / ADULTOS)} por pessoa · {reais(r['total'])} para {ADULTOS} adultos · Econômica",
        "Taxas: o Google Voos costuma incluir as obrigatórias; confirme na LATAM",
        f"Verificado em {datetime.fromisoformat(r['visto']):%d/%m/%Y %H:%M}",
        f"LATAM: {r['link_latam']}",
        f"Google Voos: {r['link_google']}",
    ]
    if r["troca_aeroporto"]:
        linhas.insert(5, "⚠️ Exige TROCAR DE AEROPORTO na conexão")
    return "\n".join(linhas)


def enviar(texto):
    """True = enviado, False = falhou, None = Telegram não configurado."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        print("Telegram não configurado; mensagem não enviada.")
        return None
    partes, atual = [], ""
    for paragrafo in texto.split("\n\n"):
        if atual and len(atual) + len(paragrafo) > 3800:
            partes.append(atual)
            atual = ""
        atual += ("\n\n" if atual else "") + paragrafo
    partes.append(atual)
    try:
        for parte in partes:
            corpo = urllib.parse.urlencode({"chat_id": chat, "text": parte[:4096],
                                            "disable_web_page_preview": "true"}).encode()
            urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage",
                                   data=corpo, timeout=30).close()
        print("Telegram: mensagem aceita pelo Telegram.")
        return True
    except Exception as erro:  # não imprimir a URL: ela contém o token
        motivo = ""
        if hasattr(erro, "read"):  # o Telegram explica o erro (não contém o token)
            try:
                motivo = " - " + str(json.loads(erro.read()).get("description", ""))
            except Exception:
                pass
        print(f"Falha no Telegram: {type(erro).__name__} {getattr(erro, 'code', '')}{motivo}")
        return False


def deve_avisar(anterior, total, agora):
    if anterior is None or total <= anterior["total"] * (1 - QUEDA_ALERTA):
        return True
    saiu = anterior.get("saiu")
    return bool(saiu) and agora - datetime.fromisoformat(saiu) >= timedelta(hours=24)


def alertar(estado, novidades, agora):
    oportunidades = []
    for origem, iso, r in novidades:
        chave = f"{origem}|{iso}"
        anterior = estado["avisado"].get(chave)
        if r["total"] < META_TOTAL:
            if deve_avisar(anterior, r["total"], agora):
                oportunidades.append((origem, iso, r))
            else:
                anterior.pop("saiu", None)
        elif anterior:
            anterior.setdefault("saiu", agora.isoformat())
    if not oportunidades:
        return
    oportunidades.sort(key=lambda x: x[2]["total"])
    texto = f"🚨 PASSAGEM ABAIXO DA META ({reais(META_TOTAL)} para 2)\n\n"
    texto += "\n\n".join(bloco(*x) for x in oportunidades[:4])
    if len(oportunidades) > 4:
        texto += f"\n\nE mais {len(oportunidades) - 4} data(s) abaixo da meta. Veja no painel."
    if enviar(texto) is False:
        return  # tenta de novo na próxima hora
    for origem, iso, r in oportunidades:
        estado["avisado"][f"{origem}|{iso}"] = {"total": r["total"]}
        estado["alertas"].append({"t": agora.isoformat(), "origem": origem, "data": iso,
                                  "total": r["total"], "tipo": "meta"})


def avisar_recordes(estado, novidades, agora):
    antes = {o: estado["recorde"].get(o) for o in ORIGENS}
    for origem, iso, r in novidades:
        atual = estado["recorde"].get(origem)
        if atual is None or r["total"] < atual["total"]:
            estado["recorde"][origem] = {**r, "data": iso}
    for origem in ORIGENS:
        velho, novo = antes[origem], estado["recorde"].get(origem)
        if velho and novo["total"] <= velho["total"] * (1 - QUEDA_RECORDE) and novo["total"] >= META_TOTAL:
            enviar(f"📉 Queda em {NOMES[origem]}: menor preço caiu de {reais(velho['total'])} "
                   f"para {reais(novo['total'])} (2 adultos)\n\n" + bloco(origem, novo["data"], novo))
            estado["alertas"].append({"t": agora.isoformat(), "origem": origem, "data": novo["data"],
                                      "total": novo["total"], "tipo": "queda"})


def resumo_diario(estado, agora, ok, falhou):
    hoje = agora.date().isoformat()
    if estado.get("ultimo_resumo") == hoje or (estado.get("ultimo_resumo") and agora.hour < 8):
        return
    linhas, melhores = [f"📋 Resumo de {agora:%d/%m} · só ida, 2 adultos, LATAM"], {}
    for origem in ORIGENS:
        atual = melhor_atual(estado, origem, agora)
        recorde = estado["recorde"].get(origem)
        linhas.append("")
        linhas.append(f"{NOMES[origem]}:")
        if atual:
            melhores[origem] = atual["total"]
            linhas.append(f"  agora {reais(atual['total'])} ({reais(atual['total'] / ADULTOS)} por pessoa) "
                          f"em {data_br(atual['data'])} {classificar(atual['total'])}")
        else:
            linhas.append("  nenhuma tarifa confirmada nas últimas horas")
        if recorde:
            linhas.append(f"  menor já visto: {reais(recorde['total'])} para {data_br(recorde['data'])}, "
                          f"em {datetime.fromisoformat(recorde['visto']):%d/%m %H:%M}")
    if len(melhores) == 2:
        a, b = sorted(melhores, key=melhores.get)
        dif = melhores[b] - melhores[a]
        linhas += ["", f"Hoje compensa mais {NOMES[a]} ({reais(dif)} a menos)." if dif
                   else "Hoje as duas origens estão iguais."]
    linhas += ["", f"Buscas desta rodada: {ok} ok, {falhou} com falha."]
    if enviar("\n".join(linhas)) is not False:
        estado["ultimo_resumo"] = hoje


def avisar_falhas(estado, ok, motivo=None, agora=None):
    agora = agora or datetime.now(FUSO)
    if ok:
        if estado.get("avisou_falha"):
            enviar("✅ O monitor voltou a conseguir buscar preços.")
        estado["falhas_seguidas"], estado["avisou_falha"] = 0, False
        estado["ja_funcionou"] = True
        estado.pop("ultima_falha", None)
        estado.pop("falha_avisada_em", None)
        return
    estado["falhas_seguidas"] += 1
    if motivo:
        estado["ultima_falha"] = motivo
    limite = 3 if estado.get("ja_funcionou") else 1
    ultimo = estado.get("falha_avisada_em")
    vencido = not ultimo or agora - datetime.fromisoformat(ultimo) >= timedelta(hours=24)
    if estado["falhas_seguidas"] >= limite and vencido:
        if enviar("⚠️ O monitor não está conseguindo buscar preços no Google Voos "
                  f"({estado['falhas_seguidas']} rodada(s) seguidas). Ele continua tentando "
                  "de hora em hora.\n\n"
                  f"Motivo: {estado.get('ultima_falha', 'não identificado')}\n\n"
                  "Se não voltar em 1 dia, veja a aba Actions no GitHub."):
            estado["avisou_falha"] = True
            estado["falha_avisada_em"] = agora.isoformat()


def testar_telegram():
    """Só manda uma mensagem de teste e diz no log o que o Telegram respondeu."""
    resultado = enviar("✅ Teste do monitor de passagens para Roma: o Telegram está configurado "
                       "corretamente.")
    if resultado is None:
        print("RESULTADO DO TESTE: faltam os segredos TELEGRAM_BOT_TOKEN e/ou TELEGRAM_CHAT_ID.")
    elif resultado:
        print("RESULTADO DO TESTE: enviado. Procure a mensagem na conversa com o seu bot.")
    else:
        print("RESULTADO DO TESTE: o Telegram recusou (veja o motivo na linha acima).")


# ---------- rodada ----------
def rodar(agora=None, pausar=time.sleep):
    agora = agora or datetime.now(FUSO)
    estado = carregar()
    validas = datas_validas(agora.date())
    if not validas:
        print("O período de viagem terminou. Nada a buscar.")
        return estado
    for origem in ORIGENS:
        for nome in ("datas", "tentado"):
            estado[nome][origem] = {d: v for d, v in estado[nome][origem].items()
                                    if d >= validas[0].isoformat()}

    planos = [[(o, d) for d in escolher_datas(estado, o, validas)] for o in ORIGENS]
    fila = [item for par in zip(*planos) for item in par]  # alterna GYN e BSB

    ok = falhou = seguidas = 0
    modo, conferido, novidades, motivo = estado.get("modo_preco"), False, [], None
    for origem, dia in fila:
        iso = dia.isoformat()
        estado["tentado"][origem][iso] = agora.isoformat()
        try:
            ofertas = consultar(origem, dia, ADULTOS)
        except Exception as erro:
            falhou += 1
            seguidas += 1
            detalhe = f"{type(erro).__name__}: {erro}"[:400]
            motivo = motivo or detalhe
            print(f"{origem} {iso}: falhou ({detalhe})")
            if seguidas >= FALHAS_PARA_DESISTIR:
                print("Muitas falhas seguidas; parando até a próxima hora.")
                break
            pausar(random.uniform(*PAUSA))
            continue
        ok, seguidas = ok + 1, 0

        if ofertas and not conferido:
            try:
                novo = descobrir_modo(origem, dia, ofertas)
            except Exception:
                novo = None
            if novo:
                modo, conferido = novo, True
                estado["modo_preco"] = novo

        if not ofertas:
            estado["datas"][origem].pop(iso, None)
            print(f"{origem} {iso}: sem voo LATAM")
        elif modo:  # sem saber se é total ou por pessoa, não grava preço
            melhor = dict(ofertas[0])
            preco = melhor.pop("preco")
            registro = {**melhor,
                        "total": preco if modo == "total" else preco * ADULTOS,
                        "visto": agora.isoformat(),
                        "link_google": link_google(origem, dia),
                        "link_latam": link_latam(origem, iso)}
            estado["datas"][origem][iso] = registro
            novidades.append((origem, iso, registro))
            print(f"{origem} {iso}: {reais(registro['total'])} para {ADULTOS}")
        pausar(random.uniform(*PAUSA))

    avisar_falhas(estado, ok, motivo)
    print(f"Datas com voo LATAM nesta rodada: {len(novidades)} de {ok} buscas ok.")
    if ok:
        alertar(estado, novidades, agora)
        avisar_recordes(estado, novidades, agora)
        resumo_diario(estado, agora, ok, falhou)
        ponto = {"t": agora.isoformat(timespec="minutes")}
        for origem in ORIGENS:
            atual = melhor_atual(estado, origem, agora)
            ponto[origem] = atual["total"] if atual else None
        estado["historico"].append(ponto)
        estado["atualizado"] = agora.isoformat(timespec="minutes")
    estado["alertas"] = estado["alertas"][-200:]
    estado["meta_total"], estado["adultos"] = META_TOTAL, ADULTOS
    estado["ultima_rodada"] = {"t": agora.isoformat(timespec="minutes"), "ok": ok, "falhas": falhou}
    salvar(estado)
    print(f"Fim: {ok} buscas ok, {falhou} com falha.")
    return estado


if __name__ == "__main__":
    import sys
    if "--testar-telegram" in sys.argv:
        testar_telegram()
    else:
        rodar()
