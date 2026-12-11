# Teste com os R1s

Esta versão acrescenta o painel `/gestao/`, a solicitação de primeiro acesso em `/primeiro-acesso/` e a gravação conferida de estágios e plantões sem a restrição da semana 23–29/11/2026.

## Aplicar na Oracle

A migração **0023** cria solicitações de acesso e histórico de suporte. A **0024** permite vincular a prévia de gravação a uma divisão aceita. Preserve o volume do banco e os arquivos OAuth/Drive já instalados.

```bash
cd /opt/escala-app &&
git pull --ff-only origin codex/escala-inicial &&
bash scripts/oracle-compose.sh build &&
bash scripts/oracle-compose.sh stop web sync &&
bash scripts/oracle-compose.sh run --rm web python manage.py migrate --noinput &&
bash scripts/oracle-compose.sh up -d
```

Se a migração falhar, corrija o erro antes de reiniciar os serviços. O wrapper mantém os complementos de credenciais existentes. Atualize a página para carregar os arquivos estáticos novos.

## Primeiro acesso

1. Confira em **Contas e acessos** que os e-mails dos R1s já foram associados aos residentes importados. Não é preciso recriar as contas sem senha.
2. Compartilhe `https://escala.164.152.245.74.sslip.io/primeiro-acesso/`. Esse endereço também está disponível na tela de login.
3. O residente informa seu e-mail cadastrado e escolhe a senha. Ele ainda não consegue entrar.
4. Abra **Painel de acompanhamento**, no filtro R1. Confirme com o residente, por contato já conhecido, que ele fez o pedido. Marque a confirmação, registre como conferiu e aprove.
5. Após a aprovação, o residente entra com o mesmo e-mail e a senha que escolheu. Não há envio automático de e-mail.

Pedidos expiram em 72 horas; recuse um pedido vencido para permitir nova solicitação. Um pedido repetido não substitui a primeira senha escolhida enquanto estiver pendente. Contas já com senha não são redefinidas por esse formulário. Endereços desconhecidos recebem uma resposta genérica e precisam ser conferidos em Contas e acessos.

O administrador não vê a senha escolhida. A aprovação copia o hash para a conta e apaga-o da solicitação. As ações ficam no histórico. A checagem de identidade é manual; informar o e-mail no formulário não comprova sua posse.

## Acompanhamento e suporte

O painel abre em R1 e reúne contas sem primeiro acesso, último login, solicitações há mais de 24 horas, histórico de decisões, atividades com divergência, falhas de fontes, gravações a conferir e motivos das leituras Google. Os grupos são inferidos dos plantões importados, priorizando o registro atual; perfis sem grupo aparecem em **Todos**. O filtro não bloqueia automaticamente residentes de outros anos. Para começar apenas com R1s, compartilhe o endereço e aprove os pedidos desse grupo.

O suporte permite cancelar somente solicitações ainda pendentes, suspender/reativar acessos individuais e reabrir o primeiro acesso, sempre com motivo registrado. Decisões aceitas não são desfeitas por esses botões. A suspensão também impede aceitar uma oferta pendente feita pela conta suspensa.

**Reabrir primeiro acesso** exige confirmação de identidade, invalida a senha e as sessões atuais, recusa pedidos antigos pendentes e revoga a assinatura do calendário. O residente faz uma nova solicitação; depois de aprovado, pode gerar outra assinatura no Google Calendário.

## Gravar no Google

Em **Planilhas e fontes → Gravar trocas no Google**, a conexão OAuth existente pode ser usada. Se a gravação já estava habilitada, a ampliação passa a valer após a atualização. Caso esteja desativada, habilite a gravação nas fontes importadas. O seletor serve para escolher qual fonte conferir; não limita a autorização a uma única semana.

São aceitos estágios futuros, cinderelas, noturnos/24h e diurnos/fins de semana. O administrador prepara a prévia e confirma cada envio; o aceite dos residentes atualiza o aplicativo e não envia uma gravação automática. A conta Google precisa conseguir ler e editar cada arquivo.

As duas partes precisam estar **no mesmo arquivo Google**. Abas de meses diferentes no mesmo arquivo são permitidas e enviadas em um único lote. Uma troca entre arquivos distintos fica no aplicativo e exige conferência separada; esta versão não faz gravação parcial entre arquivos. Divisões aceitas de uma mesma fonte semanal aparecem em **Painel de acompanhamento → Prévias pendentes**, inclusive quando o aceite antecede a atualização. A prévia indica em cada linha quem permanece em azul e qual célula de nome será limpa. A confirmação preserva a fórmula do nome mantido e remove o conteúdo da célula indicada para limpeza. Atividades envolvidas em mais de uma troca aceita continuam exigindo conciliação.

R1 negocia com R1 e R2/R3 negociam entre si, inclusive em trocas entre tipos diferentes de plantão. Nomes gravados usam azul **#0000ff**. A prévia mostra abas, células e nomes, e informa que eventuais fórmulas nessas células serão substituídas por nomes fixos, preservando os demais formatos. A confirmação relê a origem; se houver divergência, não completa apenas parte da troca. As cores de atividades e a ordenação cronológica dos calendários foram mantidas.

**Conferir trocas agora** também reconhece reversões completas de plantões mensais. Uma exportação atrasada não deve reaplicar a troca desfeita; mudanças parciais continuam sinalizadas para conferência.

## Avisos

Substituições são apresentadas como **Trocado X por Y**, inclusive em avisos antigos cujo conteúdo permite essa comparação. Uma atividade que apenas entrou na escala é descrita como **Você passou a cumprir**; uma que apenas saiu, como **Você não está mais escalado**. Mudanças de observação exibem o texto anterior e o novo, sem inventar uma troca aceita.

## Validação local

**508 testes passaram**, incluindo autorização/CSRF, cadastro com senha aguardando aprovação, recusa, expiração, preservação de senhas existentes, suspensão e recuperação auditadas, todos os tipos de plantão, duas abas no mesmo lote, azul #0000ff, mudanças após a prévia e reversões com exportação atrasada. Chromium validou solicitação → aprovação R1 → login e a gravação mensal simulada, em desktop e celular. Não foram feitas gravações Google reais nem implantação na Oracle durante esses testes.

### Divisões com setas no Espelho Semanal

A migração 0025 permite que cada lado da divisão inclua a atividade seguinte indicada na observação. O sistema procura uma correspondência de setor e horário para a mesma dupla, data e aba. A proposta mostra os horários dos dois residentes antes do aceite. O administrador confere todas as linhas da divisão na prévia.

Para completar uma divisão que a dupla já aceitou, um dos residentes abre **Solicitações → Histórico → Propor complemento da divisão** e confere os horários indicados. O colega aceita em **Recebidas**. O complemento aparece em **Prévias pendentes** para o administrador gravar as células adicionais.
