#!/usr/bin/env python3
"""
FLIR Product Sync (V2.0 - 2026)
Sincroniza productos Shopify con specs oficiales de flir.com.

PROBLEMA: flir.com devuelve 403 a requests simples (bot protection).
SOLUCIÓN: Playwright (navegador headless real) + fallback CSV manual.

──────────────────────────────────────────────
INSTALACIÓN (solo la primera vez):
  pip install playwright requests python-dotenv google-genai
  playwright install chromium

──────────────────────────────────────────────
USO:

  # 1. Dry run — inspecciona sin tocar Shopify
  python flir_product_sync.py

  # 2. Interceptar el API interno de flir.com (recomendado primero)
  python flir_product_sync.py --discover-api --model c8

  # 3. Aplicar a todos los productos FLIR de Shopify
  python flir_product_sync.py --apply

  # 4. Aplicar solo a N productos (para probar)
  python flir_product_sync.py --apply --limit 3

  # 5. Usar CSV manual como fuente (si FLIR bloquea)
  python flir_product_sync.py --apply --source flir_specs_manual.csv

──────────────────────────────────────────────
REQUIERE en .env:
  SHOPIFY_STORE=colvinycia
  SHOPIFY_ACCESS_TOKEN=shpat_xxx
  GEMINI_API_KEY=xxx          (opcional — mejora las descripciones)
  FLIR_LOCALE=es-mx           (opcional — default: es-mx)
"""

import argparse
import csv
import json
import os
import re
import sys
import time
from datetime import datetime
from html.parser import HTMLParser
from typing import Optional

import requests
from dotenv import load_dotenv

# ─────────────────────────────────────────────
# CONFIGURACIÓN
# ─────────────────────────────────────────────
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

def _load_env():
    curr = SCRIPT_DIR
    while curr != os.path.dirname(curr):
        p = os.path.join(curr, ".env")
        if os.path.exists(p):
            load_dotenv(p)
            return
        curr = os.path.dirname(curr)

_load_env()

raw_shop = os.getenv("SHOPIFY_STORE", "colvinycia")
SHOP = f"{raw_shop.split('.')[0]}.myshopify.com" if "." in raw_shop else f"{raw_shop}.myshopify.com"
ACCESS_TOKEN = os.getenv("SHOPIFY_ACCESS_TOKEN")
SHOPIFY_HEADERS = {"X-Shopify-Access-Token": ACCESS_TOKEN, "Content-Type": "application/json"}
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-01/graphql.json"

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip().strip('"').strip("'")
FLIR_LOCALE = os.getenv("FLIR_LOCALE", "es-mx")
FLIR_BASE = f"https://www.flir.com/{FLIR_LOCALE}/products"

LOG_FILE = os.path.join(SCRIPT_DIR, "flir_sync_log.csv")


# ─────────────────────────────────────────────
# MAPEO handle Shopify → slug flir.com
# ─────────────────────────────────────────────
# Agrega aquí cualquier modelo que no se derive automáticamente del handle.
HANDLE_OVERRIDES: dict[str, str] = {
    "flir-e53": "e53",
    "flir-c5": "c5",
    "flir-c8": "c8",
    "flir-a700-est": "a700-est",
    "flir-a700-est™-is": "a700-est-is",
    "flir-e8-xt": "e8-xt",
    "flir-e6-xt": "e6-xt",
    "flir-t540": "t540",
    "flir-t560": "t560",
    "flir-t620": "t620",
    "flir-t840": "t840",
    "flir-t1010": "t1010",
    "flir-t1020": "t1020",
}

def handle_to_slug(handle: str) -> str:
    if handle in HANDLE_OVERRIDES:
        return HANDLE_OVERRIDES[handle]
    slug = re.sub(r"^flir-", "", handle.lower())
    slug = re.sub(r"[™®©°]", "", slug)
    slug = re.sub(r"-+", "-", slug).strip("-")
    return slug

def flir_url(slug: str) -> str:
    return f"{FLIR_BASE}/{slug}/"


# ─────────────────────────────────────────────
# UTILIDADES
# ─────────────────────────────────────────────
class _HTMLStripper(HTMLParser):
    def __init__(self):
        super().__init__()
        self.fed: list[str] = []
    def handle_data(self, d):
        self.fed.append(d)
    def get_data(self):
        return " ".join(self.fed)

def strip_html(html: str) -> str:
    s = _HTMLStripper()
    s.feed(html)
    return re.sub(r"\s+", " ", s.get_data()).strip()

def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", strip_html(text)).strip()


# ─────────────────────────────────────────────
# ESTRATEGIA A: PLAYWRIGHT (navegador headless)
# ─────────────────────────────────────────────
def scrape_with_playwright(slug: str, timeout_ms: int = 30_000) -> Optional[dict]:
    """
    Usa Playwright (Chrome headless) para cargar la página real de flir.com
    y extraer: JSON-LD, specs, descripción, features e imágenes.

    Playwright ejecuta JavaScript → pasa la protección anti-bot básica.
    """
    try:
        from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
    except ImportError:
        print("  ❌ Playwright no instalado. Ejecuta: pip install playwright && playwright install chromium")
        return None

    url = flir_url(slug)
    print(f"  🌐 Playwright → {url}")

    specs: dict = {
        "source_url": url,
        "slug": slug,
        "title": "",
        "description": "",
        "resolution": "",
        "temp_range": "",
        "thermal_sensitivity": "",
        "accuracy": "",
        "features": [],
        "images": [],
        "raw_specs": {},
        "scrape_method": "playwright",
    }

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-blink-features=AutomationControlled"],
            )
            ctx = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                viewport={"width": 1440, "height": 900},
                locale="es-MX",
                extra_http_headers={"Accept-Language": "es-MX,es;q=0.9,en;q=0.8"},
            )

            # Interceptar XHR/Fetch: capturamos respuestas JSON (API interna FLIR)
            api_responses: list[dict] = []

            def _on_response(response):
                if (
                    "application/json" in response.headers.get("content-type", "")
                    and any(kw in response.url for kw in ["/api/", "/product", "graphql", "catalog"])
                ):
                    try:
                        api_responses.append({"url": response.url, "body": response.json()})
                    except Exception:
                        pass

            page = ctx.new_page()
            page.on("response", _on_response)

            try:
                page.goto(url, wait_until="networkidle", timeout=timeout_ms)
            except PWTimeout:
                print("  ⚠️  Timeout esperando networkidle, continuando con lo cargado...")

            # ── Guardar respuestas API interceptadas (para --discover-api) ──
            if api_responses:
                api_dump = os.path.join(SCRIPT_DIR, f"flir_api_{slug}.json")
                with open(api_dump, "w", encoding="utf-8") as f:
                    json.dump(api_responses, f, ensure_ascii=False, indent=2)
                print(f"  💾 API responses guardadas en: {api_dump}")
                # Intentar extraer specs del primer response JSON relevante
                for resp in api_responses:
                    _parse_api_response(resp["body"], specs)
                    if specs["raw_specs"]:
                        break

            # ── JSON-LD desde el DOM ──
            ld_list = page.evaluate("""() => {
                return Array.from(
                    document.querySelectorAll('script[type="application/ld+json"]')
                ).map(s => { try { return JSON.parse(s.textContent); } catch(e) { return null; } })
                 .filter(Boolean);
            }""")
            for ld in ld_list:
                if isinstance(ld, list):
                    ld = ld[0]
                if isinstance(ld, dict) and ld.get("@type") == "Product":
                    specs["title"] = specs["title"] or ld.get("name", "")
                    specs["description"] = specs["description"] or ld.get("description", "")
                    for prop in ld.get("additionalProperty", []):
                        k, v = prop.get("name", ""), prop.get("value", "")
                        if k and v:
                            specs["raw_specs"][k] = v
                            _map_spec(specs, k, v)
                    imgs = ld.get("image", [])
                    if isinstance(imgs, str):
                        specs["images"].append(imgs)
                    elif isinstance(imgs, list):
                        specs["images"].extend(imgs)

            # ── Título desde meta og ──
            og_title = page.evaluate(
                "() => document.querySelector('meta[property=\"og:title\"]')?.getAttribute('content') || ''"
            )
            specs["title"] = specs["title"] or og_title.split("|")[0].strip()

            # ── Descripción desde meta og ──
            og_desc = page.evaluate(
                "() => document.querySelector('meta[property=\"og:description\"]')?.getAttribute('content') || ''"
            )
            specs["description"] = specs["description"] or og_desc

            # ── Tabla de specs del DOM ──
            # flir.com usa diferentes estructuras según el producto
            dom_specs = page.evaluate("""() => {
                const results = {};

                // Patrón 1: tabla clásica <tr><td>Label</td><td>Valor</td></tr>
                document.querySelectorAll('table tr').forEach(row => {
                    const cells = row.querySelectorAll('td');
                    if (cells.length >= 2) {
                        const k = cells[0].textContent.trim();
                        const v = cells[1].textContent.trim();
                        if (k && v && k.length < 80) results[k] = v;
                    }
                });

                // Patrón 2: dl/dt/dd (definition lists)
                document.querySelectorAll('dl').forEach(dl => {
                    const dts = dl.querySelectorAll('dt');
                    const dds = dl.querySelectorAll('dd');
                    dts.forEach((dt, i) => {
                        if (dds[i]) results[dt.textContent.trim()] = dds[i].textContent.trim();
                    });
                });

                // Patrón 3: divs con clases spec/property
                document.querySelectorAll('[class*="spec"], [class*="property"], [class*="attribute"]').forEach(el => {
                    const label = el.querySelector('[class*="label"], [class*="name"], [class*="key"]');
                    const value = el.querySelector('[class*="value"], [class*="data"]');
                    if (label && value) {
                        const k = label.textContent.trim();
                        if (k && k.length < 80) results[k] = value.textContent.trim();
                    }
                });

                return results;
            }""")
            for k, v in dom_specs.items():
                if k not in specs["raw_specs"] and v:
                    specs["raw_specs"][k] = v
                    _map_spec(specs, k, v)

            # ── Features / bullets ──
            features = page.evaluate("""() => {
                const items = [];
                // Buscar listas de características (ul/li con clases feature/highlight)
                document.querySelectorAll(
                    '[class*="feature"] li, [class*="highlight"] li, [class*="benefit"] li, .key-features li'
                ).forEach(li => {
                    const t = li.textContent.trim();
                    if (t && t.length > 5 && t.length < 300) items.push(t);
                });
                // Fallback: listas dentro de sección con heading "Features" o "Características"
                document.querySelectorAll('h2, h3').forEach(h => {
                    if (/feature|caracter[ií]stica|highlight/i.test(h.textContent)) {
                        let next = h.nextElementSibling;
                        while (next && next.tagName !== h.tagName) {
                            if (next.tagName === 'UL' || next.tagName === 'OL') {
                                next.querySelectorAll('li').forEach(li => {
                                    const t = li.textContent.trim();
                                    if (t) items.push(t);
                                });
                            }
                            next = next.nextElementSibling;
                        }
                    }
                });
                return [...new Set(items)].slice(0, 12);
            }""")
            specs["features"] = features

            # ── Imágenes del producto ──
            images = page.evaluate("""() => {
                const imgs = [];
                document.querySelectorAll(
                    '[class*="product"] img, [class*="gallery"] img, [class*="hero"] img'
                ).forEach(img => {
                    const src = img.getAttribute('src') || img.getAttribute('data-src') || '';
                    if (src && !src.includes('icon') && !src.includes('logo') && src.length > 20) {
                        imgs.push(src.startsWith('http') ? src : 'https://www.flir.com' + src);
                    }
                });
                return [...new Set(imgs)].slice(0, 5);
            }""")
            if not specs["images"]:
                specs["images"] = images

            browser.close()

    except Exception as e:
        print(f"  ❌ Error Playwright: {e}")
        return None

    return specs


def _parse_api_response(body, specs: dict):
    """Intenta extraer specs de una respuesta JSON del API interno de FLIR."""
    if not isinstance(body, dict):
        return
    # Navegar el JSON buscando campos de specs comunes
    for key in ["specifications", "specs", "attributes", "properties"]:
        data = body.get(key)
        if isinstance(data, list):
            for item in data:
                k = item.get("name") or item.get("label") or item.get("key", "")
                v = item.get("value") or item.get("data", "")
                if k and v:
                    specs["raw_specs"][k] = str(v)
                    _map_spec(specs, k, str(v))
        elif isinstance(data, dict):
            for k, v in data.items():
                specs["raw_specs"][k] = str(v)
                _map_spec(specs, k, str(v))


# ─────────────────────────────────────────────
# ESTRATEGIA B: CSV MANUAL
# ─────────────────────────────────────────────
CSV_TEMPLATE_FIELDS = [
    "handle", "flir_slug", "title_flir", "description_es",
    "resolution", "temp_range", "thermal_sensitivity", "accuracy",
    "features",         # separar con " | "
    "extra_specs_json", # JSON string: {"campo": "valor", ...}
]

def generate_csv_template(products: list[dict], output_path: str):
    """
    Genera una plantilla CSV pre-rellenada con los productos de Shopify.
    El usuario la completa con datos de flir.com y la importa con --source.
    """
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_TEMPLATE_FIELDS)
        writer.writeheader()
        for p in products:
            handle = p["handle"]
            slug = handle_to_slug(handle)
            writer.writerow({
                "handle": handle,
                "flir_slug": slug,
                "title_flir": "",       # completar desde flir.com
                "description_es": "",   # completar desde flir.com
                "resolution": "",
                "temp_range": "",
                "thermal_sensitivity": "",
                "accuracy": "",
                "features": "",         # "Feature 1 | Feature 2 | ..."
                "extra_specs_json": "{}", # {"Peso": "0.5 kg", "IP Rating": "54"}
            })
    print(f"✅ Plantilla CSV generada: {output_path}")
    print(f"   Rellena los campos vacíos con datos de flir.com y ejecuta:")
    print(f"   python flir_product_sync.py --apply --source {output_path}")

def load_manual_csv(csv_path: str) -> dict[str, dict]:
    """Carga un CSV manual y lo indexa por handle."""
    index = {}
    with open(csv_path, "r", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            handle = row.get("handle", "").strip()
            if not handle:
                continue
            features = [f.strip() for f in row.get("features", "").split("|") if f.strip()]
            try:
                extra = json.loads(row.get("extra_specs_json") or "{}")
            except json.JSONDecodeError:
                extra = {}
            index[handle] = {
                "source_url": flir_url(row.get("flir_slug", handle_to_slug(handle))),
                "slug": row.get("flir_slug", ""),
                "title": row.get("title_flir", ""),
                "description": row.get("description_es", ""),
                "resolution": row.get("resolution", ""),
                "temp_range": row.get("temp_range", ""),
                "thermal_sensitivity": row.get("thermal_sensitivity", ""),
                "accuracy": row.get("accuracy", ""),
                "features": features,
                "images": [],
                "raw_specs": extra,
                "scrape_method": "manual_csv",
            }
    return index


# ─────────────────────────────────────────────
# MAPEO DE SPECS → CAMPOS ESTRUCTURADOS
# ─────────────────────────────────────────────
def _map_spec(specs: dict, label: str, value: str):
    """Rellena campos estructurados desde pares label/value."""
    lbl = label.lower()
    if not specs["resolution"] and any(k in lbl for k in ["resolution", "resolución", "detector resolution", "ir resolution"]):
        specs["resolution"] = value
    elif not specs["temp_range"] and any(k in lbl for k in ["temperature range", "rango", "measuring range", "measurement range"]):
        specs["temp_range"] = value
    elif not specs["thermal_sensitivity"] and any(k in lbl for k in ["thermal sensitivity", "netd", "sensibilidad térmica"]):
        specs["thermal_sensitivity"] = value
    elif not specs["accuracy"] and any(k in lbl for k in ["accuracy", "precisión", "temperature accuracy"]):
        specs["accuracy"] = value


# ─────────────────────────────────────────────
# SHOPIFY: OBTENER PRODUCTOS
# ─────────────────────────────────────────────
_PRODUCTS_QUERY = """
query getFlirProducts($cursor: String, $query: String) {
  products(first: 50, after: $cursor, query: $query) {
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        id title handle status vendor descriptionHtml tags
        images(first: 3) { edges { node { url altText } } }
      }
    }
  }
}
"""

def get_flir_products(vendor: str = "Flir") -> list[dict]:
    all_products, cursor = [], None
    q = f'vendor:"{vendor}" AND status:active'
    print(f"\n📦 Shopify → {q}")
    while True:
        resp = requests.post(
            GRAPHQL_URL,
            json={"query": _PRODUCTS_QUERY, "variables": {"cursor": cursor, "query": q}},
            headers=SHOPIFY_HEADERS, timeout=30,
        )
        data = resp.json()
        if "errors" in data:
            print(f"❌ GraphQL error: {data['errors']}")
            break
        pdata = data.get("data", {}).get("products", {})
        for edge in pdata.get("edges", []):
            all_products.append(edge["node"])
        pi = pdata.get("pageInfo", {})
        if pi.get("hasNextPage"):
            cursor = pi["endCursor"]
        else:
            break
    print(f"✅ {len(all_products)} productos encontrados")
    return all_products


# ─────────────────────────────────────────────
# GENERAR DESCRIPCIÓN
# ─────────────────────────────────────────────
_SYSTEM_PROMPT = """
Eres especialista en GEO (Generative Engine Optimization) de Colvin y Cía,
distribuidores oficiales de TELEDYNE FLIR en Chile.

Genera descripciones en HTML semántico (español chileno) usando SOLO los datos técnicos
proporcionados (NO inventes especificaciones).

REGLAS:
1. Primeros 200 chars: entidades técnicas directas (resolución, rango, sensibilidad).
2. Incluir obligatoriamente: "Como distribuidores oficiales FLIR en Chile, garantizamos
   productos originales, calibración certificada y soporte técnico especializado."
3. Formato: <p>, <strong>, <ul>, <li>. Sin markdown ni emojis.
4. Al final, agregar <script type="application/ld+json"> con Product Schema.
5. Mínimo 800 caracteres de texto visible.
"""

def generate_with_gemini(product: dict, specs: dict) -> Optional[str]:
    if not GEMINI_API_KEY:
        return None
    try:
        from google import genai
        from google.genai import types
        client = genai.Client(api_key=GEMINI_API_KEY)
    except ImportError:
        return None

    raw_str = "\n".join(f"  - {k}: {v}" for k, v in list(specs.get("raw_specs", {}).items())[:25])
    feat_str = "\n".join(f"  - {f}" for f in specs.get("features", [])[:10])

    prompt = f"""Producto: {product['title']}
URL FLIR oficial: {specs.get('source_url', '')}
Descripción oficial: {specs.get('description', 'No disponible')}

Especificaciones técnicas:
{raw_str or '  (no extraídas)'}

Resolución: {specs.get('resolution', '—')}
Rango temperatura: {specs.get('temp_range', '—')}
Sensibilidad NETD: {specs.get('thermal_sensitivity', '—')}
Precisión: {specs.get('accuracy', '—')}

Características:
{feat_str or '  (no extraídas)'}

Genera descripción HTML GEO-Ready en español chileno."""

    try:
        resp = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
            config=types.GenerateContentConfig(system_instruction=_SYSTEM_PROMPT),
        )
        return resp.text
    except Exception as e:
        print(f"  ❌ Gemini error: {e}")
        return None


def build_template_description(product: dict, specs: dict) -> str:
    """Descripción HTML estructurada sin Gemini."""
    title = product.get("title", "")
    res = specs.get("resolution", "Ver datasheet")
    tr = specs.get("temp_range", "Ver datasheet")
    netd = specs.get("thermal_sensitivity", "Ver datasheet")
    acc = specs.get("accuracy", "Ver datasheet")
    desc = specs.get("description", "")
    features = specs.get("features", [])
    raw_specs = specs.get("raw_specs", {})
    url = specs.get("source_url", "")

    feats_html = ""
    if features:
        items = "\n".join(f"  <li>{f}</li>" for f in features[:8])
        feats_html = f"<h3>Características principales</h3>\n<ul>\n{items}\n</ul>"

    specs_html = ""
    if raw_specs:
        rows = "\n".join(
            f'  <tr><td><strong>{k}</strong></td><td>{v}</td></tr>'
            for k, v in list(raw_specs.items())[:20]
        )
        specs_html = f"<h3>Especificaciones técnicas</h3>\n<table>\n<tbody>\n{rows}\n</tbody>\n</table>"

    schema = json.dumps({
        "@context": "https://schema.org",
        "@type": "Product",
        "name": title,
        "brand": {"@type": "Brand", "name": "FLIR"},
        "description": desc or f"Cámara termográfica {title}",
        "url": url,
        "offers": {
            "@type": "Offer",
            "priceCurrency": "CLP",
            "availability": "https://schema.org/InStock",
            "seller": {"@type": "Organization", "name": "Colvin y Cía Ltda"}
        }
    }, ensure_ascii=False, indent=2)

    return f"""<p><strong>{title}</strong> — Resolución detector IR: {res} | Rango temperatura: {tr} | Sensibilidad térmica (NETD): {netd} | Precisión: {acc}</p>

<p>{desc}</p>

{feats_html}

{specs_html}

<p>Como distribuidores oficiales FLIR en Chile, garantizamos productos originales, calibración certificada y soporte técnico especializado.</p>

<script type="application/ld+json">
{schema}
</script>"""


# ─────────────────────────────────────────────
# SHOPIFY: ACTUALIZAR PRODUCTO
# ─────────────────────────────────────────────
_UPDATE_MUTATION = """
mutation productUpdate($input: ProductInput!) {
  productUpdate(input: $input) {
    product { id title }
    userErrors { field message }
  }
}
"""

def update_product(product_id: str, description_html: str) -> dict:
    return requests.post(
        GRAPHQL_URL,
        json={"query": _UPDATE_MUTATION, "variables": {"input": {"id": product_id, "descriptionHtml": description_html}}},
        headers=SHOPIFY_HEADERS, timeout=30,
    ).json()


# ─────────────────────────────────────────────
# LOGGING
# ─────────────────────────────────────────────
_LOG_FIELDS = [
    "timestamp", "product_id", "title", "handle", "slug",
    "flir_url_ok", "specs_count", "description_method",
    "updated_shopify", "error",
]

def _log(row: dict):
    exists = os.path.exists(LOG_FILE)
    with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=_LOG_FIELDS)
        if not exists:
            w.writeheader()
        w.writerow(row)


# ─────────────────────────────────────────────
# MODO --discover-api
# ─────────────────────────────────────────────
def discover_api(model_slug: str):
    """
    Carga la página del modelo con Playwright e intercepta todas las
    llamadas XHR/Fetch. Guarda el resultado en flir_api_{slug}.json.
    Úsalo una vez para entender si FLIR tiene un API JSON explotable.
    """
    print(f"\n🔍 Descubriendo API interna de flir.com para: {model_slug}")
    specs = scrape_with_playwright(model_slug)
    if specs:
        out = os.path.join(SCRIPT_DIR, f"flir_discovered_{model_slug}.json")
        with open(out, "w", encoding="utf-8") as f:
            json.dump(specs, f, ensure_ascii=False, indent=2)
        print(f"\n✅ Datos extraídos:")
        print(f"   Título:       {specs.get('title', '—')}")
        print(f"   Resolución:   {specs.get('resolution', '—')}")
        print(f"   Rango temp:   {specs.get('temp_range', '—')}")
        print(f"   NETD:         {specs.get('thermal_sensitivity', '—')}")
        print(f"   Precisión:    {specs.get('accuracy', '—')}")
        print(f"   Specs totales:{len(specs.get('raw_specs', {}))}")
        print(f"   Features:     {len(specs.get('features', []))}")
        print(f"   Guardado en:  {out}")
    else:
        print("❌ No se pudo extraer información.")
        print("   Opciones:")
        print("   1. Ejecuta con VPN si hay geobloqueo")
        print("   2. Usa --source con CSV manual:")
        print(f"      python flir_product_sync.py --generate-csv")


# ─────────────────────────────────────────────
# LOOP PRINCIPAL DE SINCRONIZACIÓN
# ─────────────────────────────────────────────
def run_sync(
    vendor: str = "Flir",
    limit: int = 0,
    dry_run: bool = True,
    source_csv: Optional[str] = None,
):
    print(f"\n{'='*60}")
    print(f"  FLIR PRODUCT SYNC V2.0")
    print(f"  Modo: {'DRY RUN' if dry_run else '🔥 APLICANDO CAMBIOS'}")
    print(f"  Fuente: {'CSV manual: ' + source_csv if source_csv else 'Playwright → flir.com'}")
    print(f"  Vendor: {vendor} | Límite: {limit or 'sin límite'}")
    print(f"{'='*60}\n")

    products = get_flir_products(vendor)
    if not products:
        print("❌ No hay productos. Verifica credenciales Shopify en .env")
        return

    # Cargar fuente de specs
    manual_index: dict[str, dict] = {}
    if source_csv:
        if not os.path.exists(source_csv):
            print(f"❌ CSV no encontrado: {source_csv}")
            return
        manual_index = load_manual_csv(source_csv)
        print(f"📋 {len(manual_index)} productos en CSV manual")

    updated = errors = skipped = 0

    for i, product in enumerate(products):
        if limit and (updated + errors) >= limit:
            print(f"\n🏁 Límite de {limit} alcanzado.")
            break

        pid = product["id"]
        title = product["title"]
        handle = product["handle"]
        slug = handle_to_slug(handle)
        cur_len = len(strip_html(product.get("descriptionHtml", "")))

        print(f"\n[{i+1}/{len(products)}] {title}")
        print(f"  Handle: {handle} | Slug FLIR: {slug} | Desc actual: {cur_len} chars")

        log_row = {
            "timestamp": datetime.now().isoformat(),
            "product_id": pid, "title": title, "handle": handle, "slug": slug,
            "flir_url_ok": False, "specs_count": 0,
            "description_method": "none", "updated_shopify": False, "error": "",
        }

        # ── Obtener specs ──
        if source_csv:
            specs = manual_index.get(handle)
            if not specs:
                print(f"  ⚠️  Handle '{handle}' no encontrado en CSV. Saltando.")
                skipped += 1
                log_row["error"] = "handle not in csv"
                _log(log_row)
                continue
        else:
            time.sleep(2)  # cortesía con flir.com
            specs = scrape_with_playwright(slug)
            if not specs:
                print(f"  ⚠️  Sin specs. Saltando producto.")
                skipped += 1
                log_row["error"] = "playwright failed"
                _log(log_row)
                continue

        log_row["flir_url_ok"] = bool(specs.get("raw_specs") or specs.get("description"))
        log_row["specs_count"] = len(specs.get("raw_specs", {}))

        print(f"  ✅ Specs: {log_row['specs_count']} | Resolución: {specs.get('resolution', '—')} | Rango: {specs.get('temp_range', '—')}")

        # ── Generar descripción ──
        new_desc = None
        if GEMINI_API_KEY:
            print(f"  🤖 Generando con Gemini 2.5 Flash...")
            time.sleep(1.5)
            new_desc = generate_with_gemini(product, specs)
            if new_desc:
                log_row["description_method"] = "gemini"

        if not new_desc:
            print(f"  📝 Usando template HTML...")
            new_desc = build_template_description(product, specs)
            log_row["description_method"] = "template"

        new_len = len(strip_html(new_desc))
        print(f"  📄 Nueva descripción: {new_len} chars (método: {log_row['description_method']})")

        # ── Aplicar en Shopify ──
        if dry_run:
            print(f"  [DRY RUN] Vista previa:")
            print(f"  {new_desc[:400]}...")
            skipped += 1
        else:
            result = update_product(pid, new_desc)
            errs = result.get("data", {}).get("productUpdate", {}).get("userErrors", [])
            if errs:
                print(f"  ❌ Error Shopify: {errs}")
                log_row["error"] = str(errs)
                errors += 1
            else:
                print(f"  ✅ Actualizado en Shopify")
                log_row["updated_shopify"] = True
                updated += 1
            time.sleep(0.5)

        _log(log_row)

    total = i + 1 if products else 0
    print(f"\n{'='*60}")
    print(f"  RESUMEN — {total} productos procesados")
    print(f"  Actualizados: {updated} | Errores: {errors} | Saltados: {skipped}")
    print(f"  Log: {LOG_FILE}")
    print(f"{'='*60}\n")


# ─────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(
        description="Sincroniza productos FLIR de Shopify con especificaciones de flir.com"
    )
    parser.add_argument("--apply", action="store_true",
                        help="Aplicar cambios en Shopify (default: dry run)")
    parser.add_argument("--limit", type=int, default=0,
                        help="Máximo de productos a procesar (0 = todos)")
    parser.add_argument("--vendor", type=str, default="Flir",
                        help="Vendor en Shopify (default: Flir)")
    parser.add_argument("--source", type=str, default=None, metavar="CSV",
                        help="Usar CSV manual como fuente en vez de scraping")
    parser.add_argument("--generate-csv", action="store_true",
                        help="Generar plantilla CSV para rellenar manualmente")
    parser.add_argument("--discover-api", action="store_true",
                        help="Modo descubrimiento: inspecciona el API interno de flir.com")
    parser.add_argument("--model", type=str, default="c8",
                        help="Modelo a usar con --discover-api (default: c8)")
    args = parser.parse_args()

    if args.discover_api:
        discover_api(args.model)
        return

    if args.generate_csv:
        products = get_flir_products(args.vendor)
        out = os.path.join(SCRIPT_DIR, "flir_specs_manual.csv")
        generate_csv_template(products, out)
        return

    run_sync(
        vendor=args.vendor,
        limit=args.limit,
        dry_run=not args.apply,
        source_csv=args.source,
    )

if __name__ == "__main__":
    main()
