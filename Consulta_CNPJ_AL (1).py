import os
import io
import csv
import sys
import gzip
import time
import zipfile
import shutil
import tempfile
import requests
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import quote

import pandas as pd

from selenium.webdriver.chrome.service import Service
from webdriver_manager.chrome import ChromeDriverManager

# =========================
# CONFIGURAÇÕES
# =========================
BASE_URL = "https://arquivos.receitafederal.gov.br"
SHARE_TOKEN = "gn672Ad4CF8N6TK"
REMOTE_DIR = "Dados/Cadastros/CNPJ/2026-04"

UF_ALVO = "AL"
CNAES_ALVO = {"6920601", "6920602"}

OUTPUT_DIR = Path("Output")
OUTPUT_CSV = OUTPUT_DIR / f"orgs_contabeis_{UF_ALVO}_2026_04.csv"
OUTPUT_XLSX = OUTPUT_DIR / f"orgs_contabeis_{UF_ALVO}_2026_04.xlsx"

CONNECT_TIMEOUT = 20
READ_TIMEOUT = 180   
CHUNK_SIZE = 1024 * 1024  # 1 MB

# Se True, mantém CSV incremental no final
MANTER_CSV_FINAL = True

# Selenium
USAR_SELENIUM_FALLBACK = True
SELENIUM_HEADLESS = True

COLUNAS_SAIDA = [
    "CNPJ",
    "CNPJ_BASICO",
    "CNPJ_ORDEM",
    "CNPJ_DV",
    "MATRIZ_FILIAL",
    "NOME_FANTASIA",
    "SITUACAO_CADASTRAL",
    "DATA_SITUACAO_CADASTRAL",
    "MOTIVO_SITUACAO_CADASTRAL",
    "CIDADE_EXTERIOR",
    "PAIS",
    "DATA_INICIO_ATIVIDADE",
    "CNAE_PRINCIPAL",
    "CNAE_SECUNDARIO",
    "TIPO_LOGRADOURO",
    "LOGRADOURO",
    "NUMERO",
    "COMPLEMENTO",
    "BAIRRO",
    "CEP",
    "UF",
    "MUNICIPIO",
    "DDD1",
    "TELEFONE1",
    "DDD2",
    "TELEFONE2",
    "DDD_FAX",
    "FAX",
    "EMAIL",
    "SITUACAO_ESPECIAL",
    "DATA_SITUACAO_ESPECIAL",
    "ARQUIVO_ORIGEM",
]

# =========================
# UTILIDADES
# =========================

def log(msg: str):
    print(msg, flush=True)


def garantir_output():
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)


def public_dav_dir_url(remote_dir: str) -> str:
    remote_dir = remote_dir.strip("/")
    return f"{BASE_URL}/public.php/dav/files/{SHARE_TOKEN}/{remote_dir}/"


def public_dav_file_url(remote_path: str) -> str:
    remote_path = remote_path.strip("/")
    return f"{BASE_URL}/public.php/dav/files/{SHARE_TOKEN}/{remote_path}"


def public_share_url(remote_dir: str) -> str:
    # URL navegável do compartilhamento
    return (
        f"{BASE_URL}/index.php/s/{SHARE_TOKEN}"
        f"?dir=/{quote(remote_dir.strip('/'))}".replace("%2F", "/")
    )


def cnae_secundario_match(valor: str, cnaes_alvo: set[str]) -> bool:
    if not valor:
        return False
    partes = [p.strip() for p in valor.split(",") if p.strip()]
    return any(p in cnaes_alvo for p in partes)


def escrever_csv_incremental(registros, csv_path: Path, escrever_cabecalho: bool):
    if not registros:
        return

    df = pd.DataFrame(registros, columns=COLUNAS_SAIDA)
    df.to_csv(
        csv_path,
        mode="a",
        index=False,
        header=escrever_cabecalho,
        sep=";",
        encoding="utf-8-sig"
    )


# =========================
# LISTAGEM REMOTA - WEBDAV
# =========================

def propfind_list(remote_dir: str):
    url = public_dav_dir_url(remote_dir)

    headers = {
        "Depth": "1",
        "Content-Type": "application/xml; charset=utf-8",
    }

    body = """<?xml version="1.0" encoding="UTF-8"?>
    <d:propfind xmlns:d="DAV:">
      <d:prop>
        <d:displayname/>
        <d:resourcetype/>
        <d:getcontentlength/>
      </d:prop>
    </d:propfind>
    """

    tentativas = [
        {"auth": ("anonymous", "")},
        {"auth": None},
    ]

    ultimo_erro = None

    for tentativa in tentativas:
        try:
            resp = requests.request(
                method="PROPFIND",
                url=url,
                data=body.encode("utf-8"),
                headers=headers,
                auth=tentativa["auth"],
                timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
            )

            if resp.status_code not in (200, 207):
                ultimo_erro = RuntimeError(
                    f"PROPFIND retornou status {resp.status_code}"
                )
                continue

            root = ET.fromstring(resp.content)
            ns = {"d": "DAV:"}
            itens = []

            for response in root.findall("d:response", ns):
                href = response.findtext("d:href", default="", namespaces=ns)

                propstat = response.find("d:propstat", ns)
                if propstat is None:
                    continue

                prop = propstat.find("d:prop", ns)
                if prop is None:
                    continue

                displayname = prop.findtext("d:displayname", default="", namespaces=ns)
                resourcetype = prop.find("d:resourcetype", ns)

                is_dir = False
                if resourcetype is not None and resourcetype.find("d:collection", ns) is not None:
                    is_dir = True

                nome = (displayname or "").strip()
                if nome:
                    itens.append({
                        "href": href,
                        "name": nome,
                        "is_dir": is_dir,
                    })

            return itens

        except Exception as e:
            ultimo_erro = e

    raise RuntimeError(f"Falha na listagem WebDAV: {ultimo_erro}")


# =========================
# LISTAGEM REMOTA - SELENIUM
# =========================

def listar_arquivos_via_selenium(remote_dir: str):
    """
    Fallback para listar os nomes dos arquivos via navegador.
    Requer:
      pip install selenium
    e Chrome instalado.
    """
    try:
        from selenium import webdriver
        from selenium.webdriver.common.by import By
        from selenium.webdriver.chrome.options import Options
        from selenium.webdriver.support.ui import WebDriverWait
        from selenium.webdriver.support import expected_conditions as EC
    except ImportError as e:
        raise RuntimeError(
            "Selenium não está instalado. Execute: pip install selenium"
        ) from e

    url = public_share_url(remote_dir)
    log(f"Tentando listagem via Selenium: {url}")

    options = Options()
    if SELENIUM_HEADLESS:
        options.add_argument("--headless=new")
    options.add_argument("--window-size=1600,1200")
    options.add_argument("--disable-gpu")
    options.add_argument("--no-sandbox")
    options.add_argument("--log-level=3")

    driver = None
    try:
        driver = webdriver.Chrome(
            service=Service(ChromeDriverManager().install()),
            options=options)
        driver.get(url)

        # Aguarda a tabela/lista de arquivos aparecer
        WebDriverWait(driver, 30).until(
            EC.presence_of_element_located((By.TAG_NAME, "body"))
        )
        time.sleep(5)

        # Busca links/linhas com nomes de arquivo
        elementos = driver.find_elements(By.CSS_SELECTOR, "tr, a, span, div")
        nomes = set()

        for el in elementos:
            try:
                texto = (el.text or "").strip()
                if texto and "ESTABELE" in texto.upper():
                    linha = texto.split("\n")[0].strip()
                    if len(linha) < 300:
                        nomes.add(linha)
            except Exception:
                continue

        arquivos = []
        for nome in sorted(nomes):
            # Tentativa de reduzir falsos positivos:
            if "ESTABELE" in nome.upper():
                arquivos.append({
                    "name": nome,
                    "href": None,
                    "is_dir": False
                })

        if not arquivos:
            raise RuntimeError("Nenhum arquivo ESTABELE encontrado via Selenium.")

        return arquivos

    finally:
        if driver is not None:
            driver.quit()


def listar_arquivos_remotos(remote_dir: str):
    """
    Primeiro tenta WebDAV.
    Se falhar, usa Selenium.
    """
    try:
        log("Tentando listar arquivos via WebDAV...")
        itens = propfind_list(remote_dir)
        arquivos = [x for x in itens if not x["is_dir"]]
        estabele = [x for x in arquivos if "ESTABELE" in x["name"].upper()]

        if estabele:
            log(f"Listagem WebDAV bem-sucedida. {len(estabele)} arquivo(s) ESTABELE encontrado(s).")
            return sorted(estabele, key=lambda x: x["name"])
        else:
            raise RuntimeError("WebDAV respondeu, mas não retornou arquivos ESTABELE.")

    except Exception as e:
        log(f"WebDAV falhou: {e}")

        if not USAR_SELENIUM_FALLBACK:
            raise

        log("Tentando fallback com Selenium...")
        estabele = listar_arquivos_via_selenium(remote_dir)
        log(f"Listagem Selenium bem-sucedida. {len(estabele)} arquivo(s) ESTABELE encontrado(s).")
        return sorted(estabele, key=lambda x: x["name"])


# =========================
# DOWNLOAD REMOTO
# =========================

def stream_remote_file(remote_path: str):
    url = public_dav_file_url(remote_path)

    tentativas = [
        {"auth": ("anonymous", "")},
        {"auth": None},
    ]

    ultimo_erro = None

    for tentativa in tentativas:
        try:
            resp = requests.get(
                url,
                stream=True,
                auth=tentativa["auth"],
                timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
            )
            if resp.status_code == 200:
                return resp

            ultimo_erro = RuntimeError(
                f"GET falhou com status {resp.status_code} para {url}"
            )
        except Exception as e:
            ultimo_erro = e

    raise RuntimeError(f"Falha ao baixar {remote_path}: {ultimo_erro}")


def salvar_stream_temporario(resp, sufixo=""):
    """
    Salva o stream em arquivo temporário.
    Útil para ZIP e para fallback seguro.
    """
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=sufixo)
    try:
        for chunk in resp.iter_content(chunk_size=CHUNK_SIZE):
            if chunk:
                tmp.write(chunk)
        tmp.flush()
        tmp.close()
        return Path(tmp.name)
    except Exception:
        try:
            tmp.close()
        except Exception:
            pass
        try:
            os.unlink(tmp.name)
        except Exception:
            pass
        raise


def iter_text_lines_from_response(resp, file_name: str, encoding="latin1"):
    lower = file_name.lower()

    if lower.endswith(".gz"):
        gz = gzip.GzipFile(fileobj=resp.raw)
        for raw_line in gz:
            yield raw_line.decode(encoding, errors="replace")
        return

    if lower.endswith(".zip"):
        # ZIP requer acesso aleatório: salva temporário
        temp_path = salvar_stream_temporario(resp, sufixo=".zip")
        try:
            with zipfile.ZipFile(temp_path, "r") as zf:
                nomes = zf.namelist()
                if not nomes:
                    return

                nome_interno = nomes[0]
                with zf.open(nome_interno) as f:
                    for raw_line in f:
                        yield raw_line.decode(encoding, errors="replace")
        finally:
            try:
                temp_path.unlink(missing_ok=True)
            except Exception:
                pass
        return

    # texto plano
    for raw_line in resp.iter_lines(decode_unicode=False):
        if raw_line is None:
            continue
        yield raw_line.decode(encoding, errors="replace")


# =========================
# PROCESSAMENTO
# =========================

def processar_estabele_stream(resp, file_name: str, uf_alvo: str, cnaes_alvo: set[str]):
    """
    Processa arquivo remoto linha a linha.
    Retorna registros filtrados do arquivo atual.
    """
    resultados = []
    linhas_lidas = 0
    registros_filtrados = 0

    linhas = iter_text_lines_from_response(resp, file_name=file_name, encoding="latin1")
    leitor = csv.reader(linhas, delimiter=";", quotechar='"')

    for row in leitor:
        linhas_lidas += 1

        if linhas_lidas % 500000 == 0:
            log(f"   {file_name}: {linhas_lidas:,} linhas lidas | {registros_filtrados:,} filtradas")

        try:
            if len(row) < 30:
                continue

            uf = row[19].strip().upper()
            if uf != uf_alvo:
                continue

            cnae_principal = row[11].strip()
            cnae_secundario = row[12].strip()

            if not (
                cnae_principal in cnaes_alvo
                or cnae_secundario_match(cnae_secundario, cnaes_alvo)
            ):
                continue

            cnpj = row[0].zfill(8) + row[1].zfill(4) + row[2].zfill(2)

            resultados.append({
                "CNPJ": cnpj,
                "CNPJ_BASICO": row[0],
                "CNPJ_ORDEM": row[1],
                "CNPJ_DV": row[2],
                "MATRIZ_FILIAL": row[3],
                "NOME_FANTASIA": row[4],
                "SITUACAO_CADASTRAL": row[5],
                "DATA_SITUACAO_CADASTRAL": row[6],
                "MOTIVO_SITUACAO_CADASTRAL": row[7],
                "CIDADE_EXTERIOR": row[8],
                "PAIS": row[9],
                "DATA_INICIO_ATIVIDADE": row[10],
                "CNAE_PRINCIPAL": cnae_principal,
                "CNAE_SECUNDARIO": cnae_secundario,
                "TIPO_LOGRADOURO": row[13],
                "LOGRADOURO": row[14],
                "NUMERO": row[15],
                "COMPLEMENTO": row[16],
                "BAIRRO": row[17],
                "CEP": row[18],
                "UF": uf,
                "MUNICIPIO": row[20],
                "DDD1": row[21],
                "TELEFONE1": row[22],
                "DDD2": row[23],
                "TELEFONE2": row[24],
                "DDD_FAX": row[25],
                "FAX": row[26],
                "EMAIL": row[27],
                "SITUACAO_ESPECIAL": row[28],
                "DATA_SITUACAO_ESPECIAL": row[29],
                "ARQUIVO_ORIGEM": file_name,
            })
            registros_filtrados += 1

        except Exception:
            continue

    log(f"   {file_name}: finalizado | {linhas_lidas:,} linhas lidas | {registros_filtrados:,} filtradas")
    return resultados


def deduplicar_csv_por_cnpj(csv_path: Path):
    """
    Deduplica o CSV incremental por CNPJ.
    Mantém a primeira ocorrência.
    """
    if not csv_path.exists():
        return

    log("Deduplicando CSV incremental por CNPJ...")

    df = pd.read_csv(csv_path, sep=";", dtype=str, encoding="utf-8-sig")
    if df.empty:
        return

    antes = len(df)
    df = df.drop_duplicates(subset=["CNPJ"])
    depois = len(df)

    df.to_csv(csv_path, sep=";", index=False, encoding="utf-8-sig")
    log(f"Deduplicação concluída: {antes:,} -> {depois:,} registros")


def csv_para_excel(csv_path: Path, xlsx_path: Path):
    if not csv_path.exists():
        raise FileNotFoundError(f"CSV não encontrado: {csv_path}")

    log("Convertendo CSV final para Excel...")
    df = pd.read_csv(csv_path, sep=";", dtype=str, encoding="utf-8-sig")
    df.to_excel(xlsx_path, index=False)
    log(f"Excel gerado com sucesso: {xlsx_path.resolve()}")


# =========================
# EXECUÇÃO PRINCIPAL
# =========================

def main():
    garantir_output()

    if OUTPUT_CSV.exists():
        OUTPUT_CSV.unlink()

    log("Listando arquivos remotos...")
    arquivos_estabele = listar_arquivos_remotos(REMOTE_DIR)

    if not arquivos_estabele:
        raise RuntimeError("Nenhum arquivo ESTABELE encontrado.")

    log(f"Total de arquivos ESTABELE encontrados: {len(arquivos_estabele)}")

    escreveu_cabecalho = False
    total_registros = 0

    for idx, item in enumerate(arquivos_estabele, start=1):
        nome = item["name"].strip()

        # evita lixo visual do Selenium, caso apareça tamanho/data junto do nome
        # mantém apenas a primeira "palavra grande" contendo ESTABELE
        if "\n" in nome:
            nome = nome.split("\n")[0].strip()

        if " " in nome and not any(nome.lower().endswith(ext) for ext in [".csv", ".zip", ".gz", ".txt"]):
            partes = nome.split()
            candidato = None
            for p in partes:
                if "ESTABELE" in p.upper():
                    candidato = p
                    break
            if candidato:
                nome = candidato

        remote_path = f"{REMOTE_DIR}/{nome}"

        log(f"\n[{idx}/{len(arquivos_estabele)}] Processando: {nome}")

        try:
            resp = stream_remote_file(remote_path)
            registros = processar_estabele_stream(
                resp=resp,
                file_name=nome,
                uf_alvo=UF_ALVO,
                cnaes_alvo=CNAES_ALVO
            )

            if registros:
                escrever_csv_incremental(
                    registros=registros,
                    csv_path=OUTPUT_CSV,
                    escrever_cabecalho=not escreveu_cabecalho
                )
                escreveu_cabecalho = True
                total_registros += len(registros)

            log(f" -> Registros encontrados neste arquivo: {len(registros):,}")

        except Exception as e:
            log(f" -> ERRO ao processar {nome}: {e}")

    if not OUTPUT_CSV.exists():
        log("Nenhum registro encontrado para os filtros informados.")
        return

    deduplicar_csv_por_cnpj(OUTPUT_CSV)
    csv_para_excel(OUTPUT_CSV, OUTPUT_XLSX)

    if not MANTER_CSV_FINAL:
        try:
            OUTPUT_CSV.unlink(missing_ok=True)
        except Exception:
            pass

    log("\nProcessamento concluído.")
    log(f"CSV final:   {OUTPUT_CSV.resolve()}")
    log(f"Excel final: {OUTPUT_XLSX.resolve()}")
    log(f"Total bruto filtrado antes da deduplicação: {total_registros:,}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrompido pelo usuário.")
        sys.exit(1)
    except Exception as e:
        print(f"\nERRO FATAL: {e}")
        sys.exit(1)