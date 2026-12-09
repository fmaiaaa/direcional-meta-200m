"""Run: streamlit run app.py

Configure the service-account fields in Streamlit secrets under
[connections.gsheets]. Never commit populated credentials.
Source: Controle de Vendas RJ - Periodo Macedo. Realized value is the sum of
Valor Real de Venda for unique opportunity IDs in September-December 2026.
Effective date: Data Confirmação Venda 2.0, or Data da venda when empty.
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import base64
from pathlib import Path
import time
from urllib.parse import quote

import streamlit as st
import requests
from google.oauth2 import service_account
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession

SPREADSHEET_ID = "1m1UIps7CV3W39XMAtZnj1nG7HZE8DztOo0bpWoJQY7g"
SHEET_ID = 1554089455
SHEET_NAME = "Controle de Vendas RJ - Periodo Macedo"
START = date(2026, 9, 1)
DEADLINE = date(2027, 1, 1)
COUNTDOWN_END = date(2027, 1, 6)
GOAL = Decimal("200000000")
SAO_PAULO = timezone(timedelta(hours=-3))
REFRESH_SECONDS = 15 * 60


class DataError(Exception):
    """Safe user-facing messages; never expose credentials or raw API bodies."""


def blank(value):
    return value is None or (isinstance(value, str) and value.strip() in ('', '-', '—'))


def sheet_date(value):
    if blank(value):
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return (datetime(1899, 12, 30) + timedelta(days=float(value))).date()
        except (ValueError, OverflowError):
            raise DataError('A planilha contém uma data numérica inválida.') from None
    text = str(value).strip()
    for pattern in ('%d/%m/%Y', '%Y-%m-%d', '%d/%m/%Y %H:%M:%S', '%d/%m/%Y %H:%M'):
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(text.replace('Z', '+00:00')).date()
    except ValueError:
        raise DataError('A planilha contém uma data inválida nas colunas de venda.') from None


def sheet_money(value):
    if blank(value) or isinstance(value, bool):
        raise DataError('Há vendas no período sem Valor Real de Venda válido.')
    if isinstance(value, str):
        value = value.replace('R$', '').replace('\u00a0', '').replace(' ', '').strip()
        if ',' in value:
            value = value.replace('.', '').replace(',', '.')
    try:
        result = Decimal(str(value))
        if not result.is_finite():
            raise InvalidOperation()
        return result
    except InvalidOperation:
        raise DataError('Há vendas no período sem Valor Real de Venda válido.') from None


def column_index(headers, name):
    matches = [i for i, value in enumerate(headers) if str(value).strip().casefold() == name.casefold()]
    if len(matches) != 1:
        raise DataError(f'Coluna ausente ou ambígua na planilha: {name}.')
    return matches[0]


def identity_index(headers):
    # Both headers exist in this source: the first is the immutable Salesforce
    # record ID; the second contains OP-... . Prefer the immutable record ID.
    for name in ('ID da oportunidade', 'ID da Oportunidade', 'Id', 'ID'):
        exact = [i for i, value in enumerate(headers) if str(value).strip() == name]
        if len(exact) == 1:
            return exact[0]
    raise DataError('A planilha precisa de uma coluna de ID para não duplicar vendas.')


def parse_sheet_values(values, today):
    if not values:
        raise DataError('A aba de vendas está vazia.')
    headers = values[0]
    indexes = [identity_index(headers), column_index(headers, 'Valor Real de Venda'),
               column_index(headers, 'Data da venda'), column_index(headers, 'Data Confirmação Venda 2.0')]
    records, raw_sum, duplicates, period_rows, fallback_rows = {}, Decimal('0'), 0, 0, 0
    for row in values[1:]:
        identity, raw_value, sale_date, confirmation_date = [row[i] if i < len(row) else None for i in indexes]
        if all(blank(v) for v in (identity, raw_value, sale_date, confirmation_date)):
            continue
        if blank(identity):
            raise DataError('Há uma linha de venda sem ID na planilha. Corrija antes de somar.')
        # A nonblank invalid confirmation is an error, never a silent fallback.
        effective = sheet_date(sale_date if blank(confirmation_date) else confirmation_date)
        if effective is None or not START <= effective < DEADLINE or effective > today:
            continue
        value = sheet_money(raw_value)
        raw_sum += value
        period_rows += 1
        fallback_rows += int(blank(confirmation_date))
        identity = str(identity).strip()
        record = (effective.isoformat(), value)
        if identity in records:
            if records[identity] != record:
                raise DataError('O mesmo ID aparece com datas ou valores divergentes na planilha. Revise as duplicatas.')
            duplicates += 1
        else:
            records[identity] = record
    result = [(day, str(value)) for day, value in records.values()]
    stats = {'period_rows': period_rows, 'unique_sales': len(result), 'duplicates': duplicates,
             'fallback_rows': fallback_rows, 'raw_sum': str(raw_sum),
             'unique_sum': str(sum((value for _, value in records.values()), Decimal('0')))}
    return result, stats


def sheet_column(index):
    result = ''
    index += 1
    while index:
        index, digit = divmod(index - 1, 26)
        result = chr(65 + digit) + result
    return result


def google_get(session, endpoint, params=None):
    for attempt in range(3):
        try:
            response = session.get(endpoint, params=params, timeout=(15, 90))
            if response.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(2 ** attempt)
                continue
            if response.status_code in (401, 403):
                raise DataError('O Google recusou o acesso. Confira as secrets e compartilhe a planilha com a conta de serviço.')
            if response.status_code == 404:
                raise DataError('A planilha não foi encontrada ou não está compartilhada com a conta de serviço.')
            if response.status_code != 200:
                raise DataError('O Google Sheets não concluiu a consulta. Tente atualizar novamente.')
            return response.json()
        except (requests.exceptions.RequestException, GoogleAuthError):
            if attempt < 2:
                time.sleep(2 ** attempt)
                continue
            raise DataError('Falha ao conectar ao Google Sheets. Confira a rede e as secrets da conta de serviço.') from None
        except ValueError:
            raise DataError('O Google Sheets retornou uma resposta inválida.') from None


@st.cache_data(ttl=REFRESH_SECONDS, show_spinner=False, max_entries=4)
def fetch_sales(credentials, today_iso, refresh_cycle=None):
    info = dict(credentials)
    info['private_key'] = str(info.get('private_key', '')).replace('\\n', '\n')
    if info.get('type') != 'service_account' or not info.get('client_email') or not info['private_key']:
        raise DataError('Configure uma conta de serviço em [connections.gsheets], incluindo type, client_email e private_key.')
    try:
        auth = service_account.Credentials.from_service_account_info(
            info, scopes=['https://www.googleapis.com/auth/spreadsheets.readonly'])
    except (ValueError, TypeError, GoogleAuthError):
        raise DataError('As secrets da conta de serviço Google são inválidas. Confira a chave privada e os campos informados.') from None
    base = f'https://sheets.googleapis.com/v4/spreadsheets/{SPREADSHEET_ID}'
    with AuthorizedSession(auth) as session:
        metadata = google_get(session, base, {'fields': 'sheets.properties'})
        sheet = next((item['properties'] for item in metadata.get('sheets', [])
                      if item.get('properties', {}).get('sheetId') == SHEET_ID), None)
        if not sheet or sheet.get('title') != SHEET_NAME:
            raise DataError('A aba Controle de Vendas RJ - Periodo Macedo não foi localizada com o ID esperado.')
        grid = sheet['gridProperties']
        title = "'" + SHEET_NAME.replace("'", "''") + "'"
        header_range = f'{title}!A1:{sheet_column(grid["columnCount"] - 1)}1'
        header_response = google_get(session, base + '/values/' + quote(header_range, safe=''),
                                     {'valueRenderOption': 'UNFORMATTED_VALUE'})
        if not header_response.get('values'):
            raise DataError('A aba de vendas está sem cabeçalhos.')
        headers = header_response['values'][0]
        indexes = [identity_index(headers), column_index(headers, 'Valor Real de Venda'),
                   column_index(headers, 'Data da venda'), column_index(headers, 'Data Confirmação Venda 2.0')]
        ranges = [f'{title}!{sheet_column(i)}2:{sheet_column(i)}{grid["rowCount"]}' for i in indexes]
        payload = google_get(session, base + '/values:batchGet',
                             {'ranges': ranges, 'valueRenderOption': 'UNFORMATTED_VALUE',
                              'dateTimeRenderOption': 'SERIAL_NUMBER'})
        blocks = payload.get('valueRanges', [])
        if len(blocks) != len(ranges):
            raise DataError('O Google Sheets retornou colunas incompletas.')
        columns = [block.get('values', []) for block in blocks]
        count = max((len(column) for column in columns), default=0)
        values = [['ID da oportunidade', 'Valor Real de Venda', 'Data da venda', 'Data Confirmação Venda 2.0']]
        values.extend([[column[row][0] if row < len(column) and column[row] else None
                        for column in columns] for row in range(count)])
    records, _ = parse_sheet_values(values, date.fromisoformat(today_iso))
    return records, datetime.now(SAO_PAULO).strftime('%d/%m/%Y %H:%M')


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
    .campaign-logo{position:absolute;left:6.25%;top:8.333%;width:36.458%;height:15%;display:flex;align-items:center;color:#fff;font-family:Arial,sans-serif;font-size:calc(var(--stage-w) * .036);font-weight:900;line-height:1.05;text-transform:uppercase;text-shadow:0 3px 12px #0008}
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
        credentials = dict(st.secrets["connections"]["gsheets"])
    except (FileNotFoundError, KeyError):
        st.error("Configure as secrets da conta de serviço na seção [connections.gsheets].")
        st.stop()
    today = datetime.now(SAO_PAULO).date()
    try:
        with st.spinner("Consultando vendas no Google Sheets…"):
            # A new cache key each 15-minute window guarantees a fresh query on
            # the automatic rerun, even if the previous fetch took a few seconds.
            records, updated = fetch_sales(credentials, today.isoformat(),
                                          refresh_cycle=int(time.time() // REFRESH_SECONDS))
            realized, remaining, days, daily = totals(records, today)
    except DataError as exc:
        st.error(str(exc))
        st.stop()
    except Exception:
        st.error("Não foi possível validar os dados do Google Sheets. Confira a estrutura da aba e tente atualizar.")
        st.stop()
    progress = float(realized / GOAL)
    percent = f"{progress:.2%}".replace(".", ",")
    width = min(100.0, max(0.0, progress * 100))
    st.markdown(
        f'<div class="campaign-host">'
        f'<div class="campaign">'
        f'<img class="campaign-cash" src="{art["cedulas.png"]}" alt="">'
        f'<img class="campaign-tag" src="{art["etiqueta-desconto.png"]}" alt="">'
        f'<div class="campaign-logo">Cronômetro da Meta</div>'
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
    st.button("↻", type="primary", help="Atualizar dados do Google Sheets", key="refresh_gsheets",
              on_click=fetch_sales.clear)


if __name__ == "__main__":
    main()
