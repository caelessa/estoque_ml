# Controle de Estoque Mercado Livre — Gutos Car

Primeira versão do sistema separado para controlar estoque operacional do Mercado Livre.

## Funções

- Cadastro manual de produtos reais do estoque ML.
- Cadastro/importação de anúncios do Mercado Livre.
- Composição de anúncio/kit: um anúncio pode baixar um ou mais produtos reais.
- Importação de relatório de vendas do Mercado Livre.
- Baixa automática de estoque para vendas que **não** são Full.
- Vendas com `Forma de entrega = Mercado Envios Full` são registradas, mas **não baixam estoque**, pois a baixa deve ocorrer quando a mercadoria é enviada ao Full.
- Histórico de movimentações.
- Backup Excel das principais tabelas.

## Configurar o Render para a v1.1

Crie um Web Service Linux com HTTPS. Mantenha o deploy automático desativado durante a revisão.
Use uma instância e configure estes valores no painel de ambiente do Render, fora do Git.

| Variável obrigatória | Valor |
| --- | --- |
| `DATABASE_URL` | URI PostgreSQL do Neon com usuário, banco e host explícitos. Use a URL fornecida pelo Neon com `sslmode=require` ou, de preferência, `verify-full` com CA confiável. Preserve `channel_binding=require` quando fornecido. Codifique caracteres especiais da senha na URI. |
| `SECRET_KEY` | Segredo aleatório exclusivo e estável entre workers, com pelo menos 32 caracteres. Gere com `python -c "import secrets; print(secrets.token_urlsafe(48))"`. A troca invalida as sessões. |
| `AUTH_USERNAME` | Identificador da única conta administrativa da Gutos Car. |
| `AUTH_PASSWORD_HASH` | Hash scrypt completo, incluindo os sinais de dólar. Cole o resultado do comando abaixo diretamente no painel, sem aspas. |

Depois de instalar as dependências, gere o hash em um terminal privado. Use uma senha única e longa de um gerenciador de senhas. Guarde a senha apenas no gerenciador.

```bash
python -c 'from getpass import getpass; from werkzeug.security import generate_password_hash; print(generate_password_hash(getpass(), method="scrypt:32768:8:1", salt_length=16))'
```

- **Build** — `pip install -r requirements.txt`
- **Start** — `gunicorn --no-control-socket app:app`. O Gunicorn usa a porta de `PORT` fornecida pelo Render. Não habilite debug.
- **Health check** — `/sobre` verifica o processo web sem consultar o banco. Após a publicação autorizada, valide também o login e o painel com HTTPS.
- **Mercado Livre Developers** — use a URL pública HTTPS terminada em `/sobre`. A v1.1 não usa OAuth ou credenciais do Mercado Livre.

### Banco e operação

A aplicação não executa DDL ao iniciar. Para uma base existente, confirme que o esquema da versão anterior está completo e mantenha um backup nativo do PostgreSQL. Não execute inicialização automática no Render. Somente para provisionar uma base nova e vazia, execute uma vez `flask --app app init-db`. O comando contém o DDL legado. A aplicação abre conexões por operação, sem conexão global herdada pelos workers. Use uma função de banco dedicada, com acesso às tabelas e sequências necessárias. O recurso administrativo Limpar base continua exigindo confirmação e privilégios específicos, inclusive TRUNCATE para limpeza operacional.

As sessões assinadas duram até oito horas. Sair limpa o cookie do navegador. Para revogar cópias de cookies, troque SECRET_KEY ou o hash e reinicie todos os workers. O limite global da conta é de cinco envios de login com CSRF válido em cinco minutos, incluindo acertos. O arquivo em `instance/` exige escrita e é compartilhado pelos workers da mesma instância. Um volume alto pode bloquear temporariamente o acesso. O estado é local e pode se perder em uma substituição da instância. Antes de escalar horizontalmente, use um limitador compartilhado e proteção na borda.

O limite por requisição é de 32 MiB. Importe apenas arquivos confiáveis. Valide memória e timeout com relatórios representativos antes de publicar. O Excel é uma exportação para conferência e está sujeito aos limites do formato. Mantenha backups nativos separados.

### Desenvolvimento e testes locais

Use Python conforme `.python-version`, um ambiente virtual e `pip install -r requirements.txt`. Para desenvolvimento defina as quatro variáveis acima no shell. Para socket Unix local use `postgresql://USUARIO@/postgres?host=/caminho/do/socket&sslmode=disable`. Use HTTPS local para o cookie Secure, por exemplo `flask --app app run --cert cert.pem --key key.pem` com certificado local confiável.

Para os testes use um cluster PostgreSQL **local e descartável**, com autenticação peer, porta 5432, banco postgres e permissão de criar schemas. Informe o diretório do socket. A suíte gera credenciais temporárias, ignora a URL de produção e cria um schema aleatório por execução. Os schemas ficam no cluster para inspeção.

```bash
TEST_PG_SOCKET=/caminho/do/socket python -m unittest -v
```

## Modelo da planilha de produtos/anúncios

Baixe pelo menu **Importar produtos > Baixar modelo Excel**.

Colunas principais:

```text
CODIGO_PRODUTO
CODIGOS_ALTERNATIVOS
SKU_PRODUTO
DESCRICAO_PRODUTO
QUANTIDADE_ESTOQUE
ESTOQUE_MINIMO
LOCALIZACAO
CUSTO_PRODUTO
OBSERVACOES
CODIGO_ANUNCIO_ML
SKU_ANUNCIO
TITULO_ANUNCIO
FORMA_ENTREGA
STATUS_ANUNCIO
QTD_POR_VENDA
```

Para kit, coloque uma linha por componente com o mesmo `CODIGO_ANUNCIO_ML` e a quantidade do componente em `QTD_POR_VENDA`.

Exemplo:

```text
MLB123 | AMORT-GOL | QTD_POR_VENDA 2
MLB123 | KIT-COXIM-GOL | QTD_POR_VENDA 2
```

Quando vender 1 unidade do anúncio MLB123, o sistema baixa 2 amortecedores e 2 kits de coxim.
