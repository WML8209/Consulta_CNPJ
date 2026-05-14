import io
import re
import requests
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote

import pandas as pd
import streamlit as st

# =========================
# CONSTANTES
# =========================

BASE_URL = "https://arquivos.receitafederal.gov.br"
SHARE_TOKEN = "gn672Ad4CF8N6TK"

CONNECT_TIMEOUT  = 20
LIST_TIMEOUT     = 45               # timeout para listagem WebDAV
READ_TIMEOUT     = 240              # timeout por leitura de bloco (10 min p/ arquivos grandes)
CHUNK_SIZE       = 4 * 1024 * 1024  # 4 MB por bloco de download
PANDAS_CHUNKSIZE = 500_000          # linhas por chunk de leitura pandas
MAX_WORKERS      = 5                # downloads paralelos simultâneos

ESTADOS_BR = [
    "AC", "AL", "AM", "AP", "BA", "CE", "DF", "ES", "GO",
    "MA", "MG", "MS", "MT", "PA", "PB", "PE", "PI", "PR",
    "RJ", "RN", "RO", "RR", "RS", "SC", "SE", "SP", "TO",
]

COLUNAS_SAIDA = [
    "CNPJ", "CNPJ_BASICO", "CNPJ_ORDEM", "CNPJ_DV", "MATRIZ_FILIAL",
    "NOME_FANTASIA", "SITUACAO_CADASTRAL", "DATA_SITUACAO_CADASTRAL",
    "MOTIVO_SITUACAO_CADASTRAL", "CIDADE_EXTERIOR", "PAIS",
    "DATA_INICIO_ATIVIDADE", "CNAE_PRINCIPAL", "CNAE_SECUNDARIO",
    "TIPO_LOGRADOURO", "LOGRADOURO", "NUMERO", "COMPLEMENTO", "BAIRRO",
    "CEP", "UF", "MUNICIPIO", "DDD1", "TELEFONE1", "DDD2", "TELEFONE2",
    "DDD_FAX", "FAX", "EMAIL", "SITUACAO_ESPECIAL", "DATA_SITUACAO_ESPECIAL",
    "ARQUIVO_ORIGEM",
]

# =========================
# WEBDAV / LISTAGEM
# =========================

def _dav_dir_url(remote_dir: str) -> str:
    return f"{BASE_URL}/public.php/dav/files/{SHARE_TOKEN}/{remote_dir.strip('/')}/"

def _dav_file_url(remote_path: str) -> str:
    return f"{BASE_URL}/public.php/dav/files/{SHARE_TOKEN}/{remote_path.strip('/')}"

def propfind_list(remote_dir: str):
    url = public_dav_dir_url(remote_dir)
    headers = {"Depth": "1", "Content-Type": "application/xml; charset=utf-8"}
    body = b"""<?xml version="1.0" encoding="UTF-8"?>
    <d:propfind xmlns:d="DAV:">
      <d:prop><d:displayname/><d:resourcetype/></d:prop>
    </d:propfind>"""

    for auth in [("anonymous", ""), None]:
        try:
            resp = requests.request(
                "PROPFIND", url, data=body, headers=headers,
                auth=auth, timeout=(CONNECT_TIMEOUT, LIST_TIMEOUT),
            )
            if resp.status_code not in (200, 207):
                continue
            root = ET.fromstring(resp.content)
            ns = {"d": "DAV:"}
            itens = []
            for r in root.findall("d:response", ns):
                propstat = r.find("d:propstat", ns)
                if propstat is None:
                    continue
                prop = propstat.find("d:prop", ns)
                if prop is None:
                    continue
                displayname = prop.findtext("d:displayname", default="", namespaces=ns)
                rtype = prop.find("d:resourcetype", ns)
                is_dir = rtype is not None and rtype.find("d:collection", ns) is not None
                nome = (displayname or "").strip()
                if nome:
                    itens.append({"name": nome, "is_dir": is_dir})
            return itens
        except Exception:
            continue
    raise RuntimeError("Falha na listagem WebDAV")


def public_dav_dir_url(remote_dir: str) -> str:
    return _dav_dir_url(remote_dir)


def listar_arquivos_via_selenium(remote_dir: str, log_fn, headless: bool = True):
    try:
        from selenium import webdriver
        from selenium.webdriver.common.by import By
        from selenium.webdriver.chrome.options import Options
        from selenium.webdriver.chrome.service import Service
        from selenium.webdriver.support.ui import WebDriverWait
        from selenium.webdriver.support import expected_conditions as EC
        from webdriver_manager.chrome import ChromeDriverManager
        import time
    except ImportError as e:
        raise RuntimeError(
            "Selenium não instalado. Execute: pip install selenium webdriver-manager"
        ) from e

    url = (
        f"{BASE_URL}/index.php/s/{SHARE_TOKEN}"
        f"?dir=/{quote(remote_dir.strip('/'))}".replace("%2F", "/")
    )
    log_fn(f"Selenium: abrindo {url}")

    options = Options()
    if headless:
        options.add_argument("--headless=new")
    options.add_argument("--window-size=1600,1200")
    options.add_argument("--disable-gpu")
    options.add_argument("--no-sandbox")
    options.add_argument("--log-level=3")

    driver = None
    try:
        driver = webdriver.Chrome(
            service=Service(ChromeDriverManager().install()),
            options=options,
        )
        driver.get(url)
        WebDriverWait(driver, 30).until(
            EC.presence_of_element_located((By.TAG_NAME, "body"))
        )
        time.sleep(5)

        nomes = set()
        for el in driver.find_elements(By.CSS_SELECTOR, "tr, a, span, div"):
            try:
                texto = (el.text or "").strip()
                if texto and "ESTABELE" in texto.upper():
                    linha = texto.split("\n")[0].strip()
                    if len(linha) < 300:
                        nomes.add(linha)
            except Exception:
                continue
    finally:
        if driver is not None:
            driver.quit()

    arquivos = sorted(
        [{"name": n, "is_dir": False} for n in nomes if "ESTABELE" in n.upper()],
        key=lambda x: x["name"],
    )
    if not arquivos:
        raise RuntimeError("Selenium: nenhum arquivo ESTABELE encontrado na página.")
    return arquivos


def listar_arquivos_remotos(remote_dir: str, log_fn, usar_selenium: bool = False):
    log_fn("Listando arquivos via WebDAV...")
    try:
        itens = propfind_list(remote_dir)
        estabele = sorted(
            [x for x in itens if not x["is_dir"] and "ESTABELE" in x["name"].upper()],
            key=lambda x: x["name"],
        )
        if not estabele:
            raise RuntimeError("WebDAV respondeu, mas não retornou arquivos ESTABELE.")
        log_fn(f"{len(estabele)} arquivo(s) ESTABELE encontrado(s).")
        return estabele
    except Exception as e:
        log_fn(f"WebDAV falhou: {e}")
        if not usar_selenium:
            raise
        log_fn("Tentando fallback com Selenium...")
        arquivos = listar_arquivos_via_selenium(remote_dir, log_fn)
        log_fn(f"Selenium: {len(arquivos)} arquivo(s) encontrado(s).")
        return arquivos


# =========================
# DOWNLOAD + FILTRO (por arquivo)
# =========================

def normalizar_nome(nome: str) -> str:
    if "\n" in nome:
        nome = nome.split("\n")[0].strip()
    if " " in nome and not any(nome.lower().endswith(e) for e in (".csv", ".zip", ".gz", ".txt")):
        for parte in nome.split():
            if "ESTABELE" in parte.upper():
                return parte
    return nome


def baixar_processar_arquivo(args: tuple) -> tuple:
    """
    Baixa arquivo para memória (BytesIO) e filtra com pd.read_csv em chunks.
    Retorna (DataFrame filtrado, nome, total_linhas, linhas_filtradas).
    """
    item, remote_dir, uf_alvo, cnaes_alvo = args
    nome = normalizar_nome(item["name"].strip())
    remote_path = f"{remote_dir}/{nome}"
    lower = nome.lower()

    if lower.endswith(".gz"):
        compression = "gzip"
    elif lower.endswith(".zip"):
        compression = "zip"
    else:
        compression = None

    # --- download para memória com retry ---
    url = _dav_file_url(remote_path)
    MAX_TENTATIVAS = 4

    buf = None
    ultimo_erro = None

    for tentativa in range(1, MAX_TENTATIVAS + 1):
        try:
            resp = None
            for auth in [("anonymous", ""), None]:
                try:
                    r = requests.get(url, stream=True, auth=auth,
                                     timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
                    if r.status_code == 200:
                        resp = r
                        break
                except Exception:
                    continue
            if resp is None:
                raise RuntimeError(f"HTTP não retornou 200 para {nome}")

            tmp = io.BytesIO()
            for bloco in resp.iter_content(chunk_size=CHUNK_SIZE):
                if bloco:
                    tmp.write(bloco)
            tmp.seek(0)
            buf = tmp
            break  # download completo, sai do loop de retry

        except Exception as e:
            ultimo_erro = e
            if tentativa < MAX_TENTATIVAS:
                import time
                time.sleep(3 * tentativa)  # espera progressiva: 3s, 6s, 9s

    if buf is None:
        raise RuntimeError(f"Falha após {MAX_TENTATIVAS} tentativas em {nome}: {ultimo_erro}")

    # --- leitura em chunks com pandas (C) ---
    # Prefixo/sufixo de vírgula para busca literal sem regex
    cnae_tokens = [f",{c}," for c in cnaes_alvo]

    chunks_filtrados = []
    total_linhas = 0

    reader = pd.read_csv(
        buf,
        sep=";",
        header=None,
        dtype=str,
        encoding="latin1",
        compression=compression,
        on_bad_lines="skip",
        chunksize=PANDAS_CHUNKSIZE,
        usecols=list(range(30)),
    )

    for chunk in reader:
        total_linhas += len(chunk)

        # filtro UF (col 19)
        chunk = chunk[chunk.iloc[:, 19].str.strip().str.upper() == uf_alvo]
        if chunk.empty:
            continue

        # filtro CNAE principal (col 11)
        cnae_p = chunk.iloc[:, 11].str.strip()
        mask = cnae_p.isin(cnaes_alvo)

        # filtro CNAE secundário (col 12) — busca literal com vírgulas delimitadoras
        if not mask.all():
            cnae_s = "," + chunk.iloc[:, 12].fillna("").str.replace(" ", "", regex=False) + ","
            mask_s = pd.Series(False, index=chunk.index)
            for token in cnae_tokens:
                mask_s |= cnae_s.str.contains(token, regex=False, na=False)
            mask = mask | mask_s

        chunk = chunk[mask]
        if not chunk.empty:
            chunks_filtrados.append(chunk)

    if not chunks_filtrados:
        return pd.DataFrame(columns=COLUNAS_SAIDA), nome, total_linhas, 0

    df = pd.concat(chunks_filtrados, ignore_index=True)

    cnpj = (
        df.iloc[:, 0].str.zfill(8)
        + df.iloc[:, 1].str.zfill(4)
        + df.iloc[:, 2].str.zfill(2)
    )

    result = pd.DataFrame({
        "CNPJ":                    cnpj,
        "CNPJ_BASICO":             df.iloc[:, 0],
        "CNPJ_ORDEM":              df.iloc[:, 1],
        "CNPJ_DV":                 df.iloc[:, 2],
        "MATRIZ_FILIAL":           df.iloc[:, 3],
        "NOME_FANTASIA":           df.iloc[:, 4],
        "SITUACAO_CADASTRAL":      df.iloc[:, 5],
        "DATA_SITUACAO_CADASTRAL": df.iloc[:, 6],
        "MOTIVO_SITUACAO_CADASTRAL": df.iloc[:, 7],
        "CIDADE_EXTERIOR":         df.iloc[:, 8],
        "PAIS":                    df.iloc[:, 9],
        "DATA_INICIO_ATIVIDADE":   df.iloc[:, 10],
        "CNAE_PRINCIPAL":          df.iloc[:, 11].str.strip(),
        "CNAE_SECUNDARIO":         df.iloc[:, 12],
        "TIPO_LOGRADOURO":         df.iloc[:, 13],
        "LOGRADOURO":              df.iloc[:, 14],
        "NUMERO":                  df.iloc[:, 15],
        "COMPLEMENTO":             df.iloc[:, 16],
        "BAIRRO":                  df.iloc[:, 17],
        "CEP":                     df.iloc[:, 18],
        "UF":                      df.iloc[:, 19].str.strip().str.upper(),
        "MUNICIPIO":               df.iloc[:, 20],
        "DDD1":                    df.iloc[:, 21],
        "TELEFONE1":               df.iloc[:, 22],
        "DDD2":                    df.iloc[:, 23],
        "TELEFONE2":               df.iloc[:, 24],
        "DDD_FAX":                 df.iloc[:, 25],
        "FAX":                     df.iloc[:, 26],
        "EMAIL":                   df.iloc[:, 27],
        "SITUACAO_ESPECIAL":       df.iloc[:, 28],
        "DATA_SITUACAO_ESPECIAL":  df.iloc[:, 29],
        "ARQUIVO_ORIGEM":          nome,
    })

    return result, nome, total_linhas, len(result)


# =========================
# ORQUESTRAÇÃO PRINCIPAL
# =========================

def executar_consulta(uf_alvo, cnaes_alvo, ano_mes, log_fn, progress_fn, usar_selenium: bool = False):
    remote_dir = f"Dados/Cadastros/CNPJ/{ano_mes}"
    arquivos = listar_arquivos_remotos(remote_dir, log_fn, usar_selenium=usar_selenium)
    total = len(arquivos)
    log_fn(f"Iniciando processamento paralelo ({MAX_WORKERS} workers)...\n")

    parciais = []
    concluidos = 0
    args_list = [(item, remote_dir, uf_alvo, cnaes_alvo) for item in arquivos]

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = {executor.submit(baixar_processar_arquivo, args): args[0] for args in args_list}

        for future in as_completed(futures):
            concluidos += 1
            item = futures[future]
            nome = normalizar_nome(item["name"].strip())
            try:
                df_part, _, linhas, filtrados = future.result()
                log_fn(f"[{concluidos}/{total}] {nome}: {linhas:,} linhas | {filtrados:,} filtradas")
                if not df_part.empty:
                    parciais.append(df_part)
            except Exception as e:
                log_fn(f"[{concluidos}/{total}] ERRO em {nome}: {e}")

            progress_fn(concluidos / total, f"Concluído {concluidos} de {total}")

    if not parciais:
        return pd.DataFrame(columns=COLUNAS_SAIDA)

    df = pd.concat(parciais, ignore_index=True)
    antes = len(df)
    df = df.drop_duplicates(subset=["CNPJ"])
    depois = len(df)

    if antes != depois:
        log_fn(f"\nDeduplicação: {antes:,} → {depois:,} registros")

    log_fn(f"\nProcessamento concluído. Total: {depois:,} registros.")
    return df


# =========================
# DOWNLOADS
# =========================

def df_para_csv_bytes(df: pd.DataFrame) -> bytes:
    return df.to_csv(index=False, sep=";", encoding="utf-8-sig").encode("utf-8-sig")


def df_para_excel_bytes(df: pd.DataFrame) -> bytes:
    buf = io.BytesIO()
    df.to_excel(buf, index=False, engine="openpyxl")
    return buf.getvalue()


# =========================
# INTERFACE STREAMLIT
# =========================

st.set_page_config(
    page_title="Consulta CNPJ - Receita Federal",
    page_icon="🏢",
    layout="wide",
)

st.title("Consulta CNPJ - Receita Federal")
st.caption("Filtra estabelecimentos da base pública da Receita Federal por UF e CNAE.")

with st.sidebar:
    st.header("Filtros")

    uf_alvo = st.selectbox(
        "UF", ESTADOS_BR, index=ESTADOS_BR.index("AL"),
        help="Estado para filtrar os estabelecimentos.",
    )

    cnaes_input = st.text_area(
        "CNAEs (um por linha)", value="6920601\n6920602",
        help="Códigos CNAE principal ou secundário. Um código por linha.",
        height=120,
    )

    ano_mes = st.text_input(
        "Competência (AAAA-MM)", value="2026-04",
        help="Mês/ano da base de dados. Ex: 2026-04",
    )

    st.divider()
    st.header("Opções avançadas")

    usar_selenium = st.checkbox(
        "Usar Selenium como fallback",
        value=False,
        help="Ativa o Chrome headless para listar arquivos caso o WebDAV falhe. "
             "Requer selenium e webdriver-manager instalados.",
    )

    st.divider()
    st.header("Opções de saída")

    nome_arquivo = st.text_input(
        "Nome base dos arquivos",
        value=f"orgs_contabeis_{uf_alvo}",
        help="Prefixo usado nos nomes dos arquivos gerados.",
    )

    st.divider()
    iniciar = st.button("Iniciar Consulta", type="primary", use_container_width=True)

if "df_resultado" not in st.session_state:
    st.session_state["df_resultado"] = None

if iniciar:
    cnaes_alvo = {c.strip() for c in cnaes_input.splitlines() if c.strip()}

    if not cnaes_alvo:
        st.error("Informe ao menos um CNAE.")
        st.stop()
    if not ano_mes or len(ano_mes) != 7:
        st.error("Informe a competência no formato AAAA-MM.")
        st.stop()

    st.session_state["df_resultado"] = None

    st.subheader("Progresso")
    progress_bar   = st.progress(0.0, text="Iniciando...")
    log_placeholder = st.empty()
    log_msgs: list[str] = []

    def log_fn(msg: str):
        log_msgs.append(msg)
        log_placeholder.text_area(
            "Log", "\n".join(log_msgs[-80:]),
            height=260, label_visibility="collapsed",
        )

    def progress_fn(valor: float, texto: str = ""):
        progress_bar.progress(min(valor, 1.0), text=texto)

    try:
        df = executar_consulta(
            uf_alvo=uf_alvo,
            cnaes_alvo=cnaes_alvo,
            ano_mes=ano_mes,
            log_fn=log_fn,
            progress_fn=progress_fn,
            usar_selenium=usar_selenium,
        )
        progress_bar.progress(1.0, text="Concluído!")
        st.session_state["df_resultado"] = df
    except Exception as e:
        progress_bar.empty()
        st.error(f"Erro: {e}")

df_res = st.session_state.get("df_resultado")

if df_res is not None:
    st.divider()

    if df_res.empty:
        st.warning("Nenhum registro encontrado para os filtros informados.")
    else:
        st.metric("Total de registros", f"{len(df_res):,}")

        col_csv, col_xlsx = st.columns(2)
        with col_csv:
            st.download_button(
                label="Baixar CSV",
                data=df_para_csv_bytes(df_res),
                file_name=f"{nome_arquivo}_{ano_mes.replace('-', '_')}.csv",
                mime="text/csv",
                use_container_width=True,
            )
        with col_xlsx:
            st.download_button(
                label="Baixar Excel",
                data=df_para_excel_bytes(df_res),
                file_name=f"{nome_arquivo}_{ano_mes.replace('-', '_')}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                use_container_width=True,
            )
