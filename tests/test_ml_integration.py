import os
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from datetime import datetime, timezone

os.environ.update({
    "SECRET_KEY": "z"*48,
    "APP_ADMIN_PASSWORD": "test-only-unique-password",
    "ML_TOKEN_KEY": "k"*48,
    "ML_CLIENT_ID": "123456",
    "ML_CLIENT_SECRET": "test-only",
    "ML_REDIRECT_URI": "https://estoque-ml-wev3.onrender.com/ml/callback",
})
os.environ.pop("DATABASE_URL", None)  # nunca usar a base real em testes
import app as application
import ml_integration as ml

ORIGIN = ml.DEFAULT_ORIGIN

class TestIntegration(unittest.TestCase):
    def setUp(self):
        self.client = application.app.test_client()
        ml._attempts.clear()

    def get(self, path):
        return self.client.get(path, base_url=ORIGIN)

    def post(self, path, data, origin=ORIGIN):
        return self.client.post(path, base_url=ORIGIN, data=data, headers={"Origin": origin})

    def login(self):
        self.get("/ml/login")
        with self.client.session_transaction(base_url=ORIGIN) as session:
            token = session["csrf"]
        response = self.post("/ml/login", {"csrf": token, "password": "test-only-unique-password"})
        self.assertEqual(response.status_code, 302)

    def csrf(self):
        self.get("/ml/login")
        with self.client.session_transaction(base_url=ORIGIN) as session:
            return session["csrf"]

    def test_protect_all_existing_routes(self):
        for path in ["/", "/backup", "/anuncios", "/limpar-base", "/importar-vendas", "/ml/vendas"]:
            self.assertEqual(self.get(path).status_code, 302)
        self.assertEqual(self.get("/ml/health").status_code, 200)
        self.assertEqual(self.client.head("/", base_url=ORIGIN).status_code, 200)

    def test_login_wrong_password_and_origin(self):
        token = self.csrf()
        self.assertEqual(self.post("/ml/login", {"csrf": token, "password": "no"}).status_code, 401)
        self.assertEqual(self.post("/ml/login", {"csrf": token, "password": "no"}, "https://other.example").status_code, 403)
        self.assertEqual(self.post("/ml/login", {"csrf": "wrong", "password": "no"}).status_code, 403)

    def test_pkce_and_state(self):
        self.login()
        token = self.csrf()
        response = self.post("/ml/conectar", {"csrf": token})
        query = parse_qs(urlsplit(response.location).query)
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(query["redirect_uri"], [ml._cfg["redirect_uri"]])
        self.assertNotIn("code_verifier", query)
        with patch.object(ml, "_exchange") as exchange:
            self.assertEqual(self.get("/ml/callback?state=wrong&code=abc").status_code, 302)
            self.assertEqual(self.get("/ml/callback?state="+query["state"][0]+"&code=abc").status_code, 302)
            exchange.assert_not_called()

    def test_cipher(self):
        encrypted = ml._encrypt("token-example")
        self.assertNotIn("token-example", encrypted)
        self.assertEqual(ml._decrypt(encrypted), "token-example")
        with self.assertRaises(ml.MLFailure):
            ml._decrypt("invalid")

    def test_logistics_unknown(self):
        self.assertEqual(ml.classify_shipping({"logistic_type":"fulfillment"}), "Full")
        self.assertEqual(ml.classify_shipping({"logistic_type":"cross_docking"}), "Não Full")
        self.assertEqual(ml.classify_shipping({"logistic_type":"new_value"}), "Indeterminado")
        self.assertEqual(ml.classify_shipping({}), "Indeterminado")

    def test_listing_page(self):
        self.login()
        raw={"results":["MLB1","MLB2"], "paging":{"total":2}}
        bulk=[{"id":"MLB1","status_code":200,"body":{"title":"Teste", "status":"active"}}]
        with patch.object(ml,"_valid_token",return_value=("123","fake")), patch.object(ml,"_http",side_effect=[raw,bulk]), patch.object(ml,"_local_items",return_value={"MLB1":{"titulo":"Teste","componentes":2,"ativo":True}}):
            r=self.get("/ml/anuncios")
        self.assertEqual(r.status_code,200)
        self.assertIn("Não cadastrado".encode(),r.data)
        self.assertIn(b"MLB1",r.data)

    def test_order_preview_blocks_unknown(self):
        self.login()
        raw={"results":[{"id":1,"status":"paid","shipping":{"id":8},"order_items":[{"item":{"id":"MLB1","title":"Teste"},"quantity":2}]}],"paging":{"total":1}}
        with patch.object(ml,"_valid_token",return_value=("123","fake")), patch.object(ml,"_http",side_effect=[raw,{"logistic_type":"unknown"}]),patch.object(ml,"_local_items",return_value={"MLB1":{"componentes":2,"ativo":True}}),patch.object(ml,"_existing_orders",return_value=set()):
            r=self.get("/ml/vendas")
        self.assertEqual(r.status_code,200)
        self.assertIn("Logística não confirmada".encode(), r.data)
        self.assertNotIn("Candidato à conferência".encode(),r.data)
    
    def test_panel_without_connection(self):
        self.login()
        with patch.object(ml,"_snapshot",return_value=None):
            self.assertEqual(self.get("/ml/").status_code,200)
        self.assertEqual(self.post("/ml/sair", {"csrf":self.csrf()}).status_code,302)
        self.assertEqual(self.get("/backup").status_code,302)

if __name__ == "__main__":
    unittest.main()
