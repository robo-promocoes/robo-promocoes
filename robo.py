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
    "ML_MATT_WORD", "ML_MATT_TOOL", "MODO"]}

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
    for grupo in ("postados", "pessoais"):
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


def mercadolivre_buscar(palavra):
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
        raise RuntimeError("Mercado Livre não devolveu a lista (página mudou ou bloqueou o robô)")
    return out


FONTES = {"shopee": shopee_buscar, "mercadolivre": mercadolivre_buscar}
SAUDE = {}   # fonte -> {"ok": n, "erro": msg}


def buscar(fonte, palavra):
    try:
        res = FONTES[fonte](palavra)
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


# ---------------------------------------------------------------- mensagens
def linhas_cupom(cfg, o):
    cups = list((cfg.get("cupons") or {}).get(o["fonte"]) or [])
    if o.get("cupom_loja"):
        cups.insert(0, o["cupom_loja"])
    return cups


def msg_canal(cfg, o, selo="", assinatura=True):
    t = html.escape(o["titulo"][:150])
    partes = []
    if selo:
        partes.append(f"<b>{selo}</b>")
    partes.append(f"🛍️ <b>{t}</b>")
    if o.get("preco_original") and o["preco_original"] > o["preco"]:
        partes.append(f"❌ <s>{brl(o['preco_original'])}</s>")
        partes.append(f"✅ <b>{brl(o['preco'])}</b>  (-{o['desconto']}%)")
    else:
        partes.append(f"✅ <b>{brl(o['preco'])}</b>")
    for c in linhas_cupom(cfg, o):
        partes.append(f"🎟️ Cupom: <code>{html.escape(c)}</code>")
    extra = []
    if o.get("nota"):
        extra.append(f"⭐ {o['nota']:.1f}")
    if o.get("vendas"):
        extra.append(f"{o['vendas']} vendidos")
    if extra:
        partes.append(" · ".join(extra))
    partes.append(f"🏬 {o['loja']}")
    partes.append(f"👉 <a href=\"{html.escape(o['link'])}\">Comprar aqui</a>")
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
    if o.get("preco_original") and o["preco_original"] > o["preco"]:
        p.append(f"❌ ~{brl(o['preco_original'])}~")
        p.append(f"✅ *{brl(o['preco'])}* (-{o['desconto']}%)")
    else:
        p.append(f"✅ *{brl(o['preco'])}*")
    for c in linhas_cupom(cfg, o):
        p.append(f"🎟️ Cupom: *{c}*")
    p.append(f"🏬 {o['loja']}")
    p.append("")
    p.append(f"👉 {o['link']}")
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
        melhores = sorted(achados.values(), key=lambda x: x["preco"])
        o = melhores[0]
        log(f"  mais barato agora: {brl(o['preco'])} — {o['titulo'][:70]} ({o['loja']})")
        alvo, bug = float(a.get("preco_alvo", 0)), float(a.get("preco_bug", 0))
        for o in melhores[:3]:
            med = mediana_historica(e, o["chave"])
            eh_bug = (bug and o["preco"] <= bug) or (med and o["preco"] <= 0.6 * med)
            eh_bom = alvo and o["preco"] <= alvo
            if not (eh_bug or eh_bom):
                continue
            k = f"{a['nome']}|{o['chave']}"
            ant = e["pessoais"].get(k)
            if ant and o["preco"] >= ant["preco"] * 0.98 and time.time() - ant["ts"] < 12 * 3600:
                continue      # já avisei esse preço
            selo = "🚨🚨 POSSÍVEL BUG DE PREÇO 🚨🚨" if eh_bug else f"🎯 {a['nome']} no seu preço-alvo"
            txt = msg_canal(cfg, o, selo, assinatura=False)
            if med:
                txt += f"\n\n📊 Preço normal deste anúncio: {brl(med)}"
            enviar_post(ENV["MEU_CHAT_ID"], txt, o.get("imagem"))
            e["pessoais"][k] = {"ts": int(time.time()), "preco": o["preco"]}
            log(f"  >>> AVISO enviado: {selo} {brl(o['preco'])}")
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
    if med and o["preco"] > med * 0.95:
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
        if ant and time.time() - ant["ts"] < horas_rep * 3600 and o["preco"] >= ant["preco"] * 0.95:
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
            e["postados"][o["chave"]] = {"ts": int(time.time()), "preco": o["preco"]}
            e["dia"]["posts"] += 1
            feitos += 1
            log(f"  >>> POSTADO: {brl(o['preco'])} -{o.get('desconto')}% {o['titulo'][:60]}")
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
