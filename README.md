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
- **Start** — `gunicorn --no-control-socket --workers 1 --worker-class sync --timeout 90 --max-requests 300 --max-requests-jitter 30 app:app`. O Gunicorn usa a porta de `PORT` fornecida pelo Render. Não habilite debug.
- **Health check** — `/sobre` verifica o processo web sem consultar o banco. Após a publicação autorizada, valide também o login e o painel com HTTPS.
- **Mercado Livre Developers** — use a URL pública HTTPS terminada em `/sobre`. A v1.1 não usa OAuth ou credenciais do Mercado Livre.

### Banco e operação

A aplicação não executa DDL ao iniciar. Para uma base existente, confirme que o esquema da versão anterior está completo e mantenha um backup nativo do PostgreSQL. Não execute inicialização automática no Render. Somente para provisionar uma base nova e vazia, execute uma vez `flask --app app init-db`. O comando contém o DDL legado. A aplicação abre conexões por operação, sem conexão global herdada pelos workers. Use uma função de banco dedicada, com acesso às tabelas e sequências necessárias.

### Gerar a senha administrativa no Windows

Use o PowerShell em um computador de confiança, com Python 3.11 instalado. Abra a pasta do repositório na versão revisada e execute os comandos abaixo. Não é necessário alterar a política de execução do Windows.

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe .\gerar_hash.py
```

Digite e confirme uma senha exclusiva de pelo menos 16 caracteres, de preferência gerada por um gerenciador. Nada aparece durante a digitação. O utilitário funciona sem banco e sem as variáveis do Render. Copie **a linha inteira** iniciada por `scrypt:32768:8:1$` para `AUTH_PASSWORD_HASH` no painel, preservando os dois sinais de dólar. Não digite a senha na linha de comando, não redirecione a saída e não envie senha ou hash pelo chat. Limpe a área de transferência e feche o terminal ao terminar.

### Conferência do Neon antes de publicar

Use [conferencia_neon.sql](conferencia_neon.sql) no editor SQL com a mesma role, banco e esquema da aplicação. Contém somente consultas de metadados. Execute cada instrução separadamente se o editor exibir apenas o último resultado.

1. Confira banco, esquema atual, usuário e versão. O esquema atual deve conter as nove tabelas.
2. A comparação com o DDL do commit `3fe0b08` deve retornar **zero linhas**. Compara 126 itens entre colunas, tipos, nulabilidade, presença de default, chaves primárias, unicidade e chaves estrangeiras validadas. Não compara valores de defaults, dados, políticas RLS, gatilhos ou índices de desempenho. Diferenças na representação de constraints entre versões podem exigir revisão manual.
3. Confira as nove linhas de privilégios. Verifique leitura, inserção, atualização e uso das sequências conforme a operação. A remoção de componentes requer DELETE em composicao_anuncio. Use uma role web sem propriedade das tabelas, sem DDL e sem TRUNCATE. Se houver divergências, interrompa a publicação para avaliação. Não execute init-db na base existente.

### Limpeza e acesso administrativo

A rota de limpeza e seu menu ficam desabilitados por padrão, inclusive para anúncios. **Deixe ENABLE_DATABASE_CLEANUP ausente no Render.** Somente o valor exato `1` habilita esse recurso para manutenção em ambiente descartável. A confirmação e um escopo explícito são obrigatórios.

As sessões assinadas duram até oito horas. Sair limpa o cookie de sessão. Para revogar cópias, troque SECRET_KEY ou o hash e reinicie o serviço. Cinco tentativas em cinco minutos esgotam a janela de uma origem (IPv4 ou rede IPv6 /64). O sucesso libera a janela. Um navegador que já entrou recebe um identificador assinado por 30 dias, mantido após logout para ter uma janela própria mesmo em rede compartilhada. Esse cookie não concede acesso. Limpe os dados do site para esquecer o dispositivo.

Por padrão, cabeçalhos de encaminhamento são ignorados. Só configure `TRUST_LAST_PROXY=1` se confirmar que toda conexão passa pelo proxy confiável e que ele substitui ou acrescenta o IP real do cliente na última posição de X-Forwarded-For. Verifique com duas redes distintas. Se o endereço visto for o do proxy, novos navegadores podem compartilhar uma janela. Não confie em cabeçalhos enviados diretamente pelo cliente. Adote limitação na borda contra tráfego distribuído.

O diretório privado `instance/` precisa de escrita. O estado local, limitado a 4096 origens identificadas por HMAC, é compartilhado entre workers da mesma instância e pode ser perdido na substituição da máquina. Antes de escalar para mais instâncias, adote armazenamento compartilhado.

### Render gratuito com 512 MB

Mantenha o Start Command igual ao Procfile. Um worker síncrono evita duplicar Pandas e processa uma requisição por vez. O timeout de 90 s encerra workers travados. A reciclagem após 300 a 330 requisições reduz o acúmulo de memória. Importações demoradas podem atrasar outras páginas e verificações de saúde. Se ocorrer timeout, confira os registros antes de reenviar. A latência até o Neon aumenta o custo das consultas por linha.

Limites por requisição de 8 MiB incluindo formulário, por XML de 2 MiB e por XLSX de 32 MiB descompactados e 1000 entradas. XLS legado usa xlrd. Prefira XLSX, importe somente arquivos confiáveis e divida relatórios grandes. Esses limites não garantem um teto para o consumo do Pandas. O backup usa cursor de 256 linhas e arquivos temporários no disco local. Mantenha espaço livre e backups nativos separados.

Na medição local com PostgreSQL 17.12, 20 mil produtos e importação de 2 mil vendas Full sintéticas, o pico amostrado da soma de RSS do processo principal e do worker foi de aproximadamente 132 MiB. A importação levou 0,37 s e o backup 0,91 s. O ensaio foi sequencial, sem impor cota de 512 MB. Não inclui o banco, o cache de arquivos ou a latência de rede. Valide lotes representativos e monitore a memória no serviço antes de ampliar o volume.

### Desenvolvimento e testes locais

Use Python conforme `.python-version`, um ambiente virtual e `pip install -r requirements.txt`. Para desenvolvimento defina as quatro variáveis acima no shell. Para socket Unix local use `postgresql://USUARIO@/postgres?host=/caminho/do/socket&sslmode=disable`. Use HTTPS local para o cookie Secure, por exemplo `flask --app app run --cert cert.pem --key key.pem` com certificado local confiável.

Para os testes use um cluster PostgreSQL **local e descartável**, com autenticação peer, porta 5432, banco postgres e permissão de criar schemas. Informe o diretório do socket. A suíte gera credenciais temporárias, ignora a URL de produção e cria um schema aleatório por teste. Os schemas ficam no cluster para inspeção.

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
