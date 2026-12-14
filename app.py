import os
import re
import unicodedata
from tempfile import TemporaryFile
from zipfile import BadZipFile, ZipFile

from defusedxml import ElementTree as ET
import xlsxwriter
from io import BytesIO
from datetime import datetime
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse, urlunparse, parse_qsl, urlencode

import pandas as pd
import psycopg
from psycopg.rows import dict_row, tuple_row
from psycopg.types.datetime import TimestampLoader
from security import configure_security
from flask import Flask, abort, render_template, request, redirect, url_for, flash, send_file

app = Flask(__name__)
configure_security(app)


def normalize_database_url(url: str) -> str:
    if not url:
        raise RuntimeError("DATABASE_URL não configurada.")
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    parsed = urlparse(url)
    if parsed.scheme != "postgresql" or not parsed.netloc:
        raise RuntimeError("Use uma URL PostgreSQL com host ou usuário explícito.")
    q = dict(parse_qsl(parsed.query, keep_blank_values=True))
    local = not parsed.hostname and q.get("host", "").startswith("/")
    if not local and q.get("sslmode", "require") not in {"require", "verify-ca", "verify-full"}:
        raise RuntimeError("PostgreSQL remoto requer TLS.")
    q.setdefault("sslmode", "require")
    return urlunparse(parsed._replace(query=urlencode(q)))


DATABASE_URL = os.environ["DATABASE_URL"]
CONNECTION_URL = normalize_database_url(DATABASE_URL)


def get_conn():
    return psycopg.connect(CONNECTION_URL, row_factory=dict_row)


def dec(v, default=0):
    if v is None:
        return Decimal(default)
    if isinstance(v, Decimal):
        return v
    if isinstance(v, (int, float)) and not pd.isna(v):
        return Decimal(str(v))
    s = str(v).strip()
    if s == "" or s.lower() in {"nan", "none", "-"}:
        return Decimal(default)
    s = s.replace("R$", "").replace(" ", "")
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return Decimal(s)
    except InvalidOperation:
        return Decimal(default)


def txt(v):
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return ""
    return str(v).strip()


def fmt_qtd(v):
    """Formata quantidades sem zeros decimais desnecessários para uso nos templates Jinja."""
    try:
        d = dec(v)
        if d == d.to_integral_value():
            return str(int(d))
        return format(d.normalize(), "f")
    except Exception:
        return "0" if v is None else str(v)


def fmt_moeda(v):
    """Formata valor monetário no padrão brasileiro, sem o prefixo R$."""
    try:
        d = dec(v)
        s = f"{d:,.2f}"
        return s.replace(",", "X").replace(".", ",").replace("X", ".")
    except Exception:
        return "0,00"


# Disponibiliza os formatadores tanto como funções globais
# ({{ fmt_qtd(x) }}) quanto como filtros ({{ x|fmt_qtd }}).
app.jinja_env.globals.update(fmt_qtd=fmt_qtd, fmt_moeda=fmt_moeda)
app.jinja_env.filters.update(fmt_qtd=fmt_qtd, fmt_moeda=fmt_moeda)


def norm_col(c):
    s = str(c).strip().lower()
    # Remove acentos e símbolos de forma segura.
    # Evita erro de str.maketrans quando a quantidade de caracteres não bate.
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.replace("º", "").replace("°", "").replace("#", "")
    s = re.sub(r"[^a-z0-9]+", "_", s).strip("_")
    return s


def first_col(df, *names):
    norm_map = {norm_col(c): c for c in df.columns}
    for n in names:
        key = norm_col(n)
        if key in norm_map:
            return norm_map[key]
    return None


def get_value(row, col, default=""):
    if not col or col not in row:
        return default
    v = row[col]
    if pd.isna(v):
        return default
    return v


def find_header_row(path, sheet_name=0, marker="N.º de venda"):
    raw = pd.read_excel(path, sheet_name=sheet_name, header=None, nrows=15)
    for i in range(len(raw)):
        vals = [str(x).strip() for x in raw.iloc[i].tolist()]
        if marker in vals:
            return i
    return 0


def make_unique_columns(cols):
    seen = {}
    out = []
    for c in cols:
        base = str(c).strip()
        if base in seen:
            seen[base] += 1
            out.append(f"{base}.{seen[base]}")
        else:
            seen[base] = 0
            out.append(base)
    return out


def init_db():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS produtos (
                    id SERIAL PRIMARY KEY,
                    codigo TEXT UNIQUE NOT NULL,
                    codigos_alternativos TEXT DEFAULT '',
                    sku TEXT DEFAULT '',
                    descricao TEXT NOT NULL,
                    quantidade NUMERIC(12,3) NOT NULL DEFAULT 0,
                    estoque_minimo NUMERIC(12,3) NOT NULL DEFAULT 0,
                    localizacao TEXT DEFAULT '',
                    custo_produto NUMERIC(12,2) NOT NULL DEFAULT 0,
                    ativo BOOLEAN NOT NULL DEFAULT TRUE,
                    observacoes TEXT DEFAULT '',
                    criado_em TIMESTAMP NOT NULL DEFAULT NOW(),
                    atualizado_em TIMESTAMP NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS anuncios_ml (
                    id SERIAL PRIMARY KEY,
                    codigo_anuncio_ml TEXT UNIQUE NOT NULL,
                    sku_anuncio TEXT DEFAULT '',
                    titulo TEXT DEFAULT '',
                    forma_entrega TEXT DEFAULT '',
                    status TEXT DEFAULT '',
                    ativo BOOLEAN NOT NULL DEFAULT TRUE,
                    criado_em TIMESTAMP NOT NULL DEFAULT NOW(),
                    atualizado_em TIMESTAMP NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS composicao_anuncio (
                    id SERIAL PRIMARY KEY,
                    anuncio_id INTEGER NOT NULL REFERENCES anuncios_ml(id) ON DELETE CASCADE,
                    produto_id INTEGER NOT NULL REFERENCES produtos(id) ON DELETE CASCADE,
                    quantidade_por_venda NUMERIC(12,3) NOT NULL DEFAULT 1,
                    UNIQUE(anuncio_id, produto_id)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS vendas_ml (
                    id SERIAL PRIMARY KEY,
                    chave_venda TEXT UNIQUE NOT NULL,
                    numero_venda TEXT NOT NULL,
                    data_venda TIMESTAMP NULL,
                    codigo_anuncio_ml TEXT DEFAULT '',
                    sku TEXT DEFAULT '',
                    titulo TEXT DEFAULT '',
                    quantidade_vendida NUMERIC(12,3) NOT NULL DEFAULT 0,
                    valor_unitario NUMERIC(12,2) NOT NULL DEFAULT 0,
                    forma_entrega TEXT DEFAULT '',
                    status_venda TEXT DEFAULT '',
                    is_full BOOLEAN NOT NULL DEFAULT FALSE,
                    processada BOOLEAN NOT NULL DEFAULT FALSE,
                    mensagem TEXT DEFAULT '',
                    arquivo TEXT DEFAULT '',
                    importado_em TIMESTAMP NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS movimentacoes_estoque (
                    id SERIAL PRIMARY KEY,
                    produto_id INTEGER NOT NULL REFERENCES produtos(id) ON DELETE CASCADE,
                    tipo TEXT NOT NULL,
                    quantidade NUMERIC(12,3) NOT NULL,
                    saldo_anterior NUMERIC(12,3) NOT NULL,
                    saldo_novo NUMERIC(12,3) NOT NULL,
                    origem TEXT DEFAULT '',
                    referencia TEXT DEFAULT '',
                    observacao TEXT DEFAULT '',
                    criado_em TIMESTAMP NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("ALTER TABLE produtos ADD COLUMN IF NOT EXISTS ean TEXT DEFAULT ''")
            cur.execute("ALTER TABLE produtos ADD COLUMN IF NOT EXISTS ncm TEXT DEFAULT ''")
            cur.execute("ALTER TABLE produtos ADD COLUMN IF NOT EXISTS pendente_revisao BOOLEAN NOT NULL DEFAULT FALSE")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS fornecedores (
                    id SERIAL PRIMARY KEY,
                    cnpj TEXT UNIQUE NOT NULL,
                    razao_social TEXT NOT NULL,
                    nome_fantasia TEXT DEFAULT '',
                    ie TEXT DEFAULT '',
                    endereco TEXT DEFAULT '',
                    cidade TEXT DEFAULT '',
                    uf TEXT DEFAULT '',
                    telefone TEXT DEFAULT '',
                    email TEXT DEFAULT '',
                    criado_em TIMESTAMP NOT NULL DEFAULT NOW(),
                    atualizado_em TIMESTAMP NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS notas_fiscais_entrada (
                    id SERIAL PRIMARY KEY,
                    chave_nfe TEXT UNIQUE NOT NULL,
                    numero_nf TEXT DEFAULT '',
                    serie_nf TEXT DEFAULT '',
                    data_emissao TIMESTAMP NULL,
                    data_entrada TIMESTAMP NOT NULL DEFAULT NOW(),
                    fornecedor_id INTEGER REFERENCES fornecedores(id),
                    valor_total NUMERIC(12,2) NOT NULL DEFAULT 0,
                    arquivo_xml_nome TEXT DEFAULT '',
                    criado_em TIMESTAMP NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS itens_nota_fiscal_entrada (
                    id SERIAL PRIMARY KEY,
                    nota_id INTEGER NOT NULL REFERENCES notas_fiscais_entrada(id) ON DELETE CASCADE,
                    produto_id INTEGER REFERENCES produtos(id),
                    codigo_produto_fornecedor TEXT DEFAULT '',
                    descricao TEXT DEFAULT '',
                    ncm TEXT DEFAULT '',
                    cfop TEXT DEFAULT '',
                    ean TEXT DEFAULT '',
                    quantidade NUMERIC(12,3) NOT NULL DEFAULT 0,
                    valor_unitario NUMERIC(12,4) NOT NULL DEFAULT 0,
                    valor_total NUMERIC(12,2) NOT NULL DEFAULT 0
                )
            """)
            cur.execute("ALTER TABLE itens_nota_fiscal_entrada ADD COLUMN IF NOT EXISTS pendente_vinculo BOOLEAN NOT NULL DEFAULT FALSE")
            cur.execute("ALTER TABLE itens_nota_fiscal_entrada ADD COLUMN IF NOT EXISTS processado_estoque BOOLEAN NOT NULL DEFAULT TRUE")
            cur.execute("ALTER TABLE itens_nota_fiscal_entrada ADD COLUMN IF NOT EXISTS fornecedor_id INTEGER REFERENCES fornecedores(id)")
            cur.execute("ALTER TABLE itens_nota_fiscal_entrada ADD COLUMN IF NOT EXISTS vinculo_id INTEGER")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS vinculos_produto_fornecedor (
                    id SERIAL PRIMARY KEY,
                    fornecedor_id INTEGER NOT NULL REFERENCES fornecedores(id) ON DELETE CASCADE,
                    produto_id INTEGER NOT NULL REFERENCES produtos(id) ON DELETE CASCADE,
                    codigo_produto_fornecedor TEXT NOT NULL,
                    descricao_produto_fornecedor TEXT DEFAULT '',
                    ean TEXT DEFAULT '',
                    ncm TEXT DEFAULT '',
                    criado_em TIMESTAMP NOT NULL DEFAULT NOW(),
                    atualizado_em TIMESTAMP NOT NULL DEFAULT NOW(),
                    UNIQUE(fornecedor_id, codigo_produto_fornecedor)
                )
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_vinculos_fornecedor_codigo ON vinculos_produto_fornecedor(fornecedor_id, codigo_produto_fornecedor)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_itens_nf_pendente ON itens_nota_fiscal_entrada(pendente_vinculo, processado_estoque)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_fornecedores_cnpj ON fornecedores(cnpj)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_notas_chave ON notas_fiscais_entrada(chave_nfe)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_produtos_codigo ON produtos(codigo)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_anuncios_codigo ON anuncios_ml(codigo_anuncio_ml)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_vendas_codigo ON vendas_ml(codigo_anuncio_ml)")
            conn.commit()


app.cli.command("init-db")(init_db)


@app.route("/")
def index():
    # O Render faz HEAD / repetidamente para detectar se o serviço está vivo.
    # Responder sem consultar o banco deixa a detecção da porta muito mais rápida.
    if request.method == "HEAD":
        return "", 200
    busca = request.args.get("busca", "").strip()
    filtro = request.args.get("filtro", "todos")
    where = ["p.ativo = TRUE"]
    params = []
    if busca:
        like = f"%{busca}%"
        where.append("(p.codigo ILIKE %s OR p.sku ILIKE %s OR p.descricao ILIKE %s OR p.codigos_alternativos ILIKE %s)")
        params += [like, like, like, like]
    if filtro == "baixo":
        where.append("p.estoque_minimo > 0 AND p.quantidade <= p.estoque_minimo")
    if filtro == "negativo":
        where.append("p.quantidade < 0")
    sql_where = " AND ".join(where)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(f"""
            SELECT p.*,
                   COALESCE((SELECT COUNT(*) FROM composicao_anuncio ca WHERE ca.produto_id=p.id),0) AS qtd_anuncios
            FROM produtos p
            WHERE {sql_where}
            ORDER BY
                CASE WHEN p.estoque_minimo > 0 AND p.quantidade <= p.estoque_minimo THEN 0 ELSE 1 END,
                p.descricao
            LIMIT 500
        """, params)
        produtos = cur.fetchall()
        cur.execute("SELECT COUNT(*) total, COALESCE(SUM(quantidade),0) qtd FROM produtos WHERE ativo=TRUE")
        k_prod = cur.fetchone()
        cur.execute("SELECT COUNT(*) total FROM produtos WHERE ativo=TRUE AND estoque_minimo > 0 AND quantidade <= estoque_minimo")
        baixo = cur.fetchone()["total"]
        cur.execute("SELECT COUNT(*) total FROM anuncios_ml WHERE ativo=TRUE")
        anuncios = cur.fetchone()["total"]
        cur.execute("""
            SELECT COUNT(*) total
            FROM anuncios_ml a
            WHERE a.ativo=TRUE
              AND NOT EXISTS (SELECT 1 FROM composicao_anuncio ca WHERE ca.anuncio_id=a.id)
        """)
        anuncios_sem_composicao = cur.fetchone()["total"]
        cur.execute("SELECT COUNT(*) total FROM vendas_ml WHERE importado_em::date = CURRENT_DATE")
        vendas_hoje = cur.fetchone()["total"]
    return render_template("index.html", produtos=produtos, busca=busca, filtro=filtro, k_prod=k_prod, baixo=baixo, anuncios=anuncios, anuncios_sem_composicao=anuncios_sem_composicao, vendas_hoje=vendas_hoje)


@app.route("/produto/novo", methods=["GET", "POST"])
def produto_novo():
    return produto_form(None)


@app.route("/produto/<int:produto_id>", methods=["GET", "POST"])
def produto_editar(produto_id):
    return produto_form(produto_id)


def produto_form(produto_id):
    with get_conn() as conn, conn.cursor() as cur:
        produto = None
        if produto_id:
            cur.execute("SELECT * FROM produtos WHERE id=%s", (produto_id,))
            produto = cur.fetchone()
            if not produto:
                flash("Produto não encontrado.", "danger")
                return redirect(url_for("index"))
        if request.method == "POST":
            codigo = request.form.get("codigo", "").strip()
            descricao = request.form.get("descricao", "").strip()
            if not codigo or not descricao:
                flash("Código e descrição são obrigatórios.", "danger")
                return render_template("produto.html", produto=produto)
            dados = {
                "codigo": codigo,
                "codigos_alternativos": request.form.get("codigos_alternativos", "").strip(),
                "sku": request.form.get("sku", "").strip(),
                "descricao": descricao,
                "quantidade": dec(request.form.get("quantidade")),
                "estoque_minimo": dec(request.form.get("estoque_minimo")),
                "localizacao": request.form.get("localizacao", "").strip(),
                "custo_produto": dec(request.form.get("custo_produto")),
                "observacoes": request.form.get("observacoes", "").strip(),
            }
            if produto_id:
                cur.execute("""
                    UPDATE produtos SET codigo=%s, codigos_alternativos=%s, sku=%s, descricao=%s,
                    quantidade=%s, estoque_minimo=%s, localizacao=%s, custo_produto=%s,
                    observacoes=%s, atualizado_em=NOW()
                    WHERE id=%s
                """, (*dados.values(), produto_id))
            else:
                cur.execute("""
                    INSERT INTO produtos (codigo, codigos_alternativos, sku, descricao, quantidade, estoque_minimo,
                    localizacao, custo_produto, observacoes)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """, tuple(dados.values()))
            conn.commit()
            flash("Produto salvo com sucesso.", "success")
            return redirect(url_for("index"))
        return render_template("produto.html", produto=produto)


@app.route("/produto/<int:produto_id>/ajuste", methods=["POST"])
def ajuste_estoque(produto_id):
    tipo = request.form.get("tipo", "ajuste")
    qtd = dec(request.form.get("quantidade"))
    obs = request.form.get("observacao", "").strip()
    sinal = Decimal(1)
    if tipo in ["saida", "ajuste_negativo"]:
        sinal = Decimal(-1)
    delta = qtd * sinal
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT quantidade FROM produtos WHERE id=%s FOR UPDATE", (produto_id,))
        p = cur.fetchone()
        if not p:
            flash("Produto não encontrado.", "danger")
            return redirect(url_for("index"))
        anterior = dec(p["quantidade"])
        novo = anterior + delta
        cur.execute("UPDATE produtos SET quantidade=%s, atualizado_em=NOW() WHERE id=%s", (novo, produto_id))
        cur.execute("""
            INSERT INTO movimentacoes_estoque (produto_id, tipo, quantidade, saldo_anterior, saldo_novo, origem, observacao)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
        """, (produto_id, tipo, delta, anterior, novo, "ajuste_manual", obs))
        conn.commit()
    flash("Estoque ajustado.", "success")
    return redirect(url_for("produto_editar", produto_id=produto_id))


@app.route("/anuncios")
def anuncios():
    q = request.args.get("q", "").strip()
    filtro = request.args.get("filtro", "todos").strip()

    where = ["a.ativo=TRUE"]
    params = []

    if q:
        like = f"%{q}%"
        where.append("""
            (
                a.codigo_anuncio_ml ILIKE %s OR
                COALESCE(a.sku_anuncio, '') ILIKE %s OR
                COALESCE(a.titulo, '') ILIKE %s OR
                COALESCE(a.forma_entrega, '') ILIKE %s OR
                COALESCE(a.status, '') ILIKE %s
            )
        """)
        params.extend([like, like, like, like, like])

    having = ""
    if filtro == "sem_composicao":
        having = "HAVING COUNT(ca.id)=0"
    elif filtro == "com_composicao":
        having = "HAVING COUNT(ca.id)>0"

    sql = f"""
        SELECT a.*, COUNT(ca.id) AS itens_composicao
        FROM anuncios_ml a
        LEFT JOIN composicao_anuncio ca ON ca.anuncio_id=a.id
        WHERE {' AND '.join(where)}
        GROUP BY a.id
        {having}
        ORDER BY a.titulo, a.codigo_anuncio_ml
        LIMIT 300
    """

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()

    return render_template("anuncios.html", anuncios=rows, q=q, filtro=filtro)


@app.route("/anuncio/<int:anuncio_id>")
def anuncio_detalhe(anuncio_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM anuncios_ml WHERE id=%s", (anuncio_id,))
        anuncio = cur.fetchone()
        cur.execute("""
            SELECT ca.*, p.codigo, p.descricao, p.quantidade
            FROM composicao_anuncio ca
            JOIN produtos p ON p.id=ca.produto_id
            WHERE ca.anuncio_id=%s ORDER BY p.descricao
        """, (anuncio_id,))
        comps = cur.fetchall()
        cur.execute("SELECT id, codigo, descricao FROM produtos WHERE ativo=TRUE ORDER BY descricao")
        produtos = cur.fetchall()
    return render_template("anuncio.html", anuncio=anuncio, comps=comps, produtos=produtos)


@app.route("/anuncio/<int:anuncio_id>/composicao", methods=["POST"])
def add_composicao(anuncio_id):
    produto_id_raw = (request.form.get("produto_id") or "").strip()
    produto_busca = (request.form.get("produto_busca") or "").strip()
    qtd = dec(request.form.get("quantidade_por_venda"), 1)

    if not produto_id_raw:
        flash("Selecione um produto válido da lista antes de salvar a composição.", "warning")
        return redirect(url_for("anuncio_detalhe", anuncio_id=anuncio_id))

    try:
        produto_id = int(produto_id_raw)
    except ValueError:
        flash("Produto inválido. Pesquise e selecione novamente.", "danger")
        return redirect(url_for("anuncio_detalhe", anuncio_id=anuncio_id))

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, codigo, descricao FROM produtos WHERE id=%s AND ativo=TRUE", (produto_id,))
        produto = cur.fetchone()
        if not produto:
            flash("Produto não encontrado ou inativo. Pesquise e selecione novamente.", "danger")
            return redirect(url_for("anuncio_detalhe", anuncio_id=anuncio_id))

        cur.execute("""
            INSERT INTO composicao_anuncio (anuncio_id, produto_id, quantidade_por_venda)
            VALUES (%s,%s,%s)
            ON CONFLICT (anuncio_id, produto_id)
            DO UPDATE SET quantidade_por_venda=EXCLUDED.quantidade_por_venda
        """, (anuncio_id, produto_id, qtd))
        conn.commit()
    flash("Composição salva.", "success")
    return redirect(url_for("anuncio_detalhe", anuncio_id=anuncio_id))


@app.route("/composicao/<int:comp_id>/excluir", methods=["POST"])
def excluir_composicao(comp_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT anuncio_id FROM composicao_anuncio WHERE id=%s", (comp_id,))
        r = cur.fetchone()
        if r:
            anuncio_id = r["anuncio_id"]
            cur.execute("DELETE FROM composicao_anuncio WHERE id=%s", (comp_id,))
            conn.commit()
            flash("Item removido da composição.", "success")
            return redirect(url_for("anuncio_detalhe", anuncio_id=anuncio_id))
    return redirect(url_for("anuncios"))


@app.route("/modelo-produtos")
def modelo_produtos():
    cols = [
        "CODIGO_PRODUTO", "CODIGOS_ALTERNATIVOS", "SKU_PRODUTO", "DESCRICAO_PRODUTO", "QUANTIDADE_ESTOQUE",
        "ESTOQUE_MINIMO", "LOCALIZACAO", "CUSTO_PRODUTO", "OBSERVACOES",
        "CODIGO_ANUNCIO_ML", "SKU_ANUNCIO", "TITULO_ANUNCIO", "FORMA_ENTREGA", "STATUS_ANUNCIO", "QTD_POR_VENDA"
    ]
    exemplo = [{
        "CODIGO_PRODUTO": "COIFA-KOMBI",
        "CODIGOS_ALTERNATIVOS": "ALT1; ALT2",
        "SKU_PRODUTO": "COIFA-KOMBI",
        "DESCRICAO_PRODUTO": "Coifa semi eixo Kombi",
        "QUANTIDADE_ESTOQUE": 10,
        "ESTOQUE_MINIMO": 2,
        "LOCALIZACAO": "Prateleira ML A1",
        "CUSTO_PRODUTO": 15.50,
        "OBSERVACOES": "Produto simples",
        "CODIGO_ANUNCIO_ML": "MLB0000000000",
        "SKU_ANUNCIO": "KIT-COIFA-KOMBI",
        "TITULO_ANUNCIO": "Kit Coifa Semi Eixo Kombi Par",
        "FORMA_ENTREGA": "Mercado Envios",
        "STATUS_ANUNCIO": "Ativo",
        "QTD_POR_VENDA": 2,
    }]
    df = pd.DataFrame(exemplo, columns=cols)
    bio = BytesIO()
    with pd.ExcelWriter(bio, engine="xlsxwriter") as writer:
        df.to_excel(writer, index=False, sheet_name="Produtos_Anuncios")
        ws = writer.sheets["Produtos_Anuncios"]
        for i, c in enumerate(cols):
            ws.set_column(i, i, max(16, len(c)+2))
    bio.seek(0)
    return send_file(bio, as_attachment=True, download_name="modelo_produtos_anuncios_ml.xlsx", mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")




def read_workbook(file_storage):
    data = file_storage.read()
    try:
        with ZipFile(BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > 1000 or sum(e.file_size for e in entries) > 32 * 1024 * 1024:
                abort(413, "Divida a planilha em arquivos menores.")
    except BadZipFile:
        if data.startswith(bytes.fromhex("D0CF11E0A1B11AE1")):
            return data  # XLS binário legado (xlrd)
        abort(400, "Envie uma planilha XLS ou XLSX válida.")
    return data


def detectar_planilha_produtos(file_storage):
    """Lê tanto o modelo do sistema quanto o relatório de anúncios do Mercado Livre."""
    data = read_workbook(file_storage)

    def read_first():
        bio = BytesIO(data)
        return pd.read_excel(bio, sheet_name=0).dropna(how="all")

    df = read_first()
    col_codigo = first_col(df, "CODIGO_PRODUTO", "CODIGO", "Código")
    col_desc = first_col(df, "DESCRICAO_PRODUTO", "DESCRIÇÃO_PRODUTO", "DESCRICAO", "Descrição")
    if col_codigo and col_desc:
        return df, "modelo_sistema"

    # Tenta detectar relatório exportado pelo Mercado Livre: aba Anúncios,
    # cabeçalho técnico na primeira linha e linhas 1-4 com ajuda/descrição.
    bio = BytesIO(data)
    xls = pd.ExcelFile(bio)
    sheet = "Anúncios" if "Anúncios" in xls.sheet_names else ("Anuncios" if "Anuncios" in xls.sheet_names else None)
    if sheet:
        bio = BytesIO(data)
        df_ml = pd.read_excel(bio, sheet_name=sheet, header=0, skiprows=[1, 2, 3, 4]).dropna(how="all")
        if first_col(df_ml, "ITEM_ID") and first_col(df_ml, "TITLE"):
            item = first_col(df_ml, "ITEM_ID")
            prod = first_col(df_ml, "PRODUCT_NUMBER")
            title = first_col(df_ml, "TITLE")
            qty = first_col(df_ml, "QUANTITY")
            ship = first_col(df_ml, "SHIPPING_METHOD")
            status = first_col(df_ml, "STATUS")
            price = first_col(df_ml, "PRICE")
            listing = first_col(df_ml, "LISTING_TYPE")
            out = pd.DataFrame()
            out["CODIGO_PRODUTO"] = df_ml[prod].where(df_ml[prod].notna(), df_ml[item]) if prod else df_ml[item]
            out["CODIGOS_ALTERNATIVOS"] = ""
            out["SKU_PRODUTO"] = df_ml[prod] if prod else df_ml[item]
            out["DESCRICAO_PRODUTO"] = df_ml[title]
            out["QUANTIDADE_ESTOQUE"] = 0  # No relatório do ML, QUANTITY é quantidade do anúncio/Full, não estoque interno real.
            out["ESTOQUE_MINIMO"] = ""
            out["LOCALIZACAO"] = ""
            out["CUSTO_PRODUTO"] = ""
            out["OBSERVACOES"] = "Importado do relatório de anúncios Mercado Livre"
            out["CODIGO_ANUNCIO_ML"] = df_ml[item]
            out["SKU_ANUNCIO"] = df_ml[prod] if prod else df_ml[item]
            out["TITULO_ANUNCIO"] = df_ml[title]
            out["FORMA_ENTREGA"] = df_ml[ship] if ship else ""
            out["STATUS_ANUNCIO"] = df_ml[status] if status else ""
            out["QTD_POR_VENDA"] = 1
            out["PRECO_ANUNCIO"] = df_ml[price] if price else ""
            out["TIPO_ANUNCIO"] = df_ml[listing] if listing else ""
            out = out.dropna(subset=["CODIGO_ANUNCIO_ML", "TITULO_ANUNCIO"], how="any")
            return out, "relatorio_mercado_livre"

    return df, "desconhecido"


@app.route("/importar-produtos", methods=["GET", "POST"])
def importar_produtos():
    resultado = None
    if request.method == "POST":
        f = request.files.get("arquivo")
        if not f:
            flash("Selecione um arquivo Excel.", "danger")
            return redirect(url_for("importar_produtos"))
        df, tipo_planilha = detectar_planilha_produtos(f)
        col_codigo = first_col(df, "CODIGO_PRODUTO", "CODIGO", "Código")
        col_alt = first_col(df, "CODIGOS_ALTERNATIVOS", "Códigos alternativos", "CODIGOS ALTERNATIVOS")
        col_sku_prod = first_col(df, "SKU_PRODUTO", "SKU")
        col_desc = first_col(df, "DESCRICAO_PRODUTO", "DESCRIÇÃO_PRODUTO", "DESCRICAO", "Descrição")
        col_qtd = first_col(df, "QUANTIDADE_ESTOQUE", "QUANTIDADE", "Quantidade")
        col_min = first_col(df, "ESTOQUE_MINIMO", "Estoque mínimo")
        col_loc = first_col(df, "LOCALIZACAO", "Localização")
        col_custo = first_col(df, "CUSTO_PRODUTO", "Custo produto")
        col_obs = first_col(df, "OBSERVACOES", "Observações", "OBSERVACAO")
        col_anuncio = first_col(df, "CODIGO_ANUNCIO_ML", "# de anúncio", "codigo anuncio_ml", "Código anúncio ML")
        col_sku_an = first_col(df, "SKU_ANUNCIO", "SKU_ANÚNCIO")
        col_titulo = first_col(df, "TITULO_ANUNCIO", "Título do anúncio", "TITULO")
        col_entrega = first_col(df, "FORMA_ENTREGA", "Forma de entrega")
        col_status = first_col(df, "STATUS_ANUNCIO", "Status")
        col_qtd_venda = first_col(df, "QTD_POR_VENDA", "QUANTIDADE_POR_VENDA", "Quantidade por venda")
        if not col_codigo or not col_desc:
            flash("A planilha precisa ter CODIGO_PRODUTO e DESCRICAO_PRODUTO, ou ser o relatório do Mercado Livre na aba Anúncios.", "danger")
            return redirect(url_for("importar_produtos"))
        criados = atualizados = anuncios_criados = anuncios_atualizados = comps = 0
        with get_conn() as conn, conn.cursor() as cur:
            for _, row in df.iterrows():
                codigo_anuncio = txt(get_value(row, col_anuncio)).upper()

                # Relatório original do Mercado Livre: importa SOMENTE anúncios.
                # Não cria produto e não cria composição automática, para evitar
                # cadastrar anúncio como se fosse produto real.
                if tipo_planilha == "relatorio_mercado_livre":
                    if not codigo_anuncio:
                        continue
                    cur.execute("SELECT id FROM anuncios_ml WHERE codigo_anuncio_ml=%s", (codigo_anuncio,))
                    a = cur.fetchone()
                    dados_anuncio = (
                        txt(get_value(row, col_sku_an)),
                        txt(get_value(row, col_titulo)) or txt(get_value(row, col_desc)),
                        txt(get_value(row, col_entrega)),
                        txt(get_value(row, col_status)),
                    )
                    if a:
                        cur.execute("""
                            UPDATE anuncios_ml SET sku_anuncio=%s, titulo=%s, forma_entrega=%s, status=%s,
                            ativo=TRUE, atualizado_em=NOW() WHERE id=%s
                        """, (*dados_anuncio, a["id"]))
                        anuncios_atualizados += 1
                    else:
                        cur.execute("""
                            INSERT INTO anuncios_ml (codigo_anuncio_ml, sku_anuncio, titulo, forma_entrega, status)
                            VALUES (%s,%s,%s,%s,%s)
                        """, (codigo_anuncio, *dados_anuncio))
                        anuncios_criados += 1
                    continue

                # Modelo próprio do sistema: continua permitindo cadastrar produtos e composição,
                # para uso manual quando você quiser montar uma planilha já revisada.
                codigo = txt(get_value(row, col_codigo)).upper()
                desc = txt(get_value(row, col_desc))
                if not codigo or not desc:
                    continue
                cur.execute("SELECT id FROM produtos WHERE codigo=%s", (codigo,))
                p = cur.fetchone()
                dados = (
                    txt(get_value(row, col_alt)), txt(get_value(row, col_sku_prod)), desc,
                    dec(get_value(row, col_qtd)), dec(get_value(row, col_min)), txt(get_value(row, col_loc)),
                    dec(get_value(row, col_custo)), txt(get_value(row, col_obs)), codigo
                )
                if p:
                    cur.execute("""
                        UPDATE produtos SET codigos_alternativos=%s, sku=%s, descricao=%s, quantidade=%s,
                        estoque_minimo=%s, localizacao=%s, custo_produto=%s, observacoes=%s, atualizado_em=NOW()
                        WHERE codigo=%s RETURNING id
                    """, dados)
                    produto_id = cur.fetchone()["id"]
                    atualizados += 1
                else:
                    cur.execute("""
                        INSERT INTO produtos (codigos_alternativos, sku, descricao, quantidade, estoque_minimo,
                        localizacao, custo_produto, observacoes, codigo)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
                    """, dados)
                    produto_id = cur.fetchone()["id"]
                    criados += 1
                if codigo_anuncio:
                    cur.execute("SELECT id FROM anuncios_ml WHERE codigo_anuncio_ml=%s", (codigo_anuncio,))
                    a = cur.fetchone()
                    if a:
                        anuncio_id = a["id"]
                        cur.execute("""
                            UPDATE anuncios_ml SET sku_anuncio=%s, titulo=%s, forma_entrega=%s, status=%s,
                            ativo=TRUE, atualizado_em=NOW() WHERE id=%s
                        """, (txt(get_value(row, col_sku_an)), txt(get_value(row, col_titulo)), txt(get_value(row, col_entrega)), txt(get_value(row, col_status)), anuncio_id))
                        anuncios_atualizados += 1
                    else:
                        cur.execute("""
                            INSERT INTO anuncios_ml (codigo_anuncio_ml, sku_anuncio, titulo, forma_entrega, status)
                            VALUES (%s,%s,%s,%s,%s) RETURNING id
                        """, (codigo_anuncio, txt(get_value(row, col_sku_an)), txt(get_value(row, col_titulo)), txt(get_value(row, col_entrega)), txt(get_value(row, col_status))))
                        anuncio_id = cur.fetchone()["id"]
                        anuncios_criados += 1
                    qtdv = dec(get_value(row, col_qtd_venda), 1)
                    if qtdv <= 0:
                        qtdv = Decimal(1)
                    cur.execute("""
                        INSERT INTO composicao_anuncio (anuncio_id, produto_id, quantidade_por_venda)
                        VALUES (%s,%s,%s)
                        ON CONFLICT (anuncio_id, produto_id)
                        DO UPDATE SET quantidade_por_venda=EXCLUDED.quantidade_por_venda
                    """, (anuncio_id, produto_id, qtdv))
                    comps += 1
            conn.commit()
        resultado = {"criados": criados, "atualizados": atualizados, "anuncios_criados": anuncios_criados, "anuncios_atualizados": anuncios_atualizados, "composicoes": comps, "tipo_planilha": tipo_planilha}
        if tipo_planilha == "relatorio_mercado_livre":
            flash("Relatório de anúncios importado. Foram cadastrados/atualizados somente anúncios. Agora faça a composição manualmente.", "success")
        else:
            flash("Importação concluída.", "success")
    return render_template("importar_produtos.html", resultado=resultado)


def importar_vendas_excel(file_storage):
    # Salva em memória para permitir tentativa de leitura múltipla
    data = read_workbook(file_storage)
    bio = BytesIO(data)
    xls = pd.ExcelFile(bio)
    sheet = "Vendas BR" if "Vendas BR" in xls.sheet_names else xls.sheet_names[0]
    bio.seek(0)
    header = find_header_row(bio, sheet_name=sheet, marker="N.º de venda")
    bio.seek(0)
    df = pd.read_excel(bio, sheet_name=sheet, header=header)
    df.columns = make_unique_columns(df.columns)
    df = df.dropna(how="all")
    return df, sheet, header


@app.route("/importar-vendas", methods=["GET", "POST"])
def importar_vendas():
    resultado = None
    if request.method == "POST":
        f = request.files.get("arquivo")
        if not f:
            flash("Selecione o relatório de vendas.", "danger")
            return redirect(url_for("importar_vendas"))
        df, sheet, header = importar_vendas_excel(f)
        col_venda = first_col(df, "N.º de venda", "Nº de venda", "Numero de venda")
        col_data = first_col(df, "Data da venda")
        col_status = first_col(df, "Descrição do status", "Descricao do status")
        col_unid = first_col(df, "Unidades")
        col_sku = first_col(df, "SKU")
        col_anuncio = first_col(df, "# de anúncio", "Código anúncio", "codigo_anuncio_ml")
        col_titulo = first_col(df, "Título do anúncio", "Titulo do anuncio")
        col_preco = first_col(df, "Preço unitário de venda do anúncio (BRL)", "Preco unitario de venda do anuncio BRL")
        col_entrega = first_col(df, "Forma de entrega")
        if not col_venda or not col_anuncio or not col_unid or not col_entrega:
            flash("Não consegui identificar as colunas necessárias no relatório de vendas.", "danger")
            return render_template("importar_vendas.html", resultado=None, colunas=df.columns.tolist())
        total = len(df)
        full_ignoradas = processadas = pendentes = duplicadas = 0
        msgs = []
        arquivo = f.filename
        with get_conn() as conn, conn.cursor() as cur:
            for _, row in df.iterrows():
                numero = txt(get_value(row, col_venda))
                codigo_anuncio = txt(get_value(row, col_anuncio)).upper()
                if not numero or not codigo_anuncio:
                    continue
                qtd_vendida = dec(get_value(row, col_unid), 0)
                forma = txt(get_value(row, col_entrega))
                is_full = "mercado envios full" in forma.lower()
                chave = f"{numero}|{codigo_anuncio}|{txt(get_value(row, col_sku))}|{qtd_vendida}"
                cur.execute("SELECT id FROM vendas_ml WHERE chave_venda=%s", (chave,))
                if cur.fetchone():
                    duplicadas += 1
                    continue
                data_venda = None
                try:
                    dv = get_value(row, col_data)
                    if pd.notna(dv) and str(dv).strip():
                        parsed_date = pd.to_datetime(dv, errors="coerce")
                        if pd.notna(parsed_date):
                            data_venda = parsed_date.to_pydatetime()
                except Exception:
                    data_venda = None
                cur.execute("""
                    INSERT INTO vendas_ml (chave_venda, numero_venda, data_venda, codigo_anuncio_ml, sku, titulo,
                    quantidade_vendida, valor_unitario, forma_entrega, status_venda, is_full, processada, mensagem, arquivo)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,FALSE,'',%s) RETURNING id
                """, (chave, numero, data_venda, codigo_anuncio, txt(get_value(row, col_sku)), txt(get_value(row, col_titulo)), qtd_vendida,
                      dec(get_value(row, col_preco),0), forma, txt(get_value(row, col_status)), is_full, arquivo))
                venda_id = cur.fetchone()["id"]
                if is_full:
                    cur.execute("UPDATE vendas_ml SET processada=TRUE, mensagem=%s WHERE id=%s", ("Venda Full: não baixa estoque ML separado. Baixa ocorre no envio ao Full.", venda_id))
                    full_ignoradas += 1
                    continue
                cur.execute("SELECT id FROM anuncios_ml WHERE codigo_anuncio_ml=%s", (codigo_anuncio,))
                anuncio = cur.fetchone()
                if not anuncio:
                    msg = "Pendente: anúncio não cadastrado/composição não encontrada."
                    cur.execute("UPDATE vendas_ml SET mensagem=%s WHERE id=%s", (msg, venda_id))
                    pendentes += 1
                    msgs.append(f"{codigo_anuncio}: {msg}")
                    continue
                cur.execute("""
                    SELECT ca.quantidade_por_venda, p.id produto_id, p.codigo, p.descricao, p.quantidade
                    FROM composicao_anuncio ca
                    JOIN produtos p ON p.id=ca.produto_id
                    WHERE ca.anuncio_id=%s
                """, (anuncio["id"],))
                comps = cur.fetchall()
                if not comps:
                    msg = "Pendente: anúncio sem composição cadastrada."
                    cur.execute("UPDATE vendas_ml SET mensagem=%s WHERE id=%s", (msg, venda_id))
                    pendentes += 1
                    msgs.append(f"{codigo_anuncio}: {msg}")
                    continue
                for c in comps:
                    baixa = dec(c["quantidade_por_venda"],1) * qtd_vendida
                    anterior = dec(c["quantidade"])
                    novo = anterior - baixa
                    cur.execute("UPDATE produtos SET quantidade=%s, atualizado_em=NOW() WHERE id=%s", (novo, c["produto_id"]))
                    cur.execute("""
                        INSERT INTO movimentacoes_estoque (produto_id, tipo, quantidade, saldo_anterior, saldo_novo, origem, referencia, observacao)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                    """, (c["produto_id"], "venda_ml", -baixa, anterior, novo, "relatorio_vendas_ml", numero, f"Venda anúncio {codigo_anuncio}"))
                cur.execute("UPDATE vendas_ml SET processada=TRUE, mensagem=%s WHERE id=%s", ("Baixa realizada.", venda_id))
                processadas += 1
            conn.commit()
        resultado = {"total": total, "processadas": processadas, "full_ignoradas": full_ignoradas, "pendentes": pendentes, "duplicadas": duplicadas, "mensagens": msgs[:20], "sheet": sheet, "header": header+1}
        flash("Relatório de vendas importado.", "success")
    return render_template("importar_vendas.html", resultado=resultado)


@app.route("/vendas")
def vendas():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT importado_em, numero_venda, codigo_anuncio_ml, sku, quantidade_vendida,
                   forma_entrega, is_full, processada, mensagem
            FROM vendas_ml ORDER BY importado_em DESC, id DESC LIMIT 300
        """)
        rows = cur.fetchall()
    return render_template("vendas.html", vendas=rows)


@app.route("/movimentacoes")
def movimentacoes():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT m.*, p.codigo, p.descricao
            FROM movimentacoes_estoque m
            JOIN produtos p ON p.id=m.produto_id
            ORDER BY m.criado_em DESC, m.id DESC
            LIMIT 500
        """)
        rows = cur.fetchall()
    return render_template("movimentacoes.html", rows=rows)




def only_digits(v):
    return re.sub(r"\D+", "", txt(v))


def xml_text(node, path, default=""):
    found = node.find(path)
    return txt(found.text) if found is not None else default


def nfe_namespace(root):
    if root.tag.startswith("{"):
        return root.tag.split("}")[0].strip("{")
    return ""


def ns_tag(ns, tag):
    return f"{{{ns}}}{tag}" if ns else tag


def find_first(root, ns, tag):
    return root.find(f".//{ns_tag(ns, tag)}")


def parse_nfe_xml(file_storage):
    data = file_storage.read(2 * 1024 * 1024 + 1)
    if len(data) > 2 * 1024 * 1024:
        abort(413, "XML acima de 2 MiB.")
    root = ET.fromstring(data, forbid_dtd=True)
    ns = nfe_namespace(root)
    nfe = find_first(root, ns, "NFe") or root
    inf = find_first(nfe, ns, "infNFe")
    if inf is None:
        raise ValueError("XML não parece ser uma NF-e válida: tag infNFe não encontrada.")
    chave = txt(inf.attrib.get("Id", "")).replace("NFe", "")
    if not chave:
        prot = find_first(root, ns, "protNFe")
        if prot is not None:
            chave = xml_text(prot, f".//{ns_tag(ns,'chNFe')}")
    ide = inf.find(ns_tag(ns, "ide"))
    emit = inf.find(ns_tag(ns, "emit"))
    total = inf.find(f".//{ns_tag(ns,'ICMSTot')}")
    if emit is None or ide is None:
        raise ValueError("XML não contém dados básicos de emitente/nota.")

    ender = emit.find(ns_tag(ns, "enderEmit"))
    fornecedor = {
        "cnpj": only_digits(xml_text(emit, ns_tag(ns, "CNPJ")) or xml_text(emit, ns_tag(ns, "CPF"))),
        "razao_social": xml_text(emit, ns_tag(ns, "xNome")),
        "nome_fantasia": xml_text(emit, ns_tag(ns, "xFant")),
        "ie": xml_text(emit, ns_tag(ns, "IE")),
        "endereco": "",
        "cidade": "",
        "uf": "",
        "telefone": "",
    }
    if ender is not None:
        fornecedor["endereco"] = " ".join(x for x in [
            xml_text(ender, ns_tag(ns, "xLgr")),
            xml_text(ender, ns_tag(ns, "nro")),
            xml_text(ender, ns_tag(ns, "xBairro")),
        ] if x)
        fornecedor["cidade"] = xml_text(ender, ns_tag(ns, "xMun"))
        fornecedor["uf"] = xml_text(ender, ns_tag(ns, "UF"))
        fornecedor["telefone"] = xml_text(ender, ns_tag(ns, "fone"))

    nota = {
        "chave_nfe": chave,
        "numero_nf": xml_text(ide, ns_tag(ns, "nNF")),
        "serie_nf": xml_text(ide, ns_tag(ns, "serie")),
        "data_emissao": None,
        "valor_total": dec(xml_text(total, ns_tag(ns, "vNF")) if total is not None else "0"),
    }
    dh = xml_text(ide, ns_tag(ns, "dhEmi")) or xml_text(ide, ns_tag(ns, "dEmi"))
    if dh:
        try:
            parsed_date = pd.to_datetime(dh, errors="coerce")
            if pd.notna(parsed_date):
                nota["data_emissao"] = parsed_date.to_pydatetime().replace(tzinfo=None)
        except Exception:
            nota["data_emissao"] = None

    itens = []
    for det in inf.findall(ns_tag(ns, "det")):
        prod = det.find(ns_tag(ns, "prod"))
        if prod is None:
            continue
        itens.append({
            "codigo": txt(xml_text(prod, ns_tag(ns, "cProd"))).upper(),
            "descricao": xml_text(prod, ns_tag(ns, "xProd")),
            "ncm": xml_text(prod, ns_tag(ns, "NCM")),
            "cfop": xml_text(prod, ns_tag(ns, "CFOP")),
            "ean": txt(xml_text(prod, ns_tag(ns, "cEAN")) or xml_text(prod, ns_tag(ns, "cEANTrib"))).upper(),
            "quantidade": dec(xml_text(prod, ns_tag(ns, "qCom")), 0),
            "valor_unitario": dec(xml_text(prod, ns_tag(ns, "vUnCom")), 0),
            "valor_total": dec(xml_text(prod, ns_tag(ns, "vProd")), 0),
        })
    return fornecedor, nota, itens



def localizar_produto_por_vinculo_xml(cur, fornecedor_id, item):
    """Procura produto usando vínculo fornecedor+código. Não cria produto automático.
    Isso evita duplicidade quando o código do fornecedor é diferente do código interno da loja.
    """
    codigo = txt(item.get("codigo")).upper()
    if not codigo:
        return None, None, None
    cur.execute("""
        SELECT v.id AS vinculo_id, p.*
        FROM vinculos_produto_fornecedor v
        JOIN produtos p ON p.id = v.produto_id
        WHERE v.fornecedor_id=%s AND UPPER(v.codigo_produto_fornecedor)=UPPER(%s)
        LIMIT 1 FOR UPDATE OF p
    """, (fornecedor_id, codigo))
    produto = cur.fetchone()
    if produto:
        return produto["id"], produto["vinculo_id"], dec(produto["quantidade"])
    return None, None, None


def registrar_entrada_estoque_nf(cur, item_nota_id, produto_id, qtd, referencia, observacao):
    cur.execute("SELECT quantidade FROM produtos WHERE id=%s FOR UPDATE", (produto_id,))
    p = cur.fetchone()
    if not p:
        raise ValueError("Produto interno não encontrado para registrar entrada.")
    saldo_anterior = dec(p["quantidade"])
    saldo_novo = saldo_anterior + dec(qtd, 0)
    cur.execute("UPDATE produtos SET quantidade=%s, atualizado_em=NOW() WHERE id=%s", (saldo_novo, produto_id))
    cur.execute("""
        INSERT INTO movimentacoes_estoque
        (produto_id, tipo, quantidade, saldo_anterior, saldo_novo, origem, referencia, observacao)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
    """, (produto_id, "entrada_nf", dec(qtd,0), saldo_anterior, saldo_novo, "xml_nfe", referencia, observacao))
    cur.execute("""
        UPDATE itens_nota_fiscal_entrada
        SET produto_id=%s, pendente_vinculo=FALSE, processado_estoque=TRUE
        WHERE id=%s
    """, (produto_id, item_nota_id))


def criar_ou_atualizar_vinculo_fornecedor(cur, fornecedor_id, produto_id, item):
    codigo = txt(item.get("codigo") or item.get("codigo_produto_fornecedor")).upper()
    if not codigo:
        raise ValueError("Código do produto do fornecedor não informado.")
    cur.execute("""
        INSERT INTO vinculos_produto_fornecedor
        (fornecedor_id, produto_id, codigo_produto_fornecedor, descricao_produto_fornecedor, ean, ncm)
        VALUES (%s,%s,%s,%s,%s,%s)
        ON CONFLICT (fornecedor_id, codigo_produto_fornecedor)
        DO UPDATE SET
            produto_id=EXCLUDED.produto_id,
            descricao_produto_fornecedor=EXCLUDED.descricao_produto_fornecedor,
            ean=EXCLUDED.ean,
            ncm=EXCLUDED.ncm,
            atualizado_em=NOW()
        RETURNING id
    """, (fornecedor_id, produto_id, codigo, item.get("descricao") or "", item.get("ean") or "", item.get("ncm") or ""))
    return cur.fetchone()["id"]


@app.route("/fornecedores")
def fornecedores():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM fornecedores ORDER BY razao_social LIMIT 500")
        rows = cur.fetchall()
    return render_template("fornecedores.html", fornecedores=rows)


@app.route("/notas-fiscais")
def notas_fiscais():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT n.*, f.razao_social, f.cnpj,
                   COALESCE((SELECT COUNT(*) FROM itens_nota_fiscal_entrada i WHERE i.nota_id=n.id),0) AS qtd_itens
            FROM notas_fiscais_entrada n
            LEFT JOIN fornecedores f ON f.id=n.fornecedor_id
            ORDER BY n.criado_em DESC, n.id DESC
            LIMIT 300
        """)
        rows = cur.fetchall()
    return render_template("notas_fiscais.html", notas=rows)


@app.route("/nota-fiscal/<int:nota_id>")
def nota_fiscal_detalhe(nota_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT n.*, f.razao_social, f.cnpj, f.nome_fantasia
            FROM notas_fiscais_entrada n
            LEFT JOIN fornecedores f ON f.id=n.fornecedor_id
            WHERE n.id=%s
        """, (nota_id,))
        nota = cur.fetchone()
        cur.execute("""
            SELECT i.*, p.codigo AS codigo_sistema, p.descricao AS descricao_sistema
            FROM itens_nota_fiscal_entrada i
            LEFT JOIN produtos p ON p.id=i.produto_id
            WHERE i.nota_id=%s ORDER BY i.id
        """, (nota_id,))
        itens = cur.fetchall()
    if not nota:
        flash("Nota fiscal não encontrada.", "danger")
        return redirect(url_for("notas_fiscais"))
    return render_template("nota_fiscal_detalhe.html", nota=nota, itens=itens)


def carregar_pendentes_nota(cur, nota_id):
    cur.execute("""
        SELECT i.*, n.numero_nf, n.serie_nf, n.chave_nfe, f.razao_social, f.cnpj
        FROM itens_nota_fiscal_entrada i
        JOIN notas_fiscais_entrada n ON n.id=i.nota_id
        LEFT JOIN fornecedores f ON f.id=COALESCE(i.fornecedor_id, n.fornecedor_id)
        WHERE i.nota_id=%s AND i.pendente_vinculo=TRUE AND i.processado_estoque=FALSE
        ORDER BY i.id
    """, (nota_id,))
    return cur.fetchall()


def destino_apos_vinculo(item=None):
    origem = request.form.get("origem", "").strip()
    nota_id = request.form.get("nota_id", "").strip()
    if origem == "importacao_xml" and nota_id.isdigit():
        return redirect(url_for("importar_xml_nfe", nota_id=int(nota_id)))
    if item and item.get("nota_id"):
        return redirect(url_for("importar_xml_nfe", nota_id=item["nota_id"]))
    return redirect(url_for("pendentes_vinculo"))


@app.route("/importar-xml-nfe", methods=["GET", "POST"])
def importar_xml_nfe():
    resultado = None
    nota_em_revisao = None
    pendentes_nota = []
    produtos = []
    if request.method == "POST":
        f = request.files.get("arquivo")
        if not f:
            flash("Selecione um arquivo XML de NF-e.", "danger")
            return redirect(url_for("importar_xml_nfe"))
        try:
            fornecedor, nota, itens = parse_nfe_xml(f)
        except (ValueError, ET.ParseError):
            flash("Erro ao ler XML. Verifique o arquivo.", "danger")
            return redirect(url_for("importar_xml_nfe"))
        if not nota.get("chave_nfe"):
            flash("Não consegui identificar a chave da NF-e no XML.", "danger")
            return redirect(url_for("importar_xml_nfe"))
        if not itens:
            flash("XML lido, mas nenhum item de produto foi encontrado.", "danger")
            return redirect(url_for("importar_xml_nfe"))

        vinculados = 0
        pendentes = 0
        movimentos = 0
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT id FROM notas_fiscais_entrada WHERE chave_nfe=%s", (nota["chave_nfe"],))
            existente = cur.fetchone()
            if existente:
                flash("Essa NF-e já foi importada. A entrada de estoque não foi duplicada.", "warning")
                return redirect(url_for("nota_fiscal_detalhe", nota_id=existente["id"]))

            cnpj = fornecedor.get("cnpj") or "SEM_CNPJ"
            cur.execute("""
                INSERT INTO fornecedores (cnpj, razao_social, nome_fantasia, ie, endereco, cidade, uf, telefone)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (cnpj) DO UPDATE SET
                    razao_social=EXCLUDED.razao_social,
                    nome_fantasia=EXCLUDED.nome_fantasia,
                    ie=EXCLUDED.ie,
                    endereco=EXCLUDED.endereco,
                    cidade=EXCLUDED.cidade,
                    uf=EXCLUDED.uf,
                    telefone=EXCLUDED.telefone,
                    atualizado_em=NOW()
                RETURNING id
            """, (cnpj, fornecedor.get("razao_social") or "Fornecedor sem nome", fornecedor.get("nome_fantasia") or "", fornecedor.get("ie") or "", fornecedor.get("endereco") or "", fornecedor.get("cidade") or "", fornecedor.get("uf") or "", fornecedor.get("telefone") or ""))
            fornecedor_id = cur.fetchone()["id"]

            cur.execute("""
                INSERT INTO notas_fiscais_entrada (chave_nfe, numero_nf, serie_nf, data_emissao, fornecedor_id, valor_total, arquivo_xml_nome)
                VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id
            """, (nota["chave_nfe"], nota.get("numero_nf") or "", nota.get("serie_nf") or "", nota.get("data_emissao"), fornecedor_id, nota.get("valor_total") or 0, f.filename))
            nota_id = cur.fetchone()["id"]

            for item in itens:
                qtd = dec(item.get("quantidade"), 0)
                produto_id, vinculo_id, _saldo = localizar_produto_por_vinculo_xml(cur, fornecedor_id, item)
                if produto_id:
                    cur.execute("""
                        INSERT INTO itens_nota_fiscal_entrada
                        (nota_id, fornecedor_id, produto_id, vinculo_id, codigo_produto_fornecedor, descricao, ncm, cfop, ean, quantidade, valor_unitario, valor_total, pendente_vinculo, processado_estoque)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,FALSE,FALSE) RETURNING id
                    """, (nota_id, fornecedor_id, produto_id, vinculo_id, item.get("codigo") or "", item.get("descricao") or "", item.get("ncm") or "", item.get("cfop") or "", item.get("ean") or "", qtd, dec(item.get("valor_unitario"),0), dec(item.get("valor_total"),0)))
                    item_nota_id = cur.fetchone()["id"]
                    registrar_entrada_estoque_nf(cur, item_nota_id, produto_id, qtd, nota.get("numero_nf") or nota["chave_nfe"], f"Entrada por XML NF-e {nota.get('numero_nf') or ''}")
                    vinculados += 1
                    movimentos += 1
                else:
                    cur.execute("""
                        INSERT INTO itens_nota_fiscal_entrada
                        (nota_id, fornecedor_id, produto_id, codigo_produto_fornecedor, descricao, ncm, cfop, ean, quantidade, valor_unitario, valor_total, pendente_vinculo, processado_estoque)
                        VALUES (%s,%s,NULL,%s,%s,%s,%s,%s,%s,%s,%s,TRUE,FALSE)
                    """, (nota_id, fornecedor_id, item.get("codigo") or "", item.get("descricao") or "", item.get("ncm") or "", item.get("cfop") or "", item.get("ean") or "", qtd, dec(item.get("valor_unitario"),0), dec(item.get("valor_total"),0)))
                    pendentes += 1
            conn.commit()
        resultado = {"nota_id": nota_id, "itens": len(itens), "vinculados": vinculados, "pendentes": pendentes, "movimentos": movimentos, "fornecedor": fornecedor.get("razao_social"), "numero_nf": nota.get("numero_nf")}
        if pendentes:
            flash(f"XML importado. {movimentos} item(ns) deram entrada automaticamente e {pendentes} item(ns) precisam ser vinculados abaixo antes de concluir a nota.", "warning")
        else:
            flash("XML de NF-e importado com sucesso. Todos os itens foram reconhecidos por vínculo e deram entrada no estoque.", "success")

    nota_id_revisao = request.args.get("nota_id", type=int)
    if resultado and resultado.get("nota_id"):
        nota_id_revisao = resultado["nota_id"]

    if nota_id_revisao:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("""
                SELECT n.*, f.razao_social, f.cnpj
                FROM notas_fiscais_entrada n
                LEFT JOIN fornecedores f ON f.id=n.fornecedor_id
                WHERE n.id=%s
            """, (nota_id_revisao,))
            nota_em_revisao = cur.fetchone()
            if nota_em_revisao:
                pendentes_nota = carregar_pendentes_nota(cur, nota_id_revisao)
                cur.execute("SELECT id, codigo, descricao, quantidade FROM produtos WHERE ativo=TRUE ORDER BY descricao LIMIT 3000")
                produtos = cur.fetchall()
                if resultado is None:
                    cur.execute("SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE processado_estoque=TRUE) AS processados FROM itens_nota_fiscal_entrada WHERE nota_id=%s", (nota_id_revisao,))
                    cont = cur.fetchone()
                    resultado = {
                        "nota_id": nota_id_revisao,
                        "itens": cont["total"],
                        "vinculados": cont["processados"],
                        "pendentes": len(pendentes_nota),
                        "movimentos": cont["processados"],
                        "fornecedor": nota_em_revisao["razao_social"],
                        "numero_nf": nota_em_revisao["numero_nf"],
                    }

    return render_template("importar_xml_nfe.html", resultado=resultado, nota_em_revisao=nota_em_revisao, pendentes_nota=pendentes_nota, produtos=produtos)



@app.route("/vinculos-fornecedor")
def vinculos_fornecedor():
    busca = request.args.get("busca", "").strip()
    where = []
    params = []
    if busca:
        like = f"%{busca}%"
        where.append("(f.razao_social ILIKE %s OR v.codigo_produto_fornecedor ILIKE %s OR v.descricao_produto_fornecedor ILIKE %s OR p.codigo ILIKE %s OR p.descricao ILIKE %s)")
        params += [like, like, like, like, like]
    sql_where = "WHERE " + " AND ".join(where) if where else ""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(f"""
            SELECT v.*, f.razao_social, f.cnpj, p.codigo AS codigo_interno, p.descricao AS descricao_interna
            FROM vinculos_produto_fornecedor v
            JOIN fornecedores f ON f.id=v.fornecedor_id
            JOIN produtos p ON p.id=v.produto_id
            {sql_where}
            ORDER BY f.razao_social, v.codigo_produto_fornecedor
            LIMIT 500
        """, params)
        rows = cur.fetchall()
    return render_template("vinculos_fornecedor.html", vinculos=rows, busca=busca)


@app.route("/pendentes-vinculo")
def pendentes_vinculo():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT i.*, n.numero_nf, n.serie_nf, n.chave_nfe, f.razao_social, f.cnpj
            FROM itens_nota_fiscal_entrada i
            JOIN notas_fiscais_entrada n ON n.id=i.nota_id
            LEFT JOIN fornecedores f ON f.id=COALESCE(i.fornecedor_id, n.fornecedor_id)
            WHERE i.pendente_vinculo=TRUE AND i.processado_estoque=FALSE
            ORDER BY n.criado_em DESC, i.id DESC
            LIMIT 500
        """)
        pendentes = cur.fetchall()
        cur.execute("SELECT id, codigo, descricao, quantidade FROM produtos WHERE ativo=TRUE ORDER BY descricao LIMIT 2000")
        produtos = cur.fetchall()
    return render_template("pendentes_vinculo.html", pendentes=pendentes, produtos=produtos)


@app.route("/pendente-vinculo/<int:item_id>/vincular", methods=["POST"])
def vincular_item_pendente(item_id):
    produto_id = int(request.form.get("produto_id"))
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT i.*, n.numero_nf, n.chave_nfe, COALESCE(i.fornecedor_id, n.fornecedor_id) AS forn_id
            FROM itens_nota_fiscal_entrada i
            JOIN notas_fiscais_entrada n ON n.id=i.nota_id
            WHERE i.id=%s FOR UPDATE
        """, (item_id,))
        item = cur.fetchone()
        if not item:
            flash("Item pendente não encontrado.", "danger")
            return destino_apos_vinculo()
        if item["processado_estoque"]:
            flash("Esse item já foi processado anteriormente.", "warning")
            return destino_apos_vinculo(item)
        vinculo_id = criar_ou_atualizar_vinculo_fornecedor(cur, item["forn_id"], produto_id, item)
        cur.execute("UPDATE itens_nota_fiscal_entrada SET vinculo_id=%s WHERE id=%s", (vinculo_id, item_id))
        registrar_entrada_estoque_nf(cur, item_id, produto_id, item["quantidade"], item["numero_nf"] or item["chave_nfe"], "Entrada NF-e após vínculo manual com produto existente")
        conn.commit()
    flash("Vínculo salvo e entrada no estoque registrada.", "success")
    return destino_apos_vinculo(item)


@app.route("/pendente-vinculo/<int:item_id>/cadastrar-produto", methods=["POST"])
def cadastrar_produto_item_pendente(item_id):
    codigo_interno = request.form.get("codigo_interno", "").strip().upper()
    descricao_interna = request.form.get("descricao_interna", "").strip()
    if not codigo_interno or not descricao_interna:
        flash("Informe código interno e descrição para cadastrar o produto.", "danger")
        return destino_apos_vinculo()
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT i.*, n.numero_nf, n.chave_nfe, COALESCE(i.fornecedor_id, n.fornecedor_id) AS forn_id
            FROM itens_nota_fiscal_entrada i
            JOIN notas_fiscais_entrada n ON n.id=i.nota_id
            WHERE i.id=%s FOR UPDATE
        """, (item_id,))
        item = cur.fetchone()
        if not item:
            flash("Item pendente não encontrado.", "danger")
            return destino_apos_vinculo()
        if item["processado_estoque"]:
            flash("Esse item já foi processado anteriormente.", "warning")
            return destino_apos_vinculo(item)
        cur.execute("SELECT id FROM produtos WHERE codigo=%s", (codigo_interno,))
        existente = cur.fetchone()
        if existente:
            produto_id = existente["id"]
        else:
            cur.execute("""
                INSERT INTO produtos (codigo, sku, descricao, quantidade, custo_produto, ean, ncm, pendente_revisao, observacoes)
                VALUES (%s,%s,%s,0,%s,%s,%s,FALSE,%s) RETURNING id
            """, (codigo_interno, codigo_interno, descricao_interna, dec(item["valor_unitario"],0), item["ean"] or "", item["ncm"] or "", "Cadastrado a partir de item pendente de XML NF-e."))
            produto_id = cur.fetchone()["id"]
        vinculo_id = criar_ou_atualizar_vinculo_fornecedor(cur, item["forn_id"], produto_id, item)
        cur.execute("UPDATE itens_nota_fiscal_entrada SET vinculo_id=%s WHERE id=%s", (vinculo_id, item_id))
        registrar_entrada_estoque_nf(cur, item_id, produto_id, item["quantidade"], item["numero_nf"] or item["chave_nfe"], "Entrada NF-e após cadastro de novo produto interno")
        conn.commit()
    flash("Produto criado/vinculado e entrada no estoque registrada.", "success")
    return destino_apos_vinculo(item)

@app.route("/limpar-base", methods=["GET", "POST"])
def limpar_base():
    if not app.config["ENABLE_DATABASE_CLEANUP"]:
        abort(403)
    resumo = None
    if request.method == "POST":
        confirmacao = request.form.get("confirmacao", "").strip().upper()
        escopo = request.form.get("escopo")
        if escopo not in {"anuncios", "operacional"}:
            abort(400)
        if confirmacao != "LIMPAR":
            flash("Para limpar a base, digite LIMPAR exatamente no campo de confirmação.", "danger")
            return redirect(url_for("limpar_base"))
        with get_conn() as conn, conn.cursor() as cur:
            if escopo == "anuncios":
                cur.execute("SELECT COUNT(*) AS total FROM anuncios_ml")
                qtd_anuncios = cur.fetchone()["total"]
                cur.execute("DELETE FROM composicao_anuncio")
                cur.execute("DELETE FROM anuncios_ml")
                conn.commit()
                resumo = {"modo": "Somente anúncios e composições", "anuncios": qtd_anuncios}
                flash("Anúncios e composições foram apagados. Produtos, vendas e notas foram mantidos.", "warning")
            else:
                cur.execute("SELECT COUNT(*) AS total FROM produtos")
                qtd_produtos = cur.fetchone()["total"]
                cur.execute("SELECT COUNT(*) AS total FROM anuncios_ml")
                qtd_anuncios = cur.fetchone()["total"]
                cur.execute("SELECT COUNT(*) AS total FROM vendas_ml")
                qtd_vendas = cur.fetchone()["total"]
                cur.execute("SELECT COUNT(*) AS total FROM notas_fiscais_entrada")
                qtd_notas = cur.fetchone()["total"]
                cur.execute("""
                    TRUNCATE TABLE
                        itens_nota_fiscal_entrada,
                        notas_fiscais_entrada,
                        vinculos_produto_fornecedor,
                        fornecedores,
                        movimentacoes_estoque,
                        vendas_ml,
                        composicao_anuncio,
                        anuncios_ml,
                        produtos
                    RESTART IDENTITY CASCADE
                """)
                conn.commit()
                resumo = {"modo": "Base operacional completa", "produtos": qtd_produtos, "anuncios": qtd_anuncios, "vendas": qtd_vendas, "notas": qtd_notas}
                flash("Base operacional limpa. Agora importe os anúncios e monte as composições.", "warning")
    return render_template("limpar_base.html", resumo=resumo)


class BackupTimestampLoader(TimestampLoader):
    """Datas legadas fora do intervalo de datetime continuam legíveis como texto."""

    def load(self, data):
        try:
            return super().load(data)
        except psycopg.DataError:
            return bytes(data).decode("utf-8")


def write_backup(output):
    tables = ("produtos", "anuncios_ml", "composicao_anuncio", "vendas_ml",
              "movimentacoes_estoque", "fornecedores", "vinculos_produto_fornecedor",
              "notas_fiscais_entrada", "itens_nota_fiscal_entrada")
    options = {"strings_to_formulas": False, "strings_to_urls": False,
               "constant_memory": True, "default_date_format": "yyyy-mm-dd hh:mm:ss"}
    with get_conn() as conn, xlsxwriter.Workbook(output, options) as workbook:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        conn.adapters.register_loader("timestamp", BackupTimestampLoader)
        for table in tables:
            sheet = workbook.add_worksheet(table)
            with conn.cursor(name="backup_rows", row_factory=tuple_row) as cur:
                cur.itersize = 256
                cur.execute(f"SELECT * FROM {table}")
                sheet.write_row(0, 0, [c.name for c in cur.description])
                for number, row in enumerate(cur, 1):
                    if sheet.write_row(number, 0, row) != 0:
                        abort(422, "Dados excedem os limites do Excel.")


@app.route("/backup")
def backup():
    # O servidor WSGI fecha o arquivo temporário após enviar a resposta.
    bio = TemporaryFile()
    try:
        write_backup(bio)
        bio.seek(0)
    except Exception:
        bio.close()
        raise
    nome = f"backup_controle_estoque_ml_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    return send_file(bio, as_attachment=True, download_name=nome, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


if __name__ == "__main__":
    app.run()
