"""
Robô de promoções — Shopee + Mercado Livre -> Telegram
- Posta ofertas boas no canal (com link de afiliado)
- Manda para você a mesma oferta pronta para colar no WhatsApp
- Vigia produtos específicos (ex.: PS5) e avisa bug de preço

Roda sozinho no GitHub Actions. Configuração: config.yaml
Senhas/chaves: Settings > Secrets and variables > Actions (nunca no código)
"""
import hashlib
import html
import json
import os
import re
import statistics
import sys
import time
import traceback
import unicodedata
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit, urlunsplit

import requests
import yaml
from bs4 import BeautifulSoup

BRT = timezone(timedelta(hours=-3))
AQUI = os.path.dirname(os.path.abspath(__file__))
ARQ_ESTADO = os.path.join(AQUI, "dados", "estado.json")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

ENV = {k: os.environ.get(k, "").strip() for k in [
    "TELEGRAM_TOKEN", "CANAL_ID", "MEU_CHAT_ID",
    "SHOPEE_APP_ID", "SHOPEE_SECRET",
    "ML_MATT_WORD", "ML_MATT_TOOL", "ML_CLIENT_ID", "ML_CLIENT_SECRET",
    "TG_API_ID", "TG_API_HASH", "TG_SESSION", "MODO"]}

LOG = []


def log(*a):
    msg = " ".join(str(x) for x in a)
    LOG.append(msg)
    print(msg, flush=True)


def agora():
    return datetime.now(BRT)


def norm(t):
    t = unicodedata.normalize("NFKD", t or "").encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", t.lower()).strip()


def contem(texto, termo):
    """termo inteiro dentro do texto (sem acento, sem maiúscula)."""
    return re.search(r"(?<![a-z0-9])" + re.escape(norm(termo)) + r"(?![a-z0-9])", norm(texto)) is not None


def brl(v):
    s = f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return "R$ " + s


def preco_de_texto(fr, cents=None):
    fr = re.sub(r"[^\d]", "", fr or "")
    if not fr:
        return None
    v = float(fr)
    if cents:
        c = re.sub(r"[^\d]", "", cents)
        if c:
            v += float(c[:2].ljust(2, "0")) / 100
    return v


# ---------------------------------------------------------------- estado
def carregar_estado():
    try:
        with open(ARQ_ESTADO, encoding="utf-8") as f:
            e = json.load(f)
    except Exception:
        e = {}
    e.setdefault("hist", {})
    e.setdefault("postados", {})
    e.setdefault("pessoais", {})
    e.setdefault("dia", {"data": "", "posts": 0})
    e.setdefault("cupons_ml", [])
    e.setdefault("tg_offset", 0)
    e.setdefault("canais_lidos", {})
    e.setdefault("cupons_postados", {})
    return e


def salvar_estado(e):
    # poda: histórico de no máx. 40 pontos e itens vistos nos últimos 30 dias
    lim = time.time() - 30 * 86400
    for k in list(e["hist"]):
        pts = [p for p in e["hist"][k] if p[0] > lim][-40:]
        if pts:
            e["hist"][k] = pts
        else:
            del e["hist"][k]
    for grupo in ("postados", "pessoais", "cupons_postados"):
        for k in list(e[grupo]):
            if e[grupo][k].get("ts", 0) < lim:
                del e[grupo][k]
    os.makedirs(os.path.dirname(ARQ_ESTADO), exist_ok=True)
    with open(ARQ_ESTADO, "w", encoding="utf-8") as f:
        json.dump(e, f, ensure_ascii=False, separators=(",", ":"))


def registrar_preco(e, oferta):
    k = oferta["chave"]
    pts = e["hist"].setdefault(k, [])
    if not pts or abs(pts[-1][1] - oferta["preco"]) > 0.009 or time.time() - pts[-1][0] > 6 * 3600:
        pts.append([int(time.time()), oferta["preco"]])


def mediana_historica(e, chave):
    pts = e["hist"].get(chave, [])
    if len(pts) < 5:
        return None
    return statistics.median(p[1] for p in pts)


# ---------------------------------------------------------------- fontes
def shopee_buscar(palavra, limite=50):
    app_id, secret = ENV["SHOPEE_APP_ID"], ENV["SHOPEE_SECRET"]
    if not (app_id and secret):
        raise RuntimeError("Shopee sem SHOPEE_APP_ID/SHOPEE_SECRET (API de afiliado ainda não liberada?)")
    query = (
        '{productOfferV2(keyword:%s, sortType:2, page:1, limit:%d){nodes{'
        'itemId productName priceMin priceMax priceDiscountRate imageUrl offerLink '
        'productLink shopName sales ratingStar commissionRate}}}'
    ) % (json.dumps(palavra, ensure_ascii=False), limite)
    payload = json.dumps({"query": query}, ensure_ascii=False, separators=(",", ":"))
    ts = str(int(time.time()))
    assinatura = hashlib.sha256((app_id + ts + payload + secret).encode()).hexdigest()
    r = requests.post(
        "https://open-api.affiliate.shopee.com.br/graphql",
        data=payload.encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"SHA256 Credential={app_id}, Timestamp={ts}, Signature={assinatura}"},
        timeout=25)
    r.raise_for_status()
    j = r.json()
    if j.get("errors"):
        raise RuntimeError(f"Shopee respondeu erro: {j['errors'][0].get('message')}")
    nodes = (((j.get("data") or {}).get("productOfferV2") or {}).get("nodes")) or []
    out = []
    for n in nodes:
        try:
            preco = float(n.get("priceMin") or 0)
        except ValueError:
            continue
        if preco <= 0:
            continue
        desc = int(n.get("priceDiscountRate") or 0)
        original = round(preco / (1 - desc / 100), 2) if 0 < desc < 100 else None
        try:
            nota = float(n.get("ratingStar") or 0)
        except ValueError:
            nota = 0
        out.append({
            "fonte": "shopee", "loja": "Shopee",
            "chave": f"shopee:{n.get('itemId')}",
            "titulo": (n.get("productName") or "").strip(),
            "preco": preco, "preco_original": original, "desconto": desc,
            "link": n.get("offerLink") or n.get("productLink"),
            "imagem": n.get("imageUrl"),
            "vendedor": n.get("shopName") or "",
            "vendas": int(n.get("sales") or 0), "nota": nota,
        })
    return out


def ml_link_afiliado(url):
    p = urlsplit(url)
    limpo = urlunsplit((p.scheme or "https", p.netloc, p.path, "", ""))
    w, t = ENV["ML_MATT_WORD"], ENV["ML_MATT_TOOL"]
    if w and t:
        return f"{limpo}?matt_word={quote(w)}&matt_tool={quote(t)}"
    return limpo


def ml_id(url):
    m = re.search(r"(MLB)-?(\d{6,})", url or "")
    return f"MLB{m.group(2)}" if m else None


_ML_TOKEN = {"v": None, "ate": 0}


def ml_token():
    if _ML_TOKEN["v"] and time.time() < _ML_TOKEN["ate"]:
        return _ML_TOKEN["v"]
    r = requests.post("https://api.mercadolibre.com/oauth/token",
                      data={"grant_type": "client_credentials",
                            "client_id": ENV["ML_CLIENT_ID"],
                            "client_secret": ENV["ML_CLIENT_SECRET"]},
                      headers={"accept": "application/json"}, timeout=20)
    if not r.ok:
        raise RuntimeError(f"Mercado Livre recusou as chaves do app ({r.status_code}): confira ML_CLIENT_ID e ML_CLIENT_SECRET")
    j = r.json()
    _ML_TOKEN["v"] = j["access_token"]
    _ML_TOKEN["ate"] = time.time() + int(j.get("expires_in", 21600)) - 120
    return _ML_TOKEN["v"]


def ml_api_get(caminho, **params):
    r = requests.get("https://api.mercadolibre.com" + caminho, params=params,
                     headers={"Authorization": f"Bearer {ml_token()}"}, timeout=15)
    if r.status_code == 404:
        return {}
    r.raise_for_status()
    return r.json()


def mercadolivre_api_buscar(palavra, max_produtos=8):
    """Busca pelo catálogo oficial (products/search) e pega o anúncio novo mais barato de cada produto."""
    j = ml_api_get("/products/search", status="active", site_id="MLB", q=palavra, limit=max_produtos)
    out = []
    for p in (j.get("results") or [])[:max_produtos]:
        pid = p.get("id")
        if not pid:
            continue
        try:
            itens = ml_api_get(f"/products/{pid}/items").get("results") or []
        except Exception as ex:
            log(f"    (produto {pid}: {ex})")
            continue
        novos = [i for i in itens if (i.get("condition") or "new") == "new" and i.get("price")]
        if not novos:
            continue
        i = min(novos, key=lambda x: float(x["price"]))
        preco = float(i["price"])
        original = float(i["original_price"]) if i.get("original_price") else None
        desc = int(round((1 - preco / original) * 100)) if original and original > preco else 0
        fotos = p.get("pictures") or []
        imagem = fotos[0].get("url") if fotos else None
        item_id = i.get("item_id") or i.get("id") or ""
        link = f"https://www.mercadolivre.com.br/p/{pid}" + (f"?pdp_filters=item_id%3A{item_id}" if item_id else "")
        out.append({
            "fonte": "mercadolivre", "loja": "Mercado Livre",
            "chave": f"ml:{pid}",
            "titulo": (p.get("name") or "").strip(),
            "preco": preco, "preco_original": original, "desconto": desc,
            "link": link, "imagem": imagem,
            "vendedor": "Loja oficial" if i.get("official_store_id") else "",
            "vendas": None, "nota": None,
            "frete_gratis": bool((i.get("shipping") or {}).get("free_shipping")),
            "cupom_loja": "",
        })
    # cupom: lê a página dos 4 mais baratos desta busca
    for o in sorted(out, key=lambda x: x["preco"])[:4]:
        o["cupom_loja"] = ml_cupom_da_pagina(o["link"])
    return out


def mercadolivre_buscar(palavra):
    if ENV["ML_CLIENT_ID"] and ENV["ML_CLIENT_SECRET"]:
        return mercadolivre_api_buscar(palavra)
    return mercadolivre_html_buscar(palavra)


def mercadolivre_html_buscar(palavra):
    slug = re.sub(r"[^a-z0-9]+", "-", norm(palavra)).strip("-")
    url = f"https://lista.mercadolivre.com.br/{slug}"
    r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "pt-BR,pt;q=0.9"}, timeout=25)
    r.raise_for_status()
    sp = BeautifulSoup(r.text, "html.parser")
    cards = sp.select("div.poly-card, li.ui-search-layout__item")
    out, vistos = [], set()
    for c in cards:
        a = c.select_one("a.poly-component__title, h3 a, a.ui-search-link, a.ui-search-item__group__element")
        if not a or not a.get("href"):
            continue
        href = a["href"]
        if "click1.mercadolivre" in href:      # anúncio patrocinado com redirecionamento
            m = re.search(r"(https?%3A%2F%2F[^&]+)", href)
            if not m:
                continue
            from urllib.parse import unquote
            href = unquote(m.group(1))
        ident = ml_id(href)
        if not ident or ident in vistos:
            continue
        atual = c.select_one(".poly-price__current .andes-money-amount, .ui-search-price__second-line .andes-money-amount")
        if not atual:
            atual = c.select_one(".andes-money-amount:not(.andes-money-amount--previous)")
        if not atual:
            continue
        fr = atual.select_one(".andes-money-amount__fraction")
        ct = atual.select_one(".andes-money-amount__cents")
        preco = preco_de_texto(fr.get_text() if fr else "", ct.get_text() if ct else None)
        if not preco:
            continue
        ant = c.select_one(".andes-money-amount--previous")
        original = None
        if ant:
            fr2 = ant.select_one(".andes-money-amount__fraction")
            ct2 = ant.select_one(".andes-money-amount__cents")
            original = preco_de_texto(fr2.get_text() if fr2 else "", ct2.get_text() if ct2 else None)
        desc = int(round((1 - preco / original) * 100)) if original and original > preco else 0
        img = c.select_one("img")
        imagem = None
        if img:
            imagem = img.get("data-src") or img.get("src")
            if imagem and imagem.startswith("data:"):
                imagem = None
        vend = c.select_one(".poly-component__seller")
        cupom = c.select_one(".poly-component__coupons, .poly-coupons__pill")
        vistos.add(ident)
        out.append({
            "fonte": "mercadolivre", "loja": "Mercado Livre",
            "chave": f"ml:{ident}",
            "titulo": a.get_text(" ", strip=True),
            "preco": preco, "preco_original": original, "desconto": desc,
            "link": ml_link_afiliado(href),
            "imagem": imagem,
            "vendedor": vend.get_text(" ", strip=True) if vend else "",
            "vendas": None, "nota": None,
            "cupom_loja": cupom.get_text(" ", strip=True) if cupom else "",
        })
    if not cards:
        raise RuntimeError("Mercado Livre bloqueou a leitura da página. Crie o app no portal de desenvolvedores e coloque ML_CLIENT_ID e ML_CLIENT_SECRET nos Secrets.")
    return out


def ler_cupom(texto):
    """Entende textos como '10% OFF', 'Cupom R$ 50 OFF', '15% OFF até R$ 100', 'R$30 de desconto'."""
    t = norm(texto)
    if not t:
        return None
    lim = re.search(r"(?:ate|limite(?: de)?|max(?:imo)?)\s*r\$\s*([\d.]+(?:,\d{1,2})?)", t)
    limite = preco_de_texto(*(lim.group(1).split(",") + [None])[:2]) if lim else None
    m = re.search(r"(\d{1,2})\s*%\s*(?:off|de desconto|desconto)?", t)
    if m:
        return {"tipo": "pct", "valor": int(m.group(1)), "limite": limite}
    m = re.search(r"r\$\s*([\d.]+(?:,\d{1,2})?)\s*(?:off|de desconto|desconto)", t)
    if m:
        partes = m.group(1).split(",")
        return {"tipo": "valor", "valor": preco_de_texto(partes[0], partes[1] if len(partes) > 1 else None), "limite": None}
    return None


def _valor_desconto(c, preco):
    if c.get("minimo") and preco < c["minimo"]:
        return 0
    if c["tipo"] == "pct":
        d = preco * c["valor"] / 100
        return min(d, c["limite"]) if c.get("limite") else d
    return c["valor"] or 0


def aplicar_cupom(o):
    """Preço final = melhor cupom que serve (o do anúncio ou um cupom geral que você mandou ao robô)."""
    o["preco_final"] = o["preco"]
    opcoes = []
    c = ler_cupom(o.get("cupom_loja", ""))
    if c:
        opcoes.append((_valor_desconto(c, o["preco"]), o["cupom_loja"].strip(), None))
    if o.get("fonte") == "mercadolivre":
        for g in CUPONS_GERAIS:
            opcoes.append((_valor_desconto(g, o["preco"]), f"{g['codigo']} ({desc_cupom(g)})", g.get("link", "")))
    opcoes = [x for x in opcoes if 0 < x[0] < o["preco"]]
    if opcoes:
        d, txt, link = max(opcoes, key=lambda x: x[0])
        o["preco_final"] = round(o["preco"] - d, 2)
        o["cupom_txt"] = txt
        o["cupom_link"] = link or ""
        o["cupom_geral"] = link is not None
    base = o.get("preco_original") or None
    if base and base > o["preco_final"]:
        o["desconto"] = int(round((1 - o["preco_final"] / base) * 100))
    elif o["preco_final"] < o["preco"]:
        o["desconto"] = int(round((1 - o["preco_final"] / o["preco"]) * 100))
        if not base:
            o["preco_original"] = o["preco"]
    return o


def ml_cupom_da_pagina(url):
    """Procura o selo de cupom na página do produto (quando o Mercado Livre deixa ler)."""
    try:
        r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "pt-BR,pt;q=0.9"}, timeout=15)
        if not r.ok or "account-verification" in r.url:
            return ""
        sp = BeautifulSoup(r.text, "html.parser")
        el = sp.select_one("[class*=coupon], [class*=cupom]")
        if el and re.search(r"%|R\$", el.get_text()):
            return el.get_text(" ", strip=True)[:80]
        m = re.search(r"[Cc]upom[^<]{0,40}?(\d{1,2}\s*%\s*OFF|R\$\s*[\d.,]+\s*OFF)", r.text)
        return m.group(0) if m else ""
    except Exception:
        return ""


FONTES = {"shopee": shopee_buscar, "mercadolivre": mercadolivre_buscar}
SAUDE = {}   # fonte -> {"ok": n, "erro": msg}


def buscar(fonte, palavra):
    try:
        res = [aplicar_cupom(o) for o in FONTES[fonte](palavra)]
        SAUDE.setdefault(fonte, {"ok": 0, "erro": ""})["ok"] += 1
        log(f"  {fonte:13s} '{palavra}': {len(res)} itens")
        return res
    except Exception as ex:
        SAUDE.setdefault(fonte, {"ok": 0, "erro": ""})["erro"] = str(ex)[:200]
        log(f"  {fonte:13s} '{palavra}': ERRO {ex}")
        return []


# ---------------------------------------------------------------- telegram
def tg(metodo, **dados):
    tok = ENV["TELEGRAM_TOKEN"]
    if not tok:
        log("  (sem TELEGRAM_TOKEN — mensagem não enviada)")
        return None
    r = requests.post(f"https://api.telegram.org/bot{tok}/{metodo}", data=dados, timeout=25)
    if not r.ok:
        log(f"  Telegram {metodo} falhou: {r.status_code} {r.text[:200]}")
    return r


def enviar_post(chat, texto_html, imagem=None):
    if not chat:
        return False
    if imagem and len(texto_html) <= 1000:
        r = tg("sendPhoto", chat_id=chat, photo=imagem, caption=texto_html, parse_mode="HTML")
        if r is not None and r.ok:
            return True
    r = tg("sendMessage", chat_id=chat, text=texto_html, parse_mode="HTML",
           disable_web_page_preview="false")
    return bool(r is not None and r.ok)


def enviar_texto(chat, texto):
    if chat:
        tg("sendMessage", chat_id=chat, text=texto, disable_web_page_preview="true")


# ---------------------------------------------------------------- cupons enviados por você
def _num(txt):
    txt = (txt or "").strip()
    if "," in txt:
        inteiro, cent = txt.split(",", 1)
        return preco_de_texto(inteiro, cent)
    return preco_de_texto(txt)


RE_CUPOM_VALOR = re.compile(
    r"R\$\s*([\d.]+(?:,\d{1,2})?)\s*(?:OFF|de desconto)\s*(?:em|acima de|nas compras acima de|a partir de|min(?:imo)?\.?)?\s*R\$\s*([\d.]+(?:,\d{1,2})?)"
    r"[^\n]*?(?:[:\-–]\s*|\s)([A-Z0-9]{5,20})\b", re.I)
RE_CUPOM_PCT = re.compile(
    r"(\d{1,2})\s*%\s*(?:OFF|de desconto)[^\n]*?(?:em|acima de|a partir de|min(?:imo)?\.?)\s*R\$\s*([\d.]+(?:,\d{1,2})?)"
    r"(?:[^\n]*?(?:at[eé]|limite(?: de)?|m[aá]x(?:imo)?)\s*R\$\s*([\d.]+(?:,\d{1,2})?))?"
    r"[^\n]*?(?:[:\-–]\s*|\s)([A-Z0-9]{5,20})\b", re.I)


def extrair_cupons(texto):
    """Lê mensagens como 'R$ 500 OFF em R$ 1.499 em TODO O SITE: MAPQHFAPEIC'."""
    texto = (texto or "").replace("\u200b", "")
    # não copiamos o link de "resgate" da mensagem: ele costuma ser link de afiliado de outra pessoa
    link = ""
    achados = []
    for linha in re.split(r"\n(?=\s*(?:R\$|\d{1,2}\s*%))", texto):
        linha1 = " ".join(linha.split())
        for m in RE_CUPOM_VALOR.finditer(linha1):
            cod = m.group(3).upper()
            if cod in ("TODO", "SITE", "OFF"):
                continue
            achados.append({"codigo": cod, "tipo": "valor", "valor": _num(m.group(1)),
                            "minimo": _num(m.group(2)), "limite": None, "link": link})
        for m in RE_CUPOM_PCT.finditer(linha1):
            cod = m.group(4).upper()
            achados.append({"codigo": cod, "tipo": "pct", "valor": int(m.group(1)),
                            "minimo": _num(m.group(2)), "limite": _num(m.group(3)) if m.group(3) else None, "link": link})
    vistos, unicos = set(), []
    for c in achados:
        if c["codigo"] not in vistos and c["valor"]:
            vistos.add(c["codigo"])
            unicos.append(c)
    return unicos


def desc_cupom(c):
    if c["tipo"] == "valor":
        t = f"R$ {int(c['valor'])} OFF"
    else:
        t = f"{c['valor']}% OFF" + (f" (até {brl(c['limite'])})" if c.get("limite") else "")
    return t + (f" acima de {brl(c['minimo'])}" if c.get("minimo") else "")


def ler_mensagens_do_robo(cfg, e):
    """Pega o que você mandou/encaminhou para o robô: cupons e comandos."""
    if not (ENV["TELEGRAM_TOKEN"] and ENV["MEU_CHAT_ID"]):
        return
    try:
        r = requests.get(f"https://api.telegram.org/bot{ENV['TELEGRAM_TOKEN']}/getUpdates",
                         params={"offset": e.get("tg_offset", 0), "timeout": 0,
                                 "allowed_updates": json.dumps(["message"])}, timeout=20)
        ups = r.json().get("result", []) if r.ok else []
    except Exception as ex:
        log(f"  (não consegui ler mensagens do Telegram: {ex})")
        return
    agora_ts = int(time.time())
    e["cupons_ml"] = [c for c in e["cupons_ml"] if c.get("ate", 0) > agora_ts]
    for u in ups:
        e["tg_offset"] = u["update_id"] + 1
        m = u.get("message") or {}
        if str((m.get("chat") or {}).get("id")) != ENV["MEU_CHAT_ID"]:
            continue
        txt = m.get("text") or m.get("caption") or ""
        cmd = txt.strip().lower()
        if cmd.startswith("/limpar"):
            e["cupons_ml"] = []
            enviar_texto(ENV["MEU_CHAT_ID"], "🧹 Cupons apagados.")
            continue
        if cmd.startswith("/cupons"):
            if e["cupons_ml"]:
                linhas = [f"• {c['codigo']} — {desc_cupom(c)}" for c in e["cupons_ml"]]
                enviar_texto(ENV["MEU_CHAT_ID"], "🎟️ Cupons ativos no robô:\n" + "\n".join(linhas))
            else:
                enviar_texto(ENV["MEU_CHAT_ID"], "Nenhum cupom guardado. Encaminhe aqui a mensagem do cupom.")
            continue
        novos = extrair_cupons(txt)
        if not novos:
            continue
        horas = 24
        mh = re.search(r"/validade\s+(\d{1,3})", txt)
        if mh:
            horas = int(mh.group(1))
        guardar_cupons(e, novos, horas)
        postar_cupons(cfg, e, novos)
        enviar_texto(ENV["MEU_CHAT_ID"],
                     "✅ Cupons guardados (valem por %dh):\n" % horas +
                     "\n".join(f"• {c['codigo']} — {desc_cupom(c)}" for c in novos) +
                     "\n\nComandos: /cupons (ver) · /limpar (apagar)")
    log(f"  cupons gerais do ML ativos: {len(e['cupons_ml'])}")


CUPONS_GERAIS = []   # preenchido na rodada


def guardar_cupons(e, novos, horas=24):
    """Guarda cupons; devolve só os que ainda não existiam."""
    agora_ts = int(time.time())
    conhecidos = {c["codigo"] for c in e["cupons_ml"]}
    realmente_novos = []
    for c in novos:
        c["ate"] = agora_ts + horas * 3600
        if c["codigo"] not in conhecidos:
            realmente_novos.append(c)
        e["cupons_ml"] = [x for x in e["cupons_ml"] if x["codigo"] != c["codigo"]] + [c]
    return realmente_novos


def postar_cupons(cfg, e, cupons):
    """Posta no seu canal (no seu formato) e te manda a versão para o WhatsApp."""
    cupons = [c for c in cupons if c["codigo"] not in e["cupons_postados"]]
    if not cupons or not cfg.get("postar_cupons_no_canal", True):
        return
    cupons.sort(key=lambda c: (c.get("minimo") or 0))
    linhas_h = ["🎟️ <b>CUPONS MERCADO LIVRE</b>", ""]
    linhas_w = ["🎟️ *CUPONS MERCADO LIVRE*", ""]
    for c in cupons:
        linhas_h.append(f"• {html.escape(desc_cupom(c))}: <code>{c['codigo']}</code>")
        linhas_w.append(f"• {desc_cupom(c)}: *{c['codigo']}*")
    for L in (linhas_h, linhas_w):
        L += ["", "👉 Digite o código no carrinho antes de pagar", "⚡ Cupons costumam esgotar rápido!"]
    if cfg.get("assinatura"):
        extra = cfg["assinatura"] + (f"\n{cfg['link_do_grupo']}" if cfg.get("link_do_grupo") else "")
        linhas_h += ["", html.escape(extra)]
        linhas_w += ["", extra]
    enviar_post(ENV["CANAL_ID"], "\n".join(linhas_h))
    enviar_texto(ENV["MEU_CHAT_ID"], "📋 Copie e cole no WhatsApp:\n\n" + "\n".join(linhas_w))
    for c in cupons:
        e["cupons_postados"][c["codigo"]] = {"ts": int(time.time()), "preco": 0}
    log(f"  >>> CUPONS POSTADOS: {', '.join(c['codigo'] for c in cupons)}")


def ler_canais_de_cupons(cfg, e):
    """Lê, com a SUA conta do Telegram, os canais de cupons configurados e pega só os códigos."""
    canais = cfg.get("canais_de_cupons") or []
    if not canais:
        return []
    if not (ENV["TG_API_ID"] and ENV["TG_API_HASH"] and ENV["TG_SESSION"]):
        log("  (canais de cupons configurados, mas faltam TG_API_ID / TG_API_HASH / TG_SESSION)")
        return []
    try:
        from telethon.sync import TelegramClient
        from telethon.sessions import StringSession
    except ImportError:
        log("  (telethon não instalado)")
        return []
    novos = []
    limite_idade = time.time() - 24 * 3600
    with TelegramClient(StringSession(ENV["TG_SESSION"]), int(ENV["TG_API_ID"]), ENV["TG_API_HASH"],
                        receive_updates=False) as cli:
        for canal in canais:
            try:
                ultimo = int(e["canais_lidos"].get(canal, 0))
                maior = ultimo
                msgs = cli.get_messages(canal, limit=30, min_id=ultimo)
                for m in reversed(list(msgs)):
                    maior = max(maior, m.id)
                    if m.date and m.date.timestamp() < limite_idade:
                        continue
                    achados = extrair_cupons(m.message or "")
                    if achados:
                        log(f"  canal {canal}: {len(achados)} cupom(ns) na mensagem {m.id}")
                        novos += achados
                e["canais_lidos"][canal] = maior
            except Exception as ex:
                log(f"  canal {canal}: ERRO {str(ex)[:150]}")
                SAUDE.setdefault("telegram_cupons", {"ok": 0, "erro": ""})["erro"] = f"{canal}: {str(ex)[:150]}"
    return novos


# ---------------------------------------------------------------- mensagens
def cupons_extras(cfg, o):
    return list((cfg.get("cupons") or {}).get(o["fonte"]) or [])


def bloco_preco(cfg, o, html_ok):
    B = (lambda x: f"<b>{x}</b>") if html_ok else (lambda x: f"*{x}*")
    S = (lambda x: f"<s>{x}</s>") if html_ok else (lambda x: f"~{x}~")
    C = (lambda x: f"<code>{html.escape(x)}</code>") if html_ok else (lambda x: f"*{x}*")
    L = []
    tem_cupom = o.get("cupom_txt") and o["preco_final"] < o["preco"]
    if o.get("preco_original") and o["preco_original"] > o["preco"]:
        L.append(f"❌ De: {S(brl(o['preco_original']))}")
    if tem_cupom:
        L.append(f"💲 Por: {brl(o['preco'])}")
        L.append(f"🎟️ Cupom: {C(o['cupom_txt'])}")
        if o.get("cupom_link"):
            L.append(f"🔗 Resgate o cupom: {o['cupom_link']}")
        L.append(f"🔥 {B('Com cupom: ' + brl(o['preco_final']))}" + (f"  (-{o['desconto']}%)" if o.get('desconto') else ""))
        L.append("👉 Digite o código no carrinho antes de pagar" if o.get("cupom_geral") else "👉 Ative o cupom na página do produto antes de comprar")
    else:
        L.append(f"✅ {B('Por: ' + brl(o['preco']))}" + (f"  (-{o['desconto']}%)" if o.get('desconto') else ""))
    for c in cupons_extras(cfg, o):
        L.append(f"🎟️ Cupom extra: {C(c)}")
    return L


def msg_canal(cfg, o, selo="", assinatura=True):
    t = html.escape(o["titulo"][:150])
    partes = []
    if selo:
        partes.append(f"<b>{selo}</b>")
    partes.append(f"🛍️ <b>{t}</b>")
    partes.append("")
    partes += bloco_preco(cfg, o, True)
    extra = []
    if o.get("nota"):
        extra.append(f"⭐ {o['nota']:.1f}")
    if o.get("vendas"):
        extra.append(f"{o['vendas']} vendidos")
    if extra:
        partes.append(" · ".join(extra))
    partes.append(f"🏬 {o['loja']}" + (" · 🚚 Frete grátis" if o.get("frete_gratis") else ""))
    partes.append(f"🛒 <a href=\"{html.escape(o['link'])}\">Comprar aqui</a>")
    if assinatura and cfg.get("assinatura"):
        partes.append("")
        partes.append(html.escape(cfg["assinatura"]) + (f"\n{cfg['link_do_grupo']}" if cfg.get("link_do_grupo") else ""))
    return "\n".join(partes)


def msg_whatsapp(cfg, o, selo=""):
    p = []
    if selo:
        p.append(f"*{selo}*")
    p.append(f"🛍️ *{o['titulo'][:150]}*")
    p.append("")
    p += bloco_preco(cfg, o, False)
    p.append(f"🏬 {o['loja']}" + (" · 🚚 Frete grátis" if o.get("frete_gratis") else ""))
    p.append("")
    p.append(f"🛒 {o['link']}")
    if cfg.get("assinatura"):
        p.append("")
        p.append(cfg["assinatura"] + (f"\n{cfg['link_do_grupo']}" if cfg.get("link_do_grupo") else ""))
    return "\n".join(p)


# ---------------------------------------------------------------- regras
def passa_filtro_alerta(a, o):
    if o["preco"] < float(a.get("preco_minimo", 0)):
        return False
    if a.get("precisa_ter") and not any(contem(o["titulo"], t) for t in a["precisa_ter"]):
        return False
    if any(contem(o["titulo"], t) for t in a.get("nao_pode_ter", [])):
        return False
    return True


def rodar_alertas(cfg, e, posts_canal):
    for a in cfg.get("alertas_pessoais") or []:
        log(f"\n🔎 Alerta pessoal: {a['nome']}")
        achados = {}
        for fonte in a.get("fontes", FONTES.keys()):
            for b in a.get("buscas", []):
                for o in buscar(fonte, b):
                    if passa_filtro_alerta(a, o):
                        achados[o["chave"]] = o
        if not achados:
            log("  nenhum anúncio válido encontrado")
            continue
        for o in achados.values():
            registrar_preco(e, o)
        melhores = sorted(achados.values(), key=lambda x: x["preco_final"])
        o = melhores[0]
        log(f"  mais barato agora: {brl(o['preco_final'])} — {o['titulo'][:70]} ({o['loja']})")
        alvo, bug = float(a.get("preco_alvo", 0)), float(a.get("preco_bug", 0))
        for o in melhores[:3]:
            med = mediana_historica(e, o["chave"])
            eh_bug = (bug and o["preco_final"] <= bug) or (med and o["preco_final"] <= 0.6 * med)
            eh_bom = alvo and o["preco_final"] <= alvo
            if not (eh_bug or eh_bom):
                continue
            k = f"{a['nome']}|{o['chave']}"
            ant = e["pessoais"].get(k)
            if ant and o["preco_final"] >= ant["preco"] * 0.98 and time.time() - ant["ts"] < 12 * 3600:
                continue      # já avisei esse preço
            selo = "🚨🚨 POSSÍVEL BUG DE PREÇO 🚨🚨" if eh_bug else f"🎯 {a['nome']} no seu preço-alvo"
            txt = msg_canal(cfg, o, selo, assinatura=False)
            if med:
                txt += f"\n\n📊 Preço normal deste anúncio: {brl(med)}"
            enviar_post(ENV["MEU_CHAT_ID"], txt, o.get("imagem"))
            e["pessoais"][k] = {"ts": int(time.time()), "preco": o["preco_final"]}
            log(f"  >>> AVISO enviado: {selo} {brl(o['preco_final'])}")
            if a.get("tambem_postar_no_canal"):
                posts_canal.append((o, "🔥 PREÇO IMPERDÍVEL" if eh_bug else ""))


def oferta_boa_para_canal(c, e, o):
    if (o.get("desconto") or 0) < c.get("desconto_minimo", 35):
        return False
    if o["fonte"] == "shopee":
        if (o.get("nota") or 0) < c.get("nota_minima", 4.5):
            return False
        if (o.get("vendas") or 0) < c.get("vendas_minimas", 30):
            return False
    # desconto "maquiado": se o histórico mostra que costuma custar isso, não é promoção
    med = mediana_historica(e, o["chave"])
    if med and o["preco_final"] > med * 0.95:
        return False
    return True


def rodar_canal(cfg, e, posts_canal):
    c = cfg.get("canal") or {}
    for cat in c.get("categorias") or []:
        log(f"\n🛒 Categoria: {cat['nome']}")
        for b in cat.get("buscas", []):
            for fonte in cat.get("fontes", FONTES.keys()):
                for o in buscar(fonte, b):
                    registrar_preco(e, o)
                    if oferta_boa_para_canal(c, e, o):
                        posts_canal.append((o, ""))


def publicar(cfg, e, posts_canal):
    c = cfg.get("canal") or {}
    hoje = agora().strftime("%Y-%m-%d")
    if e["dia"].get("data") != hoje:
        e["dia"] = {"data": hoje, "posts": 0}
    ini, fim = (c.get("horario_silencioso") or [0, 0])
    silencio = ini <= agora().hour < fim
    horas_rep = c.get("repostar_depois_de_horas", 48)
    # prioridade: selo (bug) primeiro, depois maior desconto
    posts_canal.sort(key=lambda x: (x[1] == "", -(x[0].get("desconto") or 0)))
    feitos, chaves = 0, set()
    for o, selo in posts_canal:
        if o["chave"] in chaves:
            continue
        chaves.add(o["chave"])
        if feitos >= c.get("max_posts_por_rodada", 4) or e["dia"]["posts"] >= c.get("max_posts_por_dia", 40):
            break
        if silencio and not selo:
            continue
        ant = e["postados"].get(o["chave"])
        if ant and time.time() - ant["ts"] < horas_rep * 3600 and o["preco_final"] >= ant["preco"] * 0.95:
            continue
        if o["fonte"] == "mercadolivre" and not (ENV["ML_MATT_WORD"] and ENV["ML_MATT_TOOL"]):
            # Mercado Livre não deixa gerar link de afiliado por robô: vai para você converter
            enviar_post(ENV["MEU_CHAT_ID"],
                        "🟡 <b>Oferta do Mercado Livre — gere seu link de afiliada</b>\n"
                        "1) Abra o link abaixo no app do Mercado Livre\n"
                        "2) Toque em <b>Compartilhar</b> (barra de afiliada) e copie o link\n"
                        "3) Troque o link na mensagem seguinte e poste\n\n" + msg_canal(cfg, o, selo, assinatura=False),
                        o.get("imagem"))
            enviar_texto(ENV["MEU_CHAT_ID"], msg_whatsapp(cfg, o, selo))
            ok = True
        else:
            ok = enviar_post(ENV["CANAL_ID"], msg_canal(cfg, o, selo), o.get("imagem"))
            enviar_texto(ENV["MEU_CHAT_ID"], "📋 Copie e cole no WhatsApp:\n\n" + msg_whatsapp(cfg, o, selo))
        if ok or not ENV["CANAL_ID"]:
            e["postados"][o["chave"]] = {"ts": int(time.time()), "preco": o["preco_final"]}
            e["dia"]["posts"] += 1
            feitos += 1
            log(f"  >>> POSTADO: {brl(o['preco_final'])} -{o.get('desconto')}% {o['titulo'][:60]}")
    log(f"\nPosts nesta rodada: {feitos} (hoje: {e['dia']['posts']})")


# ---------------------------------------------------------------- diagnóstico
def diagnostico(cfg):
    linhas = ["🤖 <b>Diagnóstico do robô</b>", agora().strftime("%d/%m/%Y %H:%M"), ""]
    for fonte in FONTES:
        res = buscar(fonte, "playstation 5")
        s = SAUDE.get(fonte, {})
        if res:
            barato = res[0]
            linhas.append(f"✅ <b>{fonte}</b>: {len(res)} anúncios lidos")
            linhas.append(f"   ex.: {html.escape(barato['titulo'][:60])} — {brl(barato['preco'])}")
            linhas.append(f"   link: {html.escape(barato['link'][:120])}")
        else:
            linhas.append(f"❌ <b>{fonte}</b>: {html.escape(s.get('erro') or 'nenhum resultado')}")
    linhas += ["", "Canal: " + ("configurado ✅" if ENV["CANAL_ID"] else "faltando ❌"),
               "Chaves do Mercado Livre: " + ("configuradas ✅" if ENV["ML_CLIENT_ID"] else "faltando ❌"),
               "Mercado Livre: ofertas vão para você gerar o link de afiliada 🟡",
               "Shopee API: " + ("configurada ✅" if ENV["SHOPEE_APP_ID"] else "faltando ❌")]
    enviar_post(ENV["MEU_CHAT_ID"], "\n".join(linhas))
    if ENV["CANAL_ID"]:
        enviar_post(ENV["CANAL_ID"], "🤖 Teste do robô: se você está vendo isto, o canal está funcionando! ✅")


# ---------------------------------------------------------------- main
def main():
    with open(os.path.join(AQUI, "config.yaml"), encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    if ENV["MODO"] == "diagnostico":
        diagnostico(cfg)
        return
    e = carregar_estado()
    posts = []
    ler_mensagens_do_robo(cfg, e)
    try:
        dos_canais = ler_canais_de_cupons(cfg, e)
        if dos_canais:
            postar_cupons(cfg, e, guardar_cupons(e, dos_canais))
    except Exception as ex:
        log(f"  (leitura dos canais de cupons falhou: {str(ex)[:150]})")
    CUPONS_GERAIS[:] = list(e["cupons_ml"])
    try:
        rodar_alertas(cfg, e, posts)
        rodar_canal(cfg, e, posts)
        publicar(cfg, e, posts)
    finally:
        salvar_estado(e)
    # se uma fonte parou de funcionar, avisa você (no máx. 1x por dia)
    for fonte, s in SAUDE.items():
        if s["ok"] == 0 and s["erro"]:
            k = f"_erro_{fonte}_{agora():%Y-%m-%d}"
            if k not in e["pessoais"]:
                enviar_texto(ENV["MEU_CHAT_ID"], f"⚠️ Robô: a fonte {fonte} não respondeu hoje.\n{s['erro']}")
                e["pessoais"][k] = {"ts": int(time.time()), "preco": 0}
                salvar_estado(e)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        sys.exit(1)
