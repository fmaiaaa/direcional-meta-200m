"""Run: streamlit run app.py

Configure Streamlit secrets (never commit the populated file):
[salesforce]
USER = ""
PASSWORD = ""
TOKEN = ""

Only Streamlit and Python's standard library are required. The official report's
business filters and date scope are translated to paginated SOQL, avoiding the
report execution quota. Period date = confirmation 2.0, falling back to sale date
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
GOAL = Decimal("200000000")
DATE_FIELD = "Opportunity.DataConfirmacaoVenda2__c"
VALUE_FIELD = "Opportunity.Valor_Real_de_Venda__c"
ID_FIELD = "Opportunity.IDOportunidade__c"
SAO_PAULO = timezone(timedelta(hours=-3))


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
            "Valor_Real_de_Venda__c FROM Opportunity WHERE " + report_where(metadata) +
            " AND " + period + " ORDER BY Id ASC")


@st.cache_data(ttl=900, show_spinner=False, max_entries=4)
def fetch_sales(user, password, token, today_iso):
    sf = Salesforce(user, password, token)
    metadata = sf.read(f"analytics/reports/{REPORT}/describe")["reportMetadata"]
    today = date.fromisoformat(today_iso)
    query = sales_query(metadata, today)
    records = {}
    for row in sf.query(query) if query else []:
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
    days = max(0, (DEADLINE - max(today, START)).days)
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
      height:100%;margin:0;overflow:hidden!important;background:#000;border:0;outline:0}
    [data-testid="stHeader"],[data-testid="stToolbar"],[data-testid="stDecoration"]{display:none!important}
    .block-container{padding:0!important;margin:0!important;max-width:none!important;width:100%!important}
    [data-testid="stVerticalBlock"]{gap:0!important}
    [data-testid="stElementContainer"]:has(style){display:none}
    .campaign-host{height:calc(100dvh - 38px);width:100%;display:grid;place-items:center;background:#000}
    .campaign{--motion-cycle:12s;position:relative;width:min(100vw,calc((100dvh - 38px)*16/9));
      aspect-ratio:16/9;container-type:inline-size;overflow:hidden;background:#1d2645;color:#f4f6fa;
      font-family:'Open Sans',Arial,sans-serif;font-weight:800}
    .campaign *{box-sizing:border-box}
    .campaign p{margin:0;line-height:1.1;font-weight:inherit}
    .campaign-bg{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
    .campaign-cash{position:absolute;right:-4.167%;top:-5.556%;width:42.708%;height:42.685%;object-fit:contain;pointer-events:none}
    .campaign-tag{position:absolute;right:8.854%;top:3.704%;width:13.021%;height:29.537%;object-fit:contain;transform:rotate(10deg);pointer-events:none}
    .campaign-logo{position:absolute;left:6.25%;top:8.333%;width:36.458%;height:15%;object-fit:contain;object-position:left}
    .campaign-direcional{position:absolute;right:6.25%;bottom:4%;width:17.708%;height:4.26%;object-fit:contain}
    .campaign-content{position:absolute;left:6.25%;top:34%;width:87.5%;height:51%;display:grid;grid-template-columns:29.762% 1fr;gap:2.083cqw}
    .days-card{background:#b61f24;border-radius:1.458cqw;padding:2cqw;display:flex;
      flex-direction:column;align-items:center;justify-content:center;box-shadow:0 1.25cqw 3.125cqw #0005}
    .days-label{font-size:2.292cqw!important;letter-spacing:.4167cqw}
    .days-number{font-size:13.54cqw!important;line-height:.95!important;letter-spacing:-.3125cqw}
    .days-unit{font-size:3.333cqw!important;letter-spacing:.4167cqw}
    .campaign-column{display:grid;grid-template-rows:1.2fr 1fr .8fr 1fr;gap:1cqw;min-height:0}
    .campaign-top{display:grid;grid-template-columns:1.7fr 1fr;gap:1.667cqw;min-height:0}
    .realized-card,.goal-card,.remaining-card,.campaign-progress,.campaign-stats{border-radius:1.458cqw;min-height:0}
    .realized-card{padding:1.1cqw 2cqw;background:#f4f6fa;color:#1d2645;display:flex;flex-direction:column;justify-content:center;gap:.4cqw;box-shadow:0 1.25cqw 3.125cqw #0005}
    .realized-label{color:#b61f24;font-size:1.65cqw!important;letter-spacing:.25cqw}
    .realized-value{font-size:2.6cqw!important;white-space:nowrap}
    .goal-card{padding:1.1cqw 1.5cqw;background:rgba(13,19,44,.72);border:1px solid #f4f6fa40;
      display:flex;flex-direction:column;justify-content:center;gap:.4cqw;color:#c9d3ec}
    .campaign-goal-label{font-size:1.45cqw!important;letter-spacing:.25cqw}
    .campaign-goal-value{font-size:1.95cqw!important;white-space:nowrap}
    .remaining-card{text-align:center;display:flex;flex-direction:column;justify-content:center;gap:.35cqw;
      background:rgba(13,19,44,.72);padding:.55cqw}
    .campaign-remaining-label{font-size:1.25cqw!important;letter-spacing:.25cqw}
    .campaign-remaining-value{font-size:3.15cqw!important;white-space:nowrap}
    .campaign-remaining-label,.campaign-remaining-value{animation:meta-shadow var(--motion-cycle) ease-in-out infinite}
    @keyframes meta-shadow{0%,65%,100%{text-shadow:0 2px 4px #0006}82.5%{text-shadow:0 5px 14px #000f}}
    .campaign-stats{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:.6cqw;
      background:rgba(13,19,44,.72);padding:.8cqw;align-items:center;text-align:center}
    .campaign-stat-label{font-size:1.08cqw!important;margin-bottom:.35cqw!important}
    .campaign-stat-value{font-size:1.19cqw!important;white-space:nowrap}
    .campaign-progress{padding:.85cqw 1.6cqw;background:rgba(13,19,44,.72);display:flex;flex-direction:column;justify-content:center;gap:.6cqw}
    .campaign-progress-top{display:flex;justify-content:space-between;align-items:center;gap:1cqw}
    .campaign-progress-title{font-size:1.28cqw!important;letter-spacing:.15cqw}
    .campaign-percent{font-size:1.25cqw!important;color:#c9d3ec;white-space:nowrap}
    .campaign-track{height:1.8cqw;min-height:0;background:#2b3352;border-radius:2cqw;overflow:hidden}
    .campaign-fill{position:relative;height:100%;border-radius:2cqw;background:#b61f24;overflow:hidden;transition:width .8s ease}
    .campaign-fill::after{content:'';position:absolute;inset:0;background:linear-gradient(100deg,transparent 25%,#ffffff38 50%,transparent 75%);
      transform:translateX(-100%);animation:bar-shimmer var(--motion-cycle) ease-in-out infinite}
    @keyframes bar-shimmer{0%,65%{transform:translateX(-100%)}82.5%{transform:translateX(0)}100%{transform:translateX(100%)}}
    @media(prefers-reduced-motion:reduce){.campaign-remaining-label,.campaign-remaining-value,.campaign-fill::after{animation:none}}
    [data-testid="stButton"]{height:38px;background:#000;display:flex;align-items:center;justify-content:center}
    .stButton button{min-height:28px!important;height:28px!important;width:min(87.5vw,calc((100dvh - 38px)*1.5556))!important;
      padding:2px 12px!important;margin:0!important;border:0!important;border-radius:6px!important;
      background:#1d2645!important;color:#f4f6fa!important;font:700 13px Arial,sans-serif!important}
    </style>
""", unsafe_allow_html=True)
    art = {}
    for name in ("fundo-estadio.jpg", "cedulas.png", "etiqueta-desconto.png", "logo-maratona-de-ofertas.png", "logo-direcional.png"):
        mime = "image/jpeg" if name.endswith(".jpg") else "image/png"
        content = base64.b64encode((assets / "maratona" / name).read_bytes()).decode()
        art[name] = f"data:{mime};base64,{content}"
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
            records, updated = fetch_sales(user, password, token, today.isoformat())
            realized, remaining, days, daily = totals(records, today)
    except DataError as exc:
        st.error(str(exc))
        st.stop()
    except Exception:
        st.error("Não foi possível validar o retorno do Salesforce. Tente atualizar novamente.")
        st.stop()
    daily_label = money(daily) if daily is not None else "Prazo encerrado"
    progress = float(realized / GOAL)
    percent = f"{progress:.2%}".replace(".", ",")
    width = min(100.0, max(0.0, progress * 100))
    forecast = projection_summary(records, today)
    forecast_help = (f'Médias até {forecast["cutoff"]:%d/%m/%Y}, incluindo dias sem vendas. '
                     'Projeção sem tendência mensal. '
                     'Dias comuns e fechamentos de mês estimados separadamente. '
                     'Realizado de hoje somado uma única vez; projeção futura começa amanhã.')
    st.markdown(
        f'<div class="campaign-host"><div class="campaign">'
        f'<img class="campaign-bg" src="{art["fundo-estadio.jpg"]}" alt="">'
        f'<img class="campaign-cash" src="{art["cedulas.png"]}" alt="">'
        f'<img class="campaign-tag" src="{art["etiqueta-desconto.png"]}" alt="">'
        f'<img class="campaign-logo" src="{art["logo-maratona-de-ofertas.png"]}" alt="Maratona de Ofertas">'
        f'<div class="campaign-content">'
        f'<div class="days-card"><p class="days-label">FALTAM</p>'
        f'<p class="days-number">{days}</p><p class="days-unit">{"DIA" if days == 1 else "DIAS"}</p></div>'
        f'<div class="campaign-column"><div class="campaign-top">'
        f'<div class="realized-card"><p class="realized-label">REALIZADO</p>'
        f'<p class="realized-value">{money(realized)}</p></div>'
        f'<div class="goal-card"><p class="campaign-goal-label">META</p>'
        f'<p class="campaign-goal-value">{money(GOAL)}</p></div></div>'
        f'<div class="remaining-card"><p class="campaign-remaining-label">META A ATINGIR</p>'
        f'<p class="campaign-remaining-value">{money(remaining)}</p></div>'
        f'<div class="campaign-stats"><div title="{forecast_help}">'
        f'<p class="campaign-stat-label">Projeção</p><p class="campaign-stat-value">{money(forecast["projection"])}</p></div>'
        f'<div><p class="campaign-stat-label">Meta Diária</p><p class="campaign-stat-value">{daily_label}</p></div>'
        f'<div title="Todos os dias corridos de 01/09 até ontem, inclusive fechamentos e dias sem vendas">'
        f'<p class="campaign-stat-label">Média Diária</p><p class="campaign-stat-value">{money(forecast["average"])}</p></div></div>'
        f'<div class="campaign-progress"><div class="campaign-progress-top">'
        f'<p class="campaign-progress-title">RUMO À LINHA DE CHEGADA</p>'
        f'<p class="campaign-percent">{percent} da meta</p></div>'
        f'<div class="campaign-track" role="progressbar" aria-label="Percentual da meta atingido" '
        f'aria-valuemin="0" aria-valuemax="100" aria-valuenow="{width:.2f}">'
        f'<div class="campaign-fill" style="width:{width:.4f}%"></div></div></div></div></div>'
        f'<img class="campaign-direcional" src="{art["logo-direcional.png"]}" alt="Direcional">'
        f'</div></div>', unsafe_allow_html=True,
    )
    st.button("Atualizar Salesforce", type="primary", use_container_width=True,
              on_click=fetch_sales.clear)


if __name__ == "__main__":
    main()



