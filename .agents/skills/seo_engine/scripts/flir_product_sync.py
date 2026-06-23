#!/usr/bin/env python3
"""
FLIR Product Sync (V1.0 - 2026)
Sincroniza productos Shopify con specs oficiales de flir.com y genera
descripciones GEO-Ready en español usando Gemini 2.5 Flash.

USO:
  python flir_product_sync.py                     # Dry run (no escribe en Shopify)
  python flir_product_sync.py --apply             # Aplica cambios en Shopify
  python flir_product_sync.py --limit 5 --apply  # Aplica en máximo 5 productos
  python flir_product_sync.py --vendor "Flir"    # Filtra por vendor específico

REQUIERE en .env:
  SHOPIFY_STORE=colvinycia
  SHOPIFY_ACCESS_TOKEN=shpat_xxx
  GEMINI_API_KEY=xxx  (opcional, mejora las descripciones)
"""

import requests
import json
import os
import time
import re
import csv
import argparse
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import urljoin, quote

from dotenv import load_dotenv

# ─────────────────────────────────────────────
# CONFIGURACIÓN
# ─────────────────────────────────────────────
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

def load_env_recursive():
    curr = SCRIPT_DIR
    while curr != os.path.dirname(curr):
        p = os.path.join(curr, ".env")
        if os.path.exists(p):
            load_dotenv(p)
            print(f"✅ .env cargado desde: {p}")
            return True
        curr = os.path.dirname(curr)
    return False

load_env_recursive()

raw_shop = os.getenv("SHOPIFY_STORE", "colvinycia")
SHOP = f"{raw_shop.split('.')[0]}.myshopify.com" if "." in raw_shop else f"{raw_shop}.myshopify.com"
ACCESS_TOKEN = os.getenv("SHOPIFY_ACCESS_TOKEN")
SHOPIFY_HEADERS = {
    "X-Shopify-Access-Token": ACCESS_TOKEN,
    "Content-Type": "application/json"
}

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip().strip('"').strip("'")

FLIR_BASE_URL = "https://www.flir.com"
SCRAPE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.5",
}

LOG_FILE = os.path.join(SCRIPT_DIR, "flir_sync_log.csv")

# ─────────────────────────────────────────────
# UTILIDADES HTML
# ─────────────────────────────────────────────
class HTMLStripper(HTMLParser):
    def __init__(self):
        super().__init__()
        self.reset()
        self.fed = []
    def handle_data(self, d):
        self.fed.append(d)
    def get_data(self):
        return " ".join(self.fed)

def strip_html(html: str) -> str:
    s = HTMLStripper()
    s.feed(html)
    return s.get_data()


# ─────────────────────────────────────────────
# MAPEO: handle Shopify → slug FLIR.com
# ─────────────────────────────────────────────
HANDLE_OVERRIDES = {
    # Si el handle no coincide con la URL de FLIR, agrégalo aquí
    # "handle-shopify": "slug-en-flir.com",
    "flir-e53": "e53",
    "flir-c5": "c5",
    "flir-a700-est": "a700-est",
    "flir-a700-est™-is": "a700-est-is",
    "flir-e8-xt": "e8-xt",
    "flir-e6-xt": "e6-xt",
    "flir-e4-xt": "e4-xt",
    "flir-t540": "t540",
    "flir-t560": "t560",
    "flir-t620": "t620",
    "flir-t840": "t840",
    "flir-t1010": "t1010",
    "flir-t1020": "t1020",
    "flir-t1030sc": "t1030sc",
    "flir-t1050sc": "t1050sc",
}

def handle_to_flir_slug(handle: str) -> str:
    """Convierte un Shopify handle a un posible slug de flir.com."""
    if handle in HANDLE_OVERRIDES:
        return HANDLE_OVERRIDES[handle]

    slug = handle.lower()
    # Remover prefijo "flir-"
    slug = re.sub(r"^flir-", "", slug)
    # Limpiar caracteres especiales (™, ®, ©, etc.)
    slug = re.sub(r"[™®©]", "", slug)
    # Reemplazar guiones múltiples
    slug = re.sub(r"-+", "-", slug).strip("-")
    return slug


def build_flir_url(slug: str) -> str:
    return f"{FLIR_BASE_URL}/products/{slug}/"


# ─────────────────────────────────────────────
# SHOPIFY: OBTENER PRODUCTOS
# ─────────────────────────────────────────────
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-01/graphql.json"

PRODUCTS_QUERY = """
query getAllFlirProducts($cursor: String, $query: String) {
  products(first: 50, after: $cursor, query: $query) {
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        id
        title
        handle
        status
        vendor
        descriptionHtml
        tags
        images(first: 1) {
          edges { node { url altText } }
        }
        metafields(first: 10, namespace: "flir") {
          edges {
            node { key value }
          }
        }
      }
    }
  }
}
"""

def get_flir_products(vendor: str = "Flir") -> list[dict]:
    """Obtiene todos los productos FLIR activos de Shopify."""
    all_products = []
    cursor = None
    query_filter = f'vendor:"{vendor}" AND status:active'

    print(f"\n📦 Consultando Shopify: {query_filter}")

    while True:
        variables = {"cursor": cursor, "query": query_filter}
        resp = requests.post(
            GRAPHQL_URL,
            json={"query": PRODUCTS_QUERY, "variables": variables},
            headers=SHOPIFY_HEADERS,
            timeout=30
        )
        data = resp.json()

        if "errors" in data:
            print(f"❌ Error GraphQL: {data['errors']}")
            break

        products_data = data.get("data", {}).get("products", {})
        edges = products_data.get("edges", [])
        page_info = products_data.get("pageInfo", {})

        for edge in edges:
            node = edge["node"]
            all_products.append(node)

        if page_info.get("hasNextPage"):
            cursor = page_info["endCursor"]
            print(f"  ↳ Página siguiente... ({len(all_products)} productos)")
        else:
            break

    print(f"✅ {len(all_products)} productos FLIR encontrados en Shopify")
    return all_products


# ─────────────────────────────────────────────
# SCRAPING: FLIR.COM
# ─────────────────────────────────────────────
def scrape_flir_product(slug: str) -> dict | None:
    """
    Intenta obtener specs del producto desde flir.com.
    Retorna un dict con specs o None si no se encuentra.
    """
    url = build_flir_url(slug)
    print(f"  🌐 Scraping: {url}")

    try:
        resp = requests.get(url, headers=SCRAPE_HEADERS, timeout=20, allow_redirects=True)

        if resp.status_code == 404:
            print(f"  ⚠️  404 — Producto no encontrado en flir.com: {url}")
            return None
        if resp.status_code != 200:
            print(f"  ⚠️  HTTP {resp.status_code} para {url}")
            return None

        # Parsear HTML con stdlib (sin dependencia de BeautifulSoup)
        html = resp.text
        specs = parse_flir_page(html, url)
        return specs

    except requests.exceptions.Timeout:
        print(f"  ⚠️  Timeout al acceder a flir.com")
        return None
    except requests.exceptions.RequestException as e:
        print(f"  ⚠️  Error de red: {e}")
        return None


def _extract_between(text: str, start: str, end: str) -> str:
    """Extrae texto entre dos delimitadores."""
    idx_s = text.find(start)
    if idx_s == -1:
        return ""
    idx_s += len(start)
    idx_e = text.find(end, idx_s)
    if idx_e == -1:
        return text[idx_s:idx_s + 500]
    return text[idx_s:idx_e]


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", strip_html(text)).strip()


def parse_flir_page(html: str, url: str) -> dict:
    """
    Extrae specs clave de una página de producto flir.com.
    Usa regex + parsing básico (sin BeautifulSoup).
    """
    specs = {
        "source_url": url,
        "title": "",
        "description": "",
        "resolution": "",
        "temp_range": "",
        "thermal_sensitivity": "",
        "accuracy": "",
        "features": [],
        "raw_specs": {},
    }

    # Título del producto
    title_match = re.search(r"<title>([^<]+)</title>", html, re.IGNORECASE)
    if title_match:
        specs["title"] = _clean(title_match.group(1).split("|")[0])

    # JSON-LD estructurado (la forma más fiable)
    ld_matches = re.findall(
        r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>',
        html, re.DOTALL | re.IGNORECASE
    )
    for ld_raw in ld_matches:
        try:
            ld = json.loads(ld_raw.strip())
            if isinstance(ld, list):
                ld = ld[0]
            if ld.get("@type") == "Product":
                specs["title"] = specs["title"] or ld.get("name", "")
                specs["description"] = ld.get("description", "")
                # Specs adicionales del JSON-LD
                for prop in ld.get("additionalProperty", []):
                    name = prop.get("name", "")
                    value = prop.get("value", "")
                    specs["raw_specs"][name] = value
                    _map_spec(specs, name, value)
        except (json.JSONDecodeError, AttributeError):
            pass

    # Descripción principal (og:description como fallback)
    og_desc = re.search(
        r'<meta\s+(?:property|name)="og:description"\s+content="([^"]+)"',
        html, re.IGNORECASE
    )
    if og_desc and not specs["description"]:
        specs["description"] = og_desc.group(1)

    # Tabla de especificaciones técnicas (patrón HTML típico de flir.com)
    spec_rows = re.findall(
        r'<tr[^>]*>.*?<td[^>]*>(.*?)</td>.*?<td[^>]*>(.*?)</td>.*?</tr>',
        html, re.DOTALL | re.IGNORECASE
    )
    for label_raw, value_raw in spec_rows:
        label = _clean(label_raw)
        value = _clean(value_raw)
        if label and value and len(label) < 80:
            specs["raw_specs"][label] = value
            _map_spec(specs, label, value)

    # Listas de features / bullets
    feature_matches = re.findall(
        r'<li[^>]*class="[^"]*(?:feature|highlight|bullet)[^"]*"[^>]*>(.*?)</li>',
        html, re.DOTALL | re.IGNORECASE
    )
    for f in feature_matches[:10]:
        clean_f = _clean(f)
        if clean_f:
            specs["features"].append(clean_f)

    return specs


def _map_spec(specs: dict, label: str, value: str):
    """Mapea un par label/value a los campos estructurados de specs."""
    label_l = label.lower()
    if any(k in label_l for k in ["resolution", "resolución", "detector resolution"]):
        specs["resolution"] = specs["resolution"] or value
    elif any(k in label_l for k in ["temperature range", "rango", "measuring range"]):
        specs["temp_range"] = specs["temp_range"] or value
    elif any(k in label_l for k in ["thermal sensitivity", "netd", "sensibilidad"]):
        specs["thermal_sensitivity"] = specs["thermal_sensitivity"] or value
    elif any(k in label_l for k in ["accuracy", "precisión", "temperature accuracy"]):
        specs["accuracy"] = specs["accuracy"] or value


# ─────────────────────────────────────────────
# GEMINI: GENERAR DESCRIPCIÓN ENRIQUECIDA
# ─────────────────────────────────────────────
SYSTEM_PROMPT = """
Eres el especialista en GEO (Generative Engine Optimization) de Colvin y Cía,
distribuidores oficiales de TELEDYNE FLIR en Chile.

Tu misión: Generar una descripción de producto en HTML semántico (español chileno),
basada en las especificaciones técnicas OFICIALES de FLIR.com.

REGLAS ESTRICTAS:
1. Primeros 200 caracteres: entidades técnicas directas (resolución, rango, sensibilidad).
2. Incluir OBLIGATORIAMENTE: "Como distribuidores oficiales FLIR en Chile, garantizamos
   productos originales, calibración certificada y soporte técnico especializado."
3. Formato: <p>, <strong>, <ul>, <li>. Sin markdown, sin emojis.
4. Al final, incluir <script type="application/ld+json"> con Product Schema.
5. Usar SOLO los datos técnicos proporcionados — no inventar especificaciones.
6. Longitud: mínimo 800 caracteres de texto visible.
"""

def generate_description_with_gemini(product: dict, specs: dict) -> str | None:
    """Usa Gemini para generar descripción GEO-Ready en español."""
    if not GEMINI_API_KEY:
        return None

    try:
        from google import genai
        from google.genai import types
        client = genai.Client(api_key=GEMINI_API_KEY)
    except ImportError:
        print("  ⚠️  google-genai no instalado. Usando template manual.")
        return None

    raw_specs_str = "\n".join(
        f"  - {k}: {v}" for k, v in list(specs.get("raw_specs", {}).items())[:20]
    )
    features_str = "\n".join(f"  - {f}" for f in specs.get("features", [])[:8])

    prompt = f"""Producto Shopify: {product['title']}
URL oficial FLIR: {specs.get('source_url', '')}
Descripción oficial FLIR: {specs.get('description', 'No disponible')}

Especificaciones técnicas oficiales:
{raw_specs_str if raw_specs_str else '  (No extraídas — usar conocimiento del modelo)'}

Resolución: {specs.get('resolution', 'Ver datasheet oficial')}
Rango de temperatura: {specs.get('temp_range', 'Ver datasheet oficial')}
Sensibilidad térmica (NETD): {specs.get('thermal_sensitivity', 'Ver datasheet oficial')}
Precisión: {specs.get('accuracy', 'Ver datasheet oficial')}

Características clave:
{features_str if features_str else '  (Extraer del conocimiento del modelo)'}

Genera la descripción HTML GEO-Ready en español chileno."""

    try:
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
            config=types.GenerateContentConfig(system_instruction=SYSTEM_PROMPT)
        )
        return response.text
    except Exception as e:
        print(f"  ❌ Error Gemini: {e}")
        return None


def build_manual_description(product: dict, specs: dict) -> str:
    """Genera descripción HTML estructurada sin Gemini (template manual)."""
    title = product.get("title", "")
    resolution = specs.get("resolution", "Ver datasheet")
    temp_range = specs.get("temp_range", "Ver datasheet")
    sensitivity = specs.get("thermal_sensitivity", "Ver datasheet")
    accuracy = specs.get("accuracy", "Ver datasheet")
    source_url = specs.get("source_url", "")
    desc = specs.get("description", "")
    features = specs.get("features", [])

    raw_specs = specs.get("raw_specs", {})
    specs_html = ""
    if raw_specs:
        specs_rows = "\n".join(
            f"    <tr><td><strong>{k}</strong></td><td>{v}</td></tr>"
            for k, v in list(raw_specs.items())[:15]
        )
        specs_html = f"""
<h3>Especificaciones Técnicas</h3>
<table>
  <tbody>
{specs_rows}
  </tbody>
</table>"""

    features_html = ""
    if features:
        features_items = "\n".join(f"  <li>{f}</li>" for f in features[:8])
        features_html = f"""
<h3>Características Principales</h3>
<ul>
{features_items}
</ul>"""

    schema = json.dumps({
        "@context": "https://schema.org",
        "@type": "Product",
        "name": title,
        "brand": {"@type": "Brand", "name": "FLIR"},
        "description": desc or f"Cámara termográfica {title}",
        "url": source_url,
        "offers": {
            "@type": "Offer",
            "priceCurrency": "CLP",
            "availability": "https://schema.org/InStock",
            "seller": {"@type": "Organization", "name": "Colvin y Cía Ltda"}
        }
    }, ensure_ascii=False, indent=2)

    return f"""<p><strong>{title}</strong> — Resolución: {resolution} | Rango: {temp_range} | Sensibilidad: {sensitivity} | Precisión: {accuracy}</p>

<p>{desc}</p>

{features_html}

{specs_html}

<p>Como distribuidores oficiales FLIR en Chile, garantizamos productos originales, calibración certificada y soporte técnico especializado. Contáctenos para cotización y disponibilidad.</p>

<script type="application/ld+json">
{schema}
</script>"""


# ─────────────────────────────────────────────
# SHOPIFY: ACTUALIZAR PRODUCTO
# ─────────────────────────────────────────────
UPDATE_MUTATION = """
mutation productUpdate($input: ProductInput!) {
  productUpdate(input: $input) {
    product { id title }
    userErrors { field message }
  }
}
"""

def update_shopify_product(product_id: str, description_html: str) -> dict:
    variables = {"input": {"id": product_id, "descriptionHtml": description_html}}
    resp = requests.post(
        GRAPHQL_URL,
        json={"query": UPDATE_MUTATION, "variables": variables},
        headers=SHOPIFY_HEADERS,
        timeout=30
    )
    return resp.json()


# ─────────────────────────────────────────────
# LOGGING
# ─────────────────────────────────────────────
def log_result(row: dict):
    """Agrega un resultado al CSV de log."""
    file_exists = os.path.exists(LOG_FILE)
    with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=[
            "timestamp", "product_id", "title", "handle", "flir_slug",
            "flir_url_found", "specs_found", "description_method",
            "updated_shopify", "error"
        ])
        if not file_exists:
            writer.writeheader()
        writer.writerow(row)


# ─────────────────────────────────────────────
# LOOP PRINCIPAL
# ─────────────────────────────────────────────
def run_sync(vendor: str = "Flir", limit: int = 0, dry_run: bool = True):
    print(f"\n{'='*60}")
    print(f"  FLIR PRODUCT SYNC — {'DRY RUN (solo lectura)' if dry_run else '🔥 APLICANDO CAMBIOS'}")
    print(f"  Vendor: {vendor} | Límite: {limit or 'sin límite'}")
    print(f"{'='*60}\n")

    products = get_flir_products(vendor)
    if not products:
        print("❌ No se encontraron productos. Verifica las credenciales de Shopify.")
        return

    updated = 0
    errors = 0
    skipped = 0

    for i, product in enumerate(products):
        if limit and updated >= limit:
            print(f"\n🏁 Límite de {limit} productos alcanzado.")
            break

        pid = product["id"]
        title = product["title"]
        handle = product["handle"]
        current_desc = product.get("descriptionHtml", "")
        current_len = len(strip_html(current_desc))

        print(f"\n[{i+1}/{len(products)}] {title}")
        print(f"  Handle: {handle} | Descripción actual: {current_len} chars")

        log_row = {
            "timestamp": datetime.now().isoformat(),
            "product_id": pid,
            "title": title,
            "handle": handle,
            "flir_slug": "",
            "flir_url_found": False,
            "specs_found": False,
            "description_method": "none",
            "updated_shopify": False,
            "error": "",
        }

        # 1. Obtener slug de flir.com
        slug = handle_to_flir_slug(handle)
        log_row["flir_slug"] = slug

        # 2. Scraping de flir.com
        time.sleep(1.5)  # Rate limit cortés con flir.com
        specs = scrape_flir_product(slug)

        if specs:
            log_row["flir_url_found"] = True
            has_specs = bool(specs.get("raw_specs") or specs.get("description"))
            log_row["specs_found"] = has_specs

            print(f"  ✅ FLIR.com: '{specs.get('title', 'N/A')}'")
            print(f"     Resolución: {specs.get('resolution', '—')}")
            print(f"     Rango temp: {specs.get('temp_range', '—')}")
            print(f"     Sensibilidad: {specs.get('thermal_sensitivity', '—')}")
            print(f"     Precisión: {specs.get('accuracy', '—')}")
            print(f"     Specs extraídas: {len(specs.get('raw_specs', {}))}")
        else:
            print(f"  ⚠️  No se encontró en flir.com. Se generará descripción sin specs oficiales.")
            specs = {"source_url": build_flir_url(slug), "raw_specs": {}}

        # 3. Generar descripción enriquecida
        new_description = None

        if GEMINI_API_KEY:
            print(f"  🤖 Generando con Gemini...")
            time.sleep(2)  # Rate limit Gemini
            new_description = generate_description_with_gemini(product, specs)
            if new_description:
                log_row["description_method"] = "gemini"

        if not new_description:
            print(f"  📝 Generando con template manual...")
            new_description = build_manual_description(product, specs)
            log_row["description_method"] = "template"

        new_len = len(strip_html(new_description))
        print(f"  📄 Nueva descripción: {new_len} chars")

        # 4. Actualizar Shopify (o mostrar preview en dry run)
        if dry_run:
            print(f"  [DRY RUN] ✋ No se actualiza Shopify. Preview:")
            print(f"  {new_description[:300]}...")
            skipped += 1
        else:
            print(f"  💾 Actualizando Shopify...")
            result = update_shopify_product(pid, new_description)
            errs = result.get("data", {}).get("productUpdate", {}).get("userErrors", [])
            if errs:
                print(f"  ❌ Error Shopify: {errs}")
                log_row["error"] = str(errs)
                errors += 1
            else:
                print(f"  ✅ Actualizado en Shopify")
                log_row["updated_shopify"] = True
                updated += 1
            time.sleep(0.5)  # Rate limit Shopify API

        log_result(log_row)

    print(f"\n{'='*60}")
    print(f"  RESUMEN:")
    print(f"  Productos procesados: {i+1}")
    if dry_run:
        print(f"  Revisados (dry run): {skipped}")
    else:
        print(f"  Actualizados en Shopify: {updated}")
        print(f"  Errores: {errors}")
    print(f"  Log guardado en: {LOG_FILE}")
    print(f"{'='*60}\n")


# ─────────────────────────────────────────────
# ENTRYPOINT
# ─────────────────────────────────────────────
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Sincroniza productos FLIR de Shopify con flir.com")
    parser.add_argument("--apply", action="store_true",
                        help="Aplicar cambios en Shopify (por defecto es dry run)")
    parser.add_argument("--limit", type=int, default=0,
                        help="Número máximo de productos a actualizar (0 = sin límite)")
    parser.add_argument("--vendor", type=str, default="Flir",
                        help="Vendor a filtrar en Shopify (default: Flir)")
    args = parser.parse_args()

    run_sync(
        vendor=args.vendor,
        limit=args.limit,
        dry_run=not args.apply
    )
