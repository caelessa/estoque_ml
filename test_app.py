"""Integração em schema novo, exclusivamente por socket Unix local."""
from io import BytesIO
import os
from pathlib import Path
import re
import secrets
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode, quote
from getpass import getuser

import openpyxl
import psycopg
from werkzeug.security import generate_password_hash

BASE = "https://localhost"


def setUpModule():
    global app, get_conn, password, username
    socket = Path(os.environ["TEST_PG_SOCKET"]).resolve(strict=True)
    if not (socket / ".s.PGSQL.5432").is_socket():
        raise RuntimeError("Informe o diretório do socket PostgreSQL local")
    password = secrets.token_urlsafe()
    username = secrets.token_hex(8)
    params = urlencode(dict(host=str(socket), port=5432, sslmode="disable"))
    url = f"postgresql://{quote(getuser(), safe='')}@/postgres?{params}"
    isolated = patch.dict(os.environ, dict(
        DATABASE_URL=url, SECRET_KEY=secrets.token_hex(32),
        AUTH_USERNAME=username, AUTH_PASSWORD_HASH=generate_password_hash(password),
    ), clear=True)
    isolated.start()
    unittest.addModuleCleanup(isolated.stop)
    import app as module
    if module.DATABASE_URL != url:
        raise RuntimeError("O módulo já foi carregado com outra configuração.")
    app, get_conn = module.app, module.get_conn
    app.testing = True
    with get_conn() as conn:
        assert not conn.info.hostaddr


def csrf(response):
    return re.search(rb'name="csrf_token" value="([^"]+)"', response.data)[1].decode()


class Estoque(unittest.TestCase):
    def setUp(self):
        import app as module
        schema = "case_" + secrets.token_hex(10)
        with get_conn() as conn:
            conn.execute(f"CREATE SCHEMA {schema}")
        with_url = patch.object(module, "CONNECTION_URL",
                                module.CONNECTION_URL + "&" + urlencode({"options": f"-csearch_path={schema}"}))
        with_url.start()
        self.addCleanup(with_url.stop)
        module.init_db()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        app.config["LOGIN_ATTEMPTS"] = Path(tmp.name) / "attempts"
        self.client = app.test_client()

    def get(self, path):
        return self.client.get(path, base_url=BASE)

    def post(self, path, **data):
        return self.client.post(path, data=data, base_url=BASE)

    def login(self):
        token = csrf(self.get("/login"))
        response = self.post("/login", username=username, password=password, csrf_token=token)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.location, "/")
        return response

    def test_protected_routes(self):
        for rule in app.url_map.iter_rules():
            if rule.endpoint in {"sobre", "login"}:
                continue
            path = re.sub(r"<[^>]+>", "1", rule.rule)
            for method in rule.methods - {"OPTIONS"}:
                with self.subTest(path=path, method=method):
                    response = self.client.open(path, method=method, base_url=BASE)
                    self.assertEqual(response.status_code, 303)
                    self.assertEqual(response.location, "/login")
        self.assertEqual(self.client.get("/api/private", json={}, base_url=BASE).status_code, 401)

    def test_public(self):
        with patch("app.get_conn", side_effect=AssertionError):
            response = self.get("/sobre")
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"Gutos Car", response.data)
            self.assertNotIn(b"/backup", response.data)
            self.assertEqual(response.headers["X-Frame-Options"], "DENY")

    def test_session_and_csrf(self):
        self.assertEqual(self.post("/login", username=username, password=password).status_code, 400)
        old = csrf(self.get("/login"))
        cookie = next(c for c in self.login().headers.getlist("Set-Cookie") if c.startswith("__Host-estoque="))
        for attr in ("Secure", "HttpOnly", "SameSite=Lax", "__Host-estoque"):
            self.assertIn(attr, cookie)
        page = self.get("/")
        self.assertEqual(page.headers["Cache-Control"], "no-store")
        self.assertEqual(self.post("/produto/novo", csrf_token=old).status_code, 400)
        self.assertEqual(self.post("/importar-vendas").status_code, 400)
        self.assertEqual(self.get("/logout").status_code, 405)
        self.assertEqual(self.post("/logout").status_code, 400)
        self.assertEqual(self.post("/logout", csrf_token=csrf(page)).status_code, 303)
        self.assertEqual(self.get("/backup").location, "/login")

    def test_rate_limit(self):
        token = csrf(self.get("/login"))
        for _ in range(5):
            self.assertEqual(self.post("/login", username=username, password=secrets.token_hex(),
                                       csrf_token=token).status_code, 401)
        self.client = app.test_client()
        response = self.post("/login", username=username, password=password,
                             csrf_token=csrf(self.get("/login")))
        self.assertEqual(response.status_code, 429)
        with patch("security.time.time", return_value=time.time() + 301):
            self.login()

    def test_sales_and_backup(self):
        self.login()
        token = csrf(self.get("/"))
        for code in ("A", "B"):
            response = self.post("/produto/novo", codigo=code, descricao="=1+1",
                                 quantidade="20", csrf_token=token)
            self.assertEqual(response.status_code, 302)
        with get_conn() as conn:
            conn.execute("INSERT INTO anuncios_ml(codigo_anuncio_ml) VALUES ('MLB1'),('MLB2')")
            conn.execute("""INSERT INTO composicao_anuncio(anuncio_id, produto_id, quantidade_por_venda)
                            VALUES (1,1,1),(2,1,2),(2,2,3)""")
        book = openpyxl.Workbook()
        sheet = book.active
        sheet.title = "Vendas BR"
        sheet.append(["N.º de venda", "# de anúncio", "Unidades", "Forma de entrega"])
        sheet.append(["101", "MLB1", 1, "Normal"])
        sheet.append(["102", "MLB2", 2, "Normal"])
        sheet.append(["103", "MLB2", 1, "Mercado Envios Full"])
        report = BytesIO()
        book.save(report)
        for _ in range(2):
            response = self.post("/importar-vendas", csrf_token=token,
                                 arquivo=(BytesIO(report.getvalue()), "vendas.xlsx"))
            self.assertEqual(response.status_code, 200)
            with get_conn() as conn:
                rows = conn.execute("SELECT quantidade FROM produtos ORDER BY codigo")
                self.assertEqual([r["quantidade"] for r in rows], [15, 14])
                sales = conn.execute("SELECT is_full FROM vendas_ml ORDER BY numero_venda")
                self.assertEqual([r["is_full"] for r in sales], [False, False, True])
        with get_conn() as conn:
            self.assertEqual(conn.execute(
                "SELECT count(data_venda) AS n FROM vendas_ml"
            ).fetchone()["n"], 0)
            conn.execute("""INSERT INTO vendas_ml(chave_venda, numero_venda, data_venda,
                            codigo_anuncio_ml, quantidade_vendida)
                            VALUES ('legacy', '104', '48113-11-21', 'MLB1', 1)""")
        self.assertEqual(self.get("/vendas").status_code, 200)
        with self.get("/backup") as response:
            result = openpyxl.load_workbook(BytesIO(response.data))
        self.assertEqual(len(result.sheetnames), 9)
        with get_conn() as conn:
            for name in result.sheetnames:
                self.assertRegex(name, r"^[a-z_]+$")
                cursor = conn.execute(f"SELECT * FROM {name}")
                header, *records = result[name].values
                self.assertEqual(header, tuple(c.name for c in cursor.description))
                self.assertCountEqual([row[0] for row in records], [r["id"] for r in conn.execute(f"SELECT id FROM {name}")])
        products = result["produtos"]
        fields = [c.value for c in products[1]]
        cell = products.cell(2, fields.index("descricao") + 1)
        self.assertEqual(cell.value, "=1+1")
        self.assertEqual(cell.data_type, "s")
        self.assertTrue(any(str(v).startswith("48113-11-21")
                            for row in result["vendas_ml"].values for v in row))

    def test_pages(self):
        self.login()
        for rule in app.url_map.iter_rules():
            if not rule.arguments and "GET" in rule.methods and rule.endpoint != "limpar_base":
                with self.subTest(path=rule.rule):
                    with self.get(rule.rule) as page:
                        self.assertEqual(page.status_code, 200)

    def test_config(self):
        from app import normalize_database_url
        from security import configure_security
        from flask import Flask
        self.assertIn("sslmode=require", normalize_database_url("postgres://db/example"))
        with self.assertRaises(RuntimeError):
            normalize_database_url("postgresql://db/example?sslmode=disable")
        for key in ("SECRET_KEY", "AUTH_PASSWORD_HASH", "AUTH_USERNAME"):
            with patch.dict(os.environ, {key: ""}), self.assertRaises(RuntimeError):
                configure_security(Flask(__name__))

    def test_network_and_device(self):
        self.login()
        self.post("/logout", csrf_token=csrf(self.get("/")))
        known = self.client
        self.assertEqual(self.get("/").status_code, 303)
        self.client = app.test_client()
        token = csrf(self.get("/login"))
        for i in range(6):
            result = self.client.post("/login", base_url=BASE,
                                      headers={"X-Forwarded-For": f"192.0.2.{i}"},
                                      data={"csrf_token": token})
            self.assertEqual(result.status_code, 401 if i < 5 else 429)
        with patch.dict(self.client.environ_base, REMOTE_ADDR="192.0.2.70"):
            self.login()
        self.client = known
        self.login()
        from security import client_network
        with app.test_request_context(headers={"X-Forwarded-For": "192.0.2.1, 2001:db8::1"}):
            self.assertEqual(client_network(True), "2001:db8::/64")

    def test_cleanup_disabled(self):
        self.login()
        page = self.get("/")
        self.assertNotIn(b"/limpar-base", page.data)
        with patch("app.get_conn", side_effect=AssertionError):
            self.assertEqual(self.get("/limpar-base").status_code, 403)
            for scope in ("anuncios", "operacional", ""):
                self.assertEqual(self.post("/limpar-base", csrf_token=csrf(page),
                                           confirmacao="LIMPAR", escopo=scope).status_code, 403)
            with patch.dict(app.config, ENABLE_DATABASE_CLEANUP=True):
                self.assertEqual(self.post("/limpar-base", csrf_token=csrf(page),
                                           confirmacao="LIMPAR").status_code, 400)

    def test_schema(self):
        with get_conn() as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            cur = conn.execute(Path(__file__).with_name("conferencia_neon.sql").read_text())
            self.assertTrue(cur.nextset())
            self.assertEqual(cur.fetchall(), [])
            self.assertTrue(cur.nextset())
            self.assertEqual(len(cur.fetchall()), 9)

    def test_xml(self):
        self.login()
        token = csrf(self.get("/"))
        with get_conn() as conn:
            pid = conn.execute("""INSERT INTO produtos(codigo, descricao, quantidade)
                                   VALUES ('P1','Teste',4) RETURNING id""").fetchone()["id"]

        def upload(number):
            xml = f"""<nfeProc xmlns="http://www.portalfiscal.inf.br/nfe">
            <NFe><infNFe Id="NFe{number:044d}"><ide><nNF>{number}</nNF></ide>
            <emit><CNPJ>00000000000000</CNPJ><xNome>Teste</xNome></emit>
            <det nItem="1"><prod><cProd>EXT</cProd><xProd>Teste</xProd>
            <qCom>3.000</qCom><vUnCom>10</vUnCom><vProd>30</vProd></prod></det>
            </infNFe></NFe></nfeProc>"""
            return self.post("/importar-xml-nfe", csrf_token=token,
                             arquivo=(BytesIO(xml.encode()), "teste.xml"))

        def verify(notes, movements):
            with get_conn() as conn:
                items = conn.execute("SELECT * FROM itens_nota_fiscal_entrada ORDER BY id").fetchall()
                self.assertEqual(len(items), notes)
                self.assertEqual(conn.execute("SELECT count(*) AS n FROM notas_fiscais_entrada").fetchone()["n"], notes)
                self.assertEqual(conn.execute("SELECT quantidade FROM produtos").fetchone()["quantidade"], 4 + 3*movements)
                rows = conn.execute("SELECT * FROM movimentacoes_estoque ORDER BY id").fetchall()
                self.assertEqual(len(rows), movements)
                for i, row in enumerate(rows):
                    self.assertEqual((row["tipo"], row["saldo_anterior"], row["saldo_novo"]),
                                     ("entrada_nf", 4 + i*3, 7 + i*3))
                for item in items:
                    self.assertEqual(item["pendente_vinculo"], not movements)
                    self.assertEqual(item["processado_estoque"], bool(movements))
                    if movements:
                        self.assertEqual(item["produto_id"], pid)
                        self.assertEqual(item["vinculo_id"], items[0]["vinculo_id"])
                        self.assertIsNotNone(item["vinculo_id"])
                return items[0]["id"]

        self.assertEqual(upload(1).status_code, 200)
        item = verify(1, 0)
        self.assertEqual(upload(1).status_code, 302)
        verify(1, 0)
        for _ in range(2):
            response = self.post(f"/pendente-vinculo/{item}/vincular", produto_id=pid, csrf_token=token)
            self.assertEqual(response.status_code, 302)
            verify(1, 1)
        self.assertEqual(upload(2).status_code, 200)
        verify(2, 2)
        self.assertEqual(upload(2).status_code, 302)
        verify(2, 2)

    def test_hash_generator(self):
        import gerar_hash
        from werkzeug.security import check_password_hash
        secret = secrets.token_urlsafe(32)
        with patch("gerar_hash.sys.stdin.isatty", return_value=True), \
                patch("gerar_hash.sys.stdout.isatty", return_value=True), \
                patch("gerar_hash.getpass", side_effect=[secret, secret]), \
                patch("builtins.print") as output:
            gerar_hash.main()
        encoded = output.call_args.args[0]
        self.assertNotIn(secret, encoded)
        self.assertTrue(check_password_hash(encoded, secret))

    def test_file_limits(self):
        self.login()
        token = csrf(self.get("/"))
        with patch("app.get_conn", side_effect=AssertionError):
            for route, size in (("/importar-xml-nfe", 2), ("/importar-vendas", 8)):
                response = self.post(route, csrf_token=token,
                                     arquivo=(BytesIO(b"x" * (size * 1024 * 1024 + 1)), "teste"))
                self.assertEqual(response.status_code, 413)
                response.request.input_stream.close()
                response.close()
            response = self.post("/importar-xml-nfe", csrf_token=token,
                                 arquivo=(BytesIO(b"<!DOCTYPE NFe><NFe/>"), "teste.xml"))
            self.assertEqual(response.status_code, 302)
