# Integração Mercado Livre — etapa inicial (homologação)

Esta versão mantém o esquema e rotas operacionais existentes. Não deleta, recadastra ou movimenta estoques durante consultas API. A única tabela nova é `ml_oauth_connection`, criada quando a integração configurada é acessada. Não inclui tokens no backup Excel existente.

## Antes de mesclar ou implantar

- Confirmar que DATABASE_URL continua apontando para estoque_v2 (produção correta).
- Fazer backup da base atual e testar em uma branch Neon separada antes do deploy.
- No Render, cadastrar segredos **antes** de implantar, com opção de salvar sem deploy (se disponível). Não publicar nenhum segredo no GitHub.
- `SECRET_KEY`: valor aleatório, mínimo 32 caracteres; manter estável.
- `APP_ADMIN_PASSWORD`: senha forte exclusiva, mínimo 16 caracteres. É o login da equipe nesta versão; não compartilhar via chat.
- `ML_TOKEN_KEY`: valor aleatório independente, mínimo 32 caracteres, manter estável e guardar de forma segura. Troca da chave impede leitura dos tokens salvos.
- `ML_CLIENT_ID`: Client ID do aplicativo Mercado Livre aprovado.
- `ML_CLIENT_SECRET`: Secret Key do DevCenter.
- `ML_REDIRECT_URI`: https://estoque-ml-wev3.onrender.com/ml/callback
- `APP_PUBLIC_URL` (opcional): https://estoque-ml-wev3.onrender.com (sem barra final).
- `ML_EXPECTED_SELLER_ID` (opcional): ID numérico do vendedor, não o Client ID; recomendável para impedir vinculação de conta diferente.
- Atualizar o Start Command **antes de ativar OAuth**, preservando outras opções: 
  `gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --timeout 300 --access-logfile - --error-logfile - --access-logformat '%(h)s %(m)s %(U)s %(s)s %(L)s'`
  Esse formato não inclui a query string que contém o código OAuth. Evitar também logs de query no proxy e monitoramento. 
- Configurar Health Check Path opcional: /ml/health (não consulta o banco).

A autenticação bloqueia o painel inteiro se a senha ou SECRET_KEY estiverem ausentes. Cookies seguros exigem HTTPS. O login é compartilhado nesta fase, limitado a 12 tentativas por minuto por processo (não uma solução multiusuário). Não há troca de senha pela interface. Formulários existentes são protegidos pela exigência de origem exata; os novos também validam CSRF. Depois de cadastrar as variáveis, testar todos os fluxos legados e login.

## Homologação

1. Em navegador anônimo, confirmar que painel, backup e rotas operacionais exigem login.
2. Entrar com a senha, verificar 12 produtos e 529 anúncios (ou os números atuais da base) e testar funções existentes.
3. Após aprovação do aplicativo, abrir Integração ML > Conectar. Autorização OAuth com PKCE S256 e state de uso único, tokens criptografados no banco e renovação serializada quando necessário.
4. Comparar anúncios e vendas com relatórios oficiais. A leitura paginada não grava as tabelas operacionais; o indicador de duplicidade é apenas possível correspondência por ID do pedido/pacote e anúncio. Logística desconhecida nunca é inferida como não Full.
5. Não ativar notificações ou baixas automáticas até validar pedidos agrupados, variações/SKU, quantidades, cancelamentos/devoluções, estoque disponível e idempotência entre Excel e API. Ainda não existe processamento automático da integração.
6. Verificar o formato de resposta dos endpoints com a conta real após aprovação. Autorização e APIs reais ainda não foram testadas no desenvolvimento.

Referências: https://developers.mercadolivre.com.br/pt_br/autenticacao-e-autorizacao e https://developers.mercadolivre.com.br/pt_br/gerenciamento-de-vendas e https://developers.mercadolivre.com.br/pt_br/itens-e-buscas.
