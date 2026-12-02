"""Run: streamlit run app.py

Configure Streamlit secrets (never commit the populated file):
[salesforce]
USER = ""
PASSWORD = ""
TOKEN = ""

Only Streamlit and Python's standard library are required. The official report's
business filters and date scope are translated to paginated SOQL, avoiding the
report execution quota. Business-unit scope uses the enterprise, overriding the
report's Opportunity unit filter; Opportunity's unit is a third fallback when
neither enterprise source has a unit. Period date = confirmation 2.0, falling back to sale date
when confirmation is empty, matching the source sheet's Data Corrigida formula.
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import base64
from pathlib import Path
import socket
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse, quote
from urllib.request import Request, urlopen
from xml.etree import ElementTree
from xml.sax.saxutils import escape

import streamlit as st

REPORT = "00OU600000MquCjMAJ"
VERSION = "59.0"
START = date(2026, 9, 1)
DEADLINE = date(2027, 1, 1)
COUNTDOWN_END = date(2027, 1, 6)
GOAL = Decimal("200000000")
DATE_FIELD = "Opportunity.DataConfirmacaoVenda2__c"
VALUE_FIELD = "Opportunity.Valor_Real_de_Venda__c"
ID_FIELD = "Opportunity.IDOportunidade__c"
SAO_PAULO = timezone(timedelta(hours=-3))
REFRESH_SECONDS = 15 * 60
BUSINESS_UNIT = "Direcional"


class DataError(Exception):
    """Safe, user-facing errors; never include tokens or raw API responses."""


class ApiError(DataError):
    def __init__(self, status, code="", quota=False):
        self.status, self.code, self.quota = status, code, quota
        if quota:
            message = "O Salesforce atingiu o limite de consultas. Aguarde a renovação da cota e atualize."
        elif code == "INVALID_SESSION_ID" or status == 401:
            message = "A sessão do Salesforce expirou. Tente atualizar novamente."
        elif status == 403:
            message = "O usuário Salesforce não tem permissão para esta consulta ou campo. Confira o perfil de acesso à API."
        else:
            message = "O Salesforce não concluiu a consulta. Tente novamente."
        super().__init__(message)


def transport(url, headers, payload=None, xml=False):
    body = payload if xml else (json.dumps(payload).encode() if payload is not None else None)
    for attempt in range(3):
        try:
            request = Request(url, data=body, headers=headers)
            with urlopen(request, timeout=60) as response:
                raw = response.read()
            return raw if xml else json.loads(raw)
        except HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                details = json.loads(raw)
                code = details[0].get("errorCode", "") if isinstance(details, list) and details else ""
            except (ValueError, AttributeError):
                code = ""
            quota = code in {"REQUEST_LIMIT_EXCEEDED", "REPORT_LIMIT_EXCEEDED"} or (
                "500" in raw and "60" in raw
            )
            if exc.code in (429, 502, 503, 504) and attempt < 2:
                time.sleep(2 ** attempt)
                continue
            raise ApiError(exc.code, code, quota) from None
        except (URLError, socket.timeout, TimeoutError):
            if attempt < 2:
                time.sleep(2 ** attempt)
                continue
            raise DataError("Sem conexão com o Salesforce. Confira a rede e tente novamente.") from None
        except (ValueError, ElementTree.ParseError):
            raise DataError("O Salesforce retornou uma resposta inválida.") from None


class Salesforce:
    def __init__(self, user, password, token):
        self._credentials = (user, password, token)
        envelope = (
            '<env:Envelope xmlns:env="http://schemas.xmlsoap.org/soap/envelope/" '
            'xmlns:urn="urn:partner.soap.sforce.com"><env:Body><urn:login>'
            f'<urn:username>{escape(user)}</urn:username>'
            f'<urn:password>{escape(password + token)}</urn:password>'
            '</urn:login></env:Body></env:Envelope>'
        )
        try:
            raw = transport(
                f"https://direcional.my.salesforce.com/services/Soap/u/{VERSION}",
                {"Content-Type": "text/xml; charset=UTF-8", "SOAPAction": "login"},
                envelope.encode(), xml=True,
            )
            root = ElementTree.fromstring(raw)
            session = root.find(".//{urn:partner.soap.sforce.com}sessionId")
            server = root.find(".//{urn:partner.soap.sforce.com}serverUrl")
            if session is None or server is None or not session.text or not server.text:
                raise ValueError()
            parsed = urlparse(server.text)
            if parsed.scheme != "https" or not (parsed.hostname or "").endswith(".salesforce.com"):
                raise ValueError()
            self.base = f"https://{parsed.netloc}/services/data/v{VERSION}/"
            self.headers = {"Authorization": "Bearer " + session.text, "Content-Type": "application/json"}
        except (DataError, ValueError, ElementTree.ParseError):
            raise DataError("Não foi possível autenticar no Salesforce. Confira USER, PASSWORD e TOKEN nos secrets.") from None

    def read(self, path, payload=None):
        try:
            return transport(self.base + path, self.headers, payload)
        except ApiError as exc:
            if exc.code != "INVALID_SESSION_ID":
                raise
            self.__init__(*self._credentials)
            return transport(self.base + path, self.headers, payload)

    def query(self, soql):
        page = self.read("query?q=" + quote(soql, safe=""))
        records = []
        expected = page.get("totalSize")
        seen_pages = set()
        while True:
            records.extend(page.get("records", []))
            if page.get("done") is True:
                break
            next_url = page.get("nextRecordsUrl", "")
            prefix = f"/services/data/v{VERSION}/query/"
            if not next_url.startswith(prefix) or next_url in seen_pages:
                raise DataError("O Salesforce retornou uma paginação inválida.")
            seen_pages.add(next_url)
            page = self.read(next_url.split(f"/services/data/v{VERSION}/", 1)[1])
        if expected != len(records):
            raise DataError("A consulta retornou dados incompletos. O total não será exibido parcialmente.")
        return records


def amount(cell):
    value = cell.get("value")
    if isinstance(value, dict):
        currency = value.get("currency")
        if currency != "BRL" and not (currency is None and cell.get("label", "").startswith("R$")):
            raise DataError("Foi encontrada uma venda em moeda diferente de BRL.")
        value = value.get("amount")
    try:
        number = Decimal(str(value))
        if not number.is_finite():
            raise InvalidOperation()
        return number
    except InvalidOperation:
        raise DataError("Há vendas sem Valor Real de Venda válido. Corrija o cadastro antes de somar.") from None


def sql_value(value):
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


def report_where(metadata):
    """Fail closed on report features without a verified SOQL equivalent."""
    blocks = metadata.get("blocks")
    if blocks:
        if len(blocks) != 1:
            raise DataError("O relatório mudou para vários blocos. Revise os filtros antes de somar.")
        definition = blocks[0]
    else:
        definition = metadata
    if (definition.get("scope") != "organization" or metadata.get("crossFilters") or
            definition.get("reportBooleanFilter") or definition.get("standardFilters")):
        raise DataError("O relatório passou a usar filtros adicionais. Revise a equivalência SOQL.")
    allowed = {"Opportunity.StageName": "StageName", "Opportunity.Regional__c": "Regional__c",
               "Opportunity.Name": "Name", "Contract.Status": "Contract.Status",
               "Opportunity.Unidade_De_Neg_cio__c": "Unidade_De_Neg_cio__c"}
    clauses = []
    for rule in definition.get("reportFilters", []):
        if rule.get("column") == "Opportunity.Unidade_De_Neg_cio__c":
            if rule.get("operator") != "equals" or rule.get("value") != BUSINESS_UNIT:
                raise DataError("A unidade de negócio do relatório mudou. Revise a seleção por empreendimento.")
            # Authorized override: use the enterprise's unit, never the field
            # copied onto Opportunity. Eligibility is resolved after extraction.
            continue
        field = allowed.get(rule.get("column"))
        operator, value = rule.get("operator"), rule.get("value")
        if not field or value is None:
            raise DataError("O relatório contém um filtro novo. Revise a equivalência SOQL.")
        values = [part.strip() for part in value.split(",")]
        if operator == "equals":
            clauses.append(f"{field} IN ({','.join(sql_value(v) for v in values)})")
        elif operator == "notEqual":
            # The report uses an outer join: absent contracts remain eligible.
            condition = f"{field} NOT IN ({','.join(sql_value(v) for v in values)})"
            clauses.append(f"({field} = null OR {condition})")
        elif operator == "notContain" and field == "Name":
            escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            clauses.append(f"(NOT {field} LIKE {sql_value('%' + escaped + '%')})")
        else:
            raise DataError("O relatório contém um operador novo. Revise a equivalência SOQL.")
    dates = definition.get("standardDateFilter", {})
    if dates.get("column") != "Opportunity.ContratoGeradoEm__c" or not clauses:
        raise DataError("O escopo de datas do relatório mudou. Revise a consulta.")
    try:
        first, last = (date.fromisoformat(dates[key]) for key in ("startDate", "endDate"))
    except (KeyError, ValueError, TypeError):
        raise DataError("O relatório não informou um intervalo de datas válido.") from None
    clauses.extend([f"ContratoGeradoEm__c >= {first.isoformat()}",
                    f"ContratoGeradoEm__c <= {last.isoformat()}"])
    return " AND ".join(clauses)


def sales_query(metadata, today):
    last = min(today, DEADLINE - timedelta(days=1))
    if last < START:
        return None
    # Source sheet BF = IF(AM = blank; I; AM): confirmation, otherwise sale date.
    period = (f"((DataConfirmacaoVenda2__c >= {START} AND DataConfirmacaoVenda2__c <= {last}) OR "
              f"(DataConfirmacaoVenda2__c = null AND DataVenda__c >= {START} AND DataVenda__c <= {last}))")
    return ("SELECT Id, IDOportunidade__c, DataConfirmacaoVenda2__c, DataVenda__c, "
            "Valor_Real_de_Venda__c, Unidade_De_Neg_cio__c, Empreendimento__r.UnidadeDeNegocio__c, "
            "Cotacao__r.Empreendimento__r.UnidadeDeNegocio__c FROM Opportunity WHERE " + report_where(metadata) +
            " AND " + period + " ORDER BY Id ASC")


def enterprise_unit(row):
    """Prefer enterprise, then current quote's enterprise, then Opportunity."""
    enterprise = row.get("Empreendimento__r")
    if enterprise and enterprise.get("UnidadeDeNegocio__c"):
        return enterprise.get("UnidadeDeNegocio__c")
    enterprise = (row.get("Cotacao__r") or {}).get("Empreendimento__r")
    if enterprise and enterprise.get("UnidadeDeNegocio__c"):
        return enterprise.get("UnidadeDeNegocio__c")
    return row.get("Unidade_De_Neg_cio__c")


@st.cache_data(ttl=REFRESH_SECONDS, show_spinner=False, max_entries=4)
def fetch_sales(user, password, token, today_iso, refresh_cycle=None):
    sf = Salesforce(user, password, token)
    metadata = sf.read(f"analytics/reports/{REPORT}/describe")["reportMetadata"]
    today = date.fromisoformat(today_iso)
    query = sales_query(metadata, today)
    records = {}
    rows = sf.query(query) if query else []
    for row in rows:
        if enterprise_unit(row) != BUSINESS_UNIT:
            continue
        raw_date = row.get("DataConfirmacaoVenda2__c") or row.get("DataVenda__c")
        try:
            confirmed = date.fromisoformat(raw_date)
        except (TypeError, ValueError):
            raise DataError("Há oportunidades sem uma data válida de confirmação ou venda.") from None
        if not START <= confirmed < DEADLINE or confirmed > today:
            raise DataError("A consulta retornou uma venda fora do período esperado.")
        identity = row.get("Id")
        if not identity:
            raise DataError("Há oportunidades sem identificação única.")
        record = (confirmed.isoformat(), str(amount({"value": row.get("Valor_Real_de_Venda__c")})))
        if identity in records and records[identity] != record:
            raise DataError("Uma oportunidade apareceu com datas ou valores divergentes.")
        records[identity] = record
    return list(records.values()), datetime.now(SAO_PAULO).strftime("%d/%m/%Y %H:%M")


def totals(records, today):
    realized = sum((Decimal(value) for confirmed, value in records
                    if START <= date.fromisoformat(confirmed) < DEADLINE
                    and date.fromisoformat(confirmed) <= today), Decimal("0"))
    remaining = max(Decimal("0"), GOAL - realized)
    days = max(0, (COUNTDOWN_END - max(today, START)).days + 1)
    daily = remaining / days if days else (Decimal("0") if not remaining else None)
    return realized, remaining, days, daily


def money(value):
    return "R$ " + f"{value:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def daily_sales(records, today):
    counts = {}
    for confirmed, value in records:
        day = date.fromisoformat(confirmed)
        if START <= day < DEADLINE and day <= today:
            counts[day] = counts.get(day, Decimal('0')) + Decimal(value)
    return [(START + timedelta(days=index), counts.get(START + timedelta(days=index), Decimal('0'))
             if START + timedelta(days=index) <= today else None)
            for index in range((DEADLINE - START).days)]


def is_month_end(day):
    return (day + timedelta(days=1)).day == 1


def projection_summary(records, today):
    """Train through yesterday, separating ordinary days from month-ends.

    No monthly trend or growth adjustment. Zero-sale closed days enter the
    averages. Today's actual sales enter realized, never the fitted means.
    """
    cutoff = today - timedelta(days=1)
    series = daily_sales(records, cutoff)
    observed = [(day, value) for day, value in series if value is not None]
    mean = (sum((value for _, value in observed), Decimal('0')) / len(observed)
            if observed else Decimal('0'))
    ordinary, closings = [], []
    for day, value in observed:
        (closings if is_month_end(day) else ordinary).append(value)
    ordinary_mean = sum(ordinary, Decimal('0')) / len(ordinary) if ordinary else Decimal('0')
    closing_mean = sum(closings, Decimal('0')) / len(closings) if closings else ordinary_mean
    realized = totals(records, today)[0]
    future = Decimal('0')
    for day, _ in series:
        if day > today:
            level = closing_mean if is_month_end(day) else ordinary_mean
            future += level
    return {'average': mean, 'projection': realized + future,
            'cutoff': cutoff,
            'ordinary_mean': ordinary_mean, 'closing_mean': closing_mean}


def main():
    assets = Path(__file__).parent / "assets"
    st.set_page_config(page_title="Campanhas Direcional RJ", page_icon=str(assets / "simbolo_direcional.png"), layout="wide")
    st.markdown("""    <style>
    html,body,.stApp,[data-testid="stAppViewContainer"],[data-testid="stMain"]{
      height:100%;margin:0;overflow:hidden!important;border:0;outline:0}
    html,body{background:#1d2645}
    .stApp{min-height:100dvh;background-color:#1d2645;
      background-size:cover!important;background-position:center!important;
      background-repeat:no-repeat!important;background-attachment:fixed!important}
    [data-testid="stAppViewContainer"],[data-testid="stMain"],.block-container{
      background:transparent!important}
    [data-testid="stHeader"],[data-testid="stToolbar"],[data-testid="stDecoration"]{display:none!important}
    .block-container{padding:0!important;margin:0!important;max-width:none!important;width:100%!important}
    [data-testid="stVerticalBlock"]{gap:0!important}
    [data-testid="stElementContainer"]:has(style){display:none}
    .stApp{--stage-w:min(100vw,177.777778dvh);--stage-h:min(56.25vw,100dvh)}
    .campaign-host{position:relative;height:100dvh;width:100vw;display:grid;place-items:center;background:transparent;overflow:hidden}
    .campaign{--motion-cycle:4s;position:relative;width:var(--stage-w);aspect-ratio:16/9;
      container-type:inline-size;overflow:hidden;background:transparent;color:#f4f6fa;
      font-family:'Open Sans',Arial,sans-serif;font-weight:800}
    .campaign *{box-sizing:border-box}
    .campaign p{margin:0;line-height:1.1;font-weight:inherit}
    .campaign-cash{position:absolute;right:-4.167%;top:-5.556%;width:42.708%;height:42.685%;object-fit:contain;pointer-events:none}
    .campaign-tag{position:absolute;right:8.854%;top:3.704%;width:13.021%;height:29.537%;object-fit:contain;transform:rotate(10deg);pointer-events:none}
    .campaign-logo{position:absolute;left:6.25%;top:8.333%;width:36.458%;height:15%;object-fit:contain;object-position:left}
    .campaign-direcional{position:absolute;right:6.25%;bottom:5.926%;width:17.708%;height:4.26%;object-fit:contain}
    .campaign-content{position:absolute;left:6.25%;top:37.037%;width:87.5%;height:42.037%;display:grid;grid-template-columns:29.762% minmax(0,1fr);gap:2.083cqw}
    .days-card{background:#b61f24;border-radius:1.458cqw;padding:2.083cqw 2.5cqw;
      display:flex;flex-direction:column;align-items:center;justify-content:center;box-shadow:0 1.25cqw 3.125cqw #0005}
    .days-label{font-size:2.292cqw!important;letter-spacing:.4167cqw}
    .days-number{font-size:13.54cqw!important;line-height:.95!important;letter-spacing:-.3125cqw}
    .days-number[data-wide="true"]{font-size:9.5cqw!important}
    .days-unit{font-size:3.333cqw!important;letter-spacing:.4167cqw}
    .campaign-column{display:grid;grid-template-rows:1.6fr 1fr;gap:2.083cqw;min-height:0;min-width:0}
    .campaign-top{display:grid;grid-template-columns:1.6fr 1fr;gap:1.667cqw;min-height:0}
    .realized-card,.goal-card,.campaign-progress{border-radius:1.458cqw;min-height:0}
    .realized-card{padding:1.1cqw 2cqw;background:#f4f6fa;color:#1d2645;display:flex;flex-direction:column;justify-content:center;gap:.4cqw;box-shadow:0 1.25cqw 3.125cqw #0005}
    .realized-label{color:#b61f24;font-size:2.083cqw!important;letter-spacing:.25cqw}
    .realized-value{font-size:2.6cqw!important;white-space:nowrap}
    .goal-card{padding:1.1cqw 1.5cqw;background:rgba(13,19,44,.72);border:1px solid #f4f6fa40;
      display:flex;flex-direction:column;justify-content:center;gap:.4cqw;color:#c9d3ec}
    .campaign-goal-label{font-size:1.8cqw!important;letter-spacing:.25cqw}
    .campaign-goal-value{font-size:1.95cqw!important;white-space:nowrap}
    .campaign-progress{padding:.85cqw 1.6cqw;background:rgba(13,19,44,.72);display:flex;flex-direction:column;justify-content:center;gap:.6cqw}
    .campaign-progress-top{display:flex;justify-content:space-between;align-items:center;gap:1cqw}
    .campaign-progress-title{font-size:1.28cqw!important;letter-spacing:.15cqw}
    .campaign-percent{font-size:1.25cqw!important;color:#c9d3ec;white-space:nowrap}
    .campaign-track{height:2.9cqw;min-height:0;background:#2b3352;border-radius:2cqw;overflow:hidden}
    .campaign-fill{position:relative;height:100%;border-radius:2cqw;background:#b61f24;overflow:hidden;transition:width .8s ease}
    .campaign-fill::after{content:'';position:absolute;inset:0;background:linear-gradient(100deg,transparent 25%,#ffffff38 50%,transparent 75%);
      transform:translateX(-100%);animation:bar-shimmer var(--motion-cycle) linear infinite}
    @keyframes bar-shimmer{0%{transform:translateX(-100%)}100%{transform:translateX(100%)}}
    @media(prefers-reduced-motion:reduce){.campaign-fill::after{animation:none}}
    [data-testid="stButton"]{position:fixed;
      left:calc((100vw - var(--stage-w))/2 + var(--stage-w)*.0625);
      bottom:calc((100dvh - var(--stage-h))/2 + var(--stage-h)*.05926);width:32px;height:32px;
      z-index:5;display:flex;align-items:center;justify-content:center}
    .stButton button{min-height:0!important;height:100%!important;width:100%!important;
      padding:0!important;margin:0!important;border:0!important;border-radius:50%!important;
      background:rgba(13,19,44,.5)!important;color:#f4f6fa!important;font:700 22px Arial,sans-serif!important}
    </style>
""", unsafe_allow_html=True)
    art = {}
    for name in ("fundo-estadio.jpg", "cedulas.png", "etiqueta-desconto.png", "logo-maratona-de-ofertas.png", "logo-direcional.png"):
        mime = "image/jpeg" if name.endswith(".jpg") else "image/png"
        content = base64.b64encode((assets / "maratona" / name).read_bytes()).decode()
        art[name] = f"data:{mime};base64,{content}"
    # Attach the background to the page itself, independently of the 16:9 stage.
    st.markdown(f'<style>.stApp{{background-image:url("{art["fundo-estadio.jpg"]}")!important}}</style>',
                unsafe_allow_html=True)
    render_campaign(art)


@st.fragment(run_every=REFRESH_SECONDS)
def render_campaign(art):
    try:
        credentials = st.secrets["salesforce"]
        user, password, token = (str(credentials.get(key, "")) for key in ("USER", "PASSWORD", "TOKEN"))
        if not all((user, password, token)):
            raise DataError("Preencha USER, PASSWORD e TOKEN na seção [salesforce] dos secrets do Streamlit.")
    except (FileNotFoundError, KeyError, DataError):
        st.error("Configure os secrets do Streamlit: seção [salesforce] com USER, PASSWORD e TOKEN.")
        st.stop()
    today = datetime.now(SAO_PAULO).date()
    try:
        with st.spinner("Consultando vendas confirmadas…"):
            # A new cache key each 15-minute window guarantees a fresh query on
            # the automatic rerun, even if the previous fetch took a few seconds.
            records, updated = fetch_sales(user, password, token, today.isoformat(),
                                          refresh_cycle=int(time.time() // REFRESH_SECONDS))
            realized, remaining, days, daily = totals(records, today)
    except DataError as exc:
        st.error(str(exc))
        st.stop()
    except Exception:
        st.error("Não foi possível validar o retorno do Salesforce. Tente atualizar novamente.")
        st.stop()
    progress = float(realized / GOAL)
    percent = f"{progress:.2%}".replace(".", ",")
    width = min(100.0, max(0.0, progress * 100))
    st.markdown(
        f'<div class="campaign-host">'
        f'<div class="campaign">'
        f'<img class="campaign-cash" src="{art["cedulas.png"]}" alt="">'
        f'<img class="campaign-tag" src="{art["etiqueta-desconto.png"]}" alt="">'
        f'<img class="campaign-logo" src="{art["logo-maratona-de-ofertas.png"]}" alt="Maratona de Ofertas">'
        f'<div class="campaign-content">'
        f'<div class="days-card"><p class="days-label">FALTAM</p>'
        f'<p class="days-number" data-wide="{str(days >= 100).lower()}">{days}</p>'
        f'<p class="days-unit">{"DIA" if days == 1 else "DIAS"}</p></div>'
        f'<div class="campaign-column">'
        f'<div class="campaign-top">'
        f'<div class="realized-card"><p class="realized-label">REALIZADO</p>'
        f'<p class="realized-value">{money(realized)}</p></div>'
        f'<div class="goal-card"><p class="campaign-goal-label">META</p>'
        f'<p class="campaign-goal-value">{money(GOAL)}</p></div></div>'
        f'<div class="campaign-progress"><div class="campaign-progress-top">'
        f'<p class="campaign-progress-title">RUMO À LINHA DE CHEGADA</p>'
        f'<p class="campaign-percent">{percent} da meta</p></div>'
        f'<div class="campaign-track" role="progressbar" aria-label="Percentual da meta atingido" '
        f'aria-valuemin="0" aria-valuemax="100" aria-valuenow="{width:.2f}">'
        f'<div class="campaign-fill" style="width:{width:.4f}%"></div></div></div></div></div>'
        f'<img class="campaign-direcional" src="{art["logo-direcional.png"]}" alt="Direcional">'
        f'</div></div>', unsafe_allow_html=True,
    )
    st.button("↻", type="primary", help="Atualizar dados do Salesforce", key="refresh_salesforce",
              on_click=fetch_sales.clear)


if __name__ == "__main__":
    main()



