# Automação de candidaturas: especificação

Estado: fases 0 a 3 prontas; fases 4 e 5 (candidatura assistida no LinkedIn e na Gupy) em desenvolvimento: os testes reais não funcionaram e elas precisam de melhorias (§10) · Fontes: LinkedIn, Indeed, Glassdoor e Gupy · Pacote: `jobhunt`, neste repositório

## 1. Veredito

O projeto é viável se for um **copiloto de candidaturas**. Como robô que se candidata sozinho e em massa, não é recomendável. As etapas têm níveis de risco bem diferentes:

| Etapa | Viabilidade | Complexidade | Risco principal |
| --- | --- | --- | --- |
| Buscar vagas | Alta | Média | Fontes não oficiais (JobSpy, API da Gupy) quebram quando os sites mudam; os termos dos sites proíbem scraping |
| Ler requisitos e benefícios | Alta | Baixa | Nenhum relevante |
| Estimar compatibilidade | Alta | Baixa | Score "no chute" se ficar só a cargo do modelo (ver §5.3) |
| Estimar salário | Média | Média | Poucos dados públicos confiáveis no Brasil; o Glassdoor ajuda |
| Gerar currículo sob medida | Alta | Baixa | Alucinação de experiências (resolvido por design, §5.6) |
| Acessar o site e preencher | Média | Alta | Layout muda, captcha, perguntas imprevistas |
| Submeter | Média | Alta | **LinkedIn proíbe automação e restringe contas**; na Gupy, os testes precisam ser feitos por você |

Cerca de 80% do valor está nas cinco primeiras linhas, que são baratas e estáveis. As duas últimas concentram quase todo o risco e a manutenção. Por isso a proposta é: **o sistema prepara tudo e preenche o formulário, e você revisa e clica em enviar.** O envio automático existe como opção, desligado por padrão (§5.7).

Custo estimado do modelo: **US$ 2–15/mês** para triar ~100 vagas/dia e gerar ~10 currículos/dia (§6.2).

## 2. Princípios

1. **Modelo só onde código não resolve.** Filtros, deduplicação, cálculo de score, salário e montagem do currículo são determinísticos. O modelo extrai informação de texto livre, escolhe o que destacar e responde perguntas novas.
2. **Uma fonte da verdade.** Um currículo mestre (YAML do resume-builder) com tudo o que você já fez. Todo currículo enviado é um recorte dele, e o modelo não escreve fatos novos.
3. **Você aprova antes de enviar.** O sistema para na tela de revisão.
4. **Sem infraestrutura nova.** Python, SQLite (um arquivo), Playwright e a CLI. Sem servidor, fila, banco vetorial ou framework de agentes.
5. **Tudo idempotente e auditável.** Cada vaga tem um status no banco, cada chamada ao modelo registra tokens e custo, e cada candidatura guarda o PDF, as respostas e um screenshot.
6. **Código aberto e simples.** Código, chaves de YAML e banco em inglês; mensagens e documentação em português. Validação estrita da entrada, funções puras testáveis sem rede, CI com lint e testes (convenções em [`CLAUDE.md`](../CLAUDE.md)).

## 3. Fluxo

```
          ┌──────── data/profile.yaml + data/master.yaml (você edita) ────────┐
          │                                                                   │
 search ──► filter ──► analyze ──► salary ──► review ──► tailor ──────► apply
 (JobSpy,   (regras)    (modelo)    (código)   (você)     (modelo +      (Playwright,
  Gupy)                                                    resume-        para antes
                                                           builder)       de enviar)
          └─────────────────────── data/jobhunt.db (SQLite) ──────────────────┘
```

Cada seta é um subcomando de `jobhunt` que lê as vagas de um status e as move para o seguinte:

`new → discarded | filtered → analyzed → approved | rejected → tailored → filled → submitted | failed`

`search → filter → analyze` pode rodar todo dia por cron (ou Agendador de Tarefas no Windows). De `review` em diante, a execução é sua, na sua máquina.

## 4. Dados

Tudo fica em `data/`, fora do Git. `jobhunt init` cria a pasta, e `jobhunt check` valida o conteúdo.

### 4.1 Currículo mestre e perfil

**`data/master.yaml`** é um YAML comum do resume-builder, só que com **todas** as experiências, projetos e bullets, inclusive os que não cabem numa página. Você já conhece o formato, e o `resume-builder build` continua funcionando com ele.

**Um mestre por idioma.** A busca cobre a América Latina, com vagas em português e em inglês. Para a validação de fatos continuar forte (§5.6), o tailor não traduz: cada idioma tem o seu mestre, e `resume` no perfil aceita uma lista (`resume: [master.yaml, master.en.yaml]`). O idioma de cada mestre vem do `meta.lang` do próprio arquivo, e dois mestres com o mesmo idioma são erro. O idioma da vaga é detectado em código, contando palavras comuns de português, inglês e espanhol (`--lang` força um idioma). Vaga num idioma sem mestre para antes de chamar o modelo, com uma mensagem que diz o que criar; uma vaga em espanhol, por exemplo, pede um mestre `es` ou `--lang en`. Os dois mestres têm os mesmos itens, na mesma ordem, e os mesmos números em cada bullet, o que dá para conferir por código.

Para o modelo apontar itens sem copiar texto, o código numera o currículo no momento de cada chamada: `s0.e1.b2` é o terceiro bullet do segundo item da primeira seção, e `s2.k0` é a primeira linha de uma seção de competências. Você não mantém IDs nem tags à mão. Se o currículo mudar, as análises antigas são invalidadas pelo hash (§6.3).

**`data/profile.yaml`** guarda o resto: termos de busca, filtros, anos por competência e respostas reutilizáveis. O modelo comentado está em [`src/jobhunt/templates/profile.yaml`](../src/jobhunt/templates/profile.yaml):

```yaml
resume: master.yaml        # ou uma lista, um mestre por idioma
search:
  terms: [desenvolvedor back-end java, engenheiro de software]
  location: São Paulo, SP     # só no LinkedIn; uma região como "Latin America" funciona lá
  countries: [brazil]        # Indeed e Glassdoor buscam um país por vez
  sites: [linkedin, indeed, glassdoor, gupy]
  hours_old: 72
  results_per_term: 30
filters:
  seniority: [mid, senior]
  work_model: [remote, hybrid]
  min_salary: 12000        # CLT, mensal, bruto
  pj_factor: 1.4
  exclude_terms: [estágio, php]
  locations: [Campinas, São Paulo]   # vaga sem trabalho remoto só passa se for aqui
skills:
  - { name: Java, years: 6, aliases: [Java 17, JVM] }
answers:
  - { question: Qual a sua disponibilidade para início?, answer: 30 dias }
models:
  analyze: { model: claude-haiku-5-5, effort: low }
  tailor: { model: claude-sonnet-5-5, effort: medium }
  daily_budget_usd: 1.0
```

### 4.2 Banco (`data/jobhunt.db`)

SQLite com `sqlite3` da biblioteca padrão. As tabelas entram por migrações (`jobhunt/db.py`, versão em `PRAGMA user_version`), conforme cada etapa for implementada:

| Tabela | Colunas principais | Estado |
| --- | --- | --- |
| `jobs` | `site`, `external_id`, `url`, `title`, `company`, `location`, `description`, `dedup_key`, `status`, `found_at` | criada |
| `jobs` (novas colunas) | `salary_min/max`, `salary_currency`, `salary_interval`, `salary_source`, `is_remote`, `job_type`, `posted_at`, `filter_reason` | criadas (migração 3), com `search` e `filter` |
| `jobs` (novas colunas) | `analysis` (JSON), `score`, `analysis_key`, `analyzed_at` | criadas (migração 4), com `analyze` |
| `batches` | `batch_id`, `step`, `items` (JSON: pedido → vaga, chave, idioma), `created_at`, `collected_at` | criada (migração 4): lote enviado e ainda não coletado |
| `applications` | `job_id`, `resume_path`, `pdf_path`, `pitch_path`, `answers` (JSON), `screenshot_path`, `status` (tailored · filled · submitted · failed), `submitted_at` | criada (migração 6), com `tailor --job` e `apply` |
| `answers` | `question_key`, `question`, `answer`, `origin` (model · you), `reviewed` | criada (migração 6), com `apply`; as respostas do perfil ficam no perfil |
| `model_usage` | `step`, `model`, `input_tokens`, `cache_read_tokens`, `cache_write_tokens`, `output_tokens`, `cost_usd`, `at` | criada (migração 2) |

Os caminhos em `applications` são gravados com `/`, que funciona em qualquer sistema. A migração 7 corrige os que foram gravados com `\` no Windows, para o banco continuar valendo depois de a pasta ir para o Linux ou o macOS.

`UNIQUE(site, external_id)` impede repetir a mesma vaga do mesmo site. `dedup_key` (empresa + título + local, sem acentos nem pontuação) permite ao `filter` marcar a mesma vaga publicada em dois sites.

## 5. Etapas

### 5.1 Buscar

Cada fonte é um módulo em `jobhunt/sources/` com uma única função, `search(profile) -> list[Posting]`. Nenhum outro módulo conhece JobSpy ou Gupy.

**LinkedIn, Indeed e Glassdoor: [JobSpy](https://pypi.org/project/python-jobspy/).** Uma chamada de `scrape_jobs()` busca nos três sites, sem login, e devolve uma tabela com título, empresa, local, URL, descrição, faixa salarial (`min_amount`, `max_amount`, `interval`, `salary_source`) e, no Glassdoor, nota e porte da empresa. A versão 1.5 cobre o Brasil no Indeed e no Glassdoor (`country_indeed="brazil"` usa o glassdoor.com.br). Pontos de atenção:

- No LinkedIn, a descrição só vem com `fetch_description=True`, que faz uma requisição a mais por vaga. Mantenha `results_per_term` baixo.
- LinkedIn e Indeed aceitam só um filtro "especial" por busca: `hours_old` **ou** `easy_apply` (só candidatura simplificada) **ou** tipo de vaga e remoto.
- O LinkedIn costuma limitar por volta da 10ª página de resultados. Em uso pessoal, isso não chega a ser um problema.
- É uma biblioteca não oficial e quebra quando os sites mudam: fixe a versão no `pyproject.toml` e teste o adaptador contra uma resposta salva em `tests/`.
- Traz dependências pesadas (pandas, curl-cffi). Elas ficam isoladas no extra `jobhunt` e no módulo `sources/jobspy.py`.

**Gupy: adaptador próprio.** A busca lê vagas públicas, sem login, do endereço configurado no `.env`. Os termos da Gupy proíbem "agregar, copiar ou duplicar partes" da plataforma. Para uso pessoal, em baixo volume e sem republicar nada, o risco é pequeno, mas existe.

**Medido na fase 1** (JobSpy 1.5.0, nov/2026, busca sem login e IP residencial):

- **LinkedIn** aceita local em texto livre, e "Latin America" traz vagas de vários países. O `is_remote` dele vem `False` até em vagas "(Remoto)", então os filtros leem o texto. Com `fetch_description`, cada vaga é uma página a mais, e o LinkedIn passou a responder **429 depois de umas três buscas de 5 termos × 10–15 vagas em uma hora**. Antes do 429, ele limita as páginas de detalhe em silêncio: 16 de 60 vagas vieram sem descrição. O adaptador para de chamar o LinkedIn na rodada em que recebe um 429 e avisa; a vaga sem descrição é descartada com um motivo próprio, e a próxima busca que trouxer o texto a devolve para `new`.
- **Glassdoor e Indeed** buscam por país (`country_indeed`). Um local como "Latin America" faz o Glassdoor devolver zero vagas, sem erro, então eles não recebem local e buscam o país inteiro de cada item de `search.countries`. O Glassdoor traz salário publicado em parte das vagas (em BRL, mensal) e nunca veio sem descrição. Nas últimas 72 h havia ~30 vagas para os termos do perfil, então buscas repetidas trazem quase só repetidas. Na América Latina, o Glassdoor responde no México e na Argentina; na Colômbia e no Chile, só o Indeed.
- Uma busca de 5 termos × 10 vagas no LinkedIn e no Glassdoor leva ~1 minuto, com 3 s entre as chamadas.

**Gupy na fase 3** (`sources/gupy.py`): o endereço da busca fica na variável `JOBHUNT_GUPY_SEARCH_URL`, no `.env`, fora do Git; sem ela, a Gupy é pulada com um aviso e os outros sites seguem. Cada resultado já traz a descrição inteira (com responsabilidades e requisitos), o modelo de trabalho, a cidade, o tipo de contrato (CLT ou PJ) e a data, então o adaptador faz **uma requisição por termo**, anônima (sem login, sem cookies e sem nenhum dado do usuário nos cabeçalhos), com 3 s entre elas, e não abre nenhuma página de vaga. O modelo de trabalho entra no local ("Anápolis, Goiás · presencial"), como o Glassdoor faz, para os filtros lerem como em qualquer site. Vagas publicadas antes de `hours_old` ficam de fora. O adaptador é testado contra vagas fictícias no mesmo formato, em `tests/jobhunt/fixtures/`.

Medido na primeira busca real (nov/2026): a Gupy procura o termo no **título** da vaga e ordena por relevância, então os termos do perfil, pensados para o LinkedIn, rendem pouco ("engenheiro de software full stack" tinha 4 vagas no total, só uma recente). Termos mais curtos, como "desenvolvedor full stack" e "desenvolvedor java", trouxeram 6 vagas das últimas 72 h. O modelo de trabalho que a Gupy informa num campo próprio vale mais que o texto: a primeira versão do filtro aprovou duas vagas presenciais porque a descrição citava "home office" em outro sentido. Agora `jobs.work_model` (migração 5) guarda esse campo, e o filtro o usa quando existe. Para os termos, `search.site_terms` dá a um site uma lista própria no lugar de `search.terms`; com termos curtos só para a Gupy ("desenvolvedor java", "desenvolvedor react"…), a mesma busca passou de nenhuma para 13 vagas recentes.

**Alternativa sem scraping:** e-mails de alerta do LinkedIn e da Gupy, lidos por IMAP (biblioteca padrão). Fica como plano B, se o JobSpy parar de funcionar.

**VPN e proxies.** O JobSpy acessa os sites sem login, então a sua conta não participa da busca. O pior caso é o seu IP receber um bloqueio temporário (HTTP 429).

- Em volume pessoal (algumas buscas por dia), isso raramente acontece num IP residencial. A VPN não é necessária.
- VPNs comerciais como a NordVPN usam IPs compartilhados por muitos usuários. Esses IPs costumam já ser limitados ou desafiados com captcha, principalmente no Glassdoor e no LinkedIn. A VPN pode piorar em vez de ajudar.
- Se aparecer 429: reduza `results_per_term`, espace as buscas e, só então, use o parâmetro `proxies` do JobSpy, que afeta só a busca.
- **Na candidatura (logado), não use VPN.** Logins que mudam de IP e de país disparam verificações de segurança no LinkedIn e aumentam o risco da conta. Se a NordVPN ficar ligada o tempo todo, use o split tunneling do aplicativo (se o seu sistema tiver) para tirar o navegador da candidatura da VPN.
- A VPN não muda nada em relação aos termos de uso.

### 5.2 Filtrar (sem modelo)

Regras de `profile.filters`, aplicadas sobre os campos estruturados e o título:

- já vista em outro site (`dedup_key`) ou já candidatada;
- empresa ou termo excluído (sem diferenciar maiúsculas nem acentos);
- senioridade incompatível, por regex no título (`estágio|júnior|jr\b|trainee`);
- modelo de trabalho e local;
- salário publicado abaixo do mínimo (com o fator PJ aplicado).

Como ficou na fase 1 (`filters.py`, uma função pura por regra), na ordem em que são aplicadas: duplicada (mesmo `dedup_key` de uma vaga mais antiga); sem descrição; idioma sem currículo mestre (o mesmo detector do `tailor`; uma vaga em espanhol, sem mestre `es`, não gasta tokens); empresa ou termo excluído (palavras inteiras, então "php" não pega "PHPUnit"); senioridade pelo título (pleno, sênior, júnior, estágio, staff, liderança; "PL/SQL" não é "pleno"); modelo de trabalho pelo texto e pelo `is_remote`; **local**: vaga sem sinal de remoto só passa se citar um lugar de `filters.locations` (no LinkedIn, "São Paulo" também é o estado); salário publicado em BRL abaixo do mínimo. Toda regra só descarta com evidência: título sem nível, vaga que não diz onde é, salário em outra moeda passam. O motivo fica em `jobs.filter_reason`.

Resultado real com o perfil (87 vagas do LinkedIn e do Glassdoor): 32 aprovadas; descartadas 18 por local, 16 sem descrição, 10 por idioma, 8 por modelo de trabalho e 3 por senioridade. A relevância (uma vaga de Django ou .NET passa nas regras) fica para a análise da fase 2, ou para `exclude_terms`.

Em buscas amplas, essas regras costumam descartar boa parte das vagas antes de gastar qualquer token.

### 5.3 Analisar: extração e compatibilidade (uma chamada por vaga)

Entrada:
- o texto da vaga já limpo (HTML convertido em texto, sem os blocos genéricos de "sobre nós", LGPD e "venha fazer parte"; na Gupy, só os campos relevantes);
- um **perfil compacto** com ~600–800 tokens, gerado por código a partir do currículo mestre e do perfil (competências com anos, cargos e preferências).

Saída em **JSON com schema** (structured outputs), curta e sem prosa:

```json
{
  "company": "Fintech Exemplo",
  "role": "engenheiro de software back-end",
  "seniority": "senior",
  "work_model": "remote",
  "contract": "CLT",
  "salary": { "min": 14000, "max": 18000, "currency": "BRL", "period": "month" },
  "benefits": ["plano de saúde", "VR/VA", "PLR"],
  "requirements": [
    { "text": "Java 17+", "required": true, "match": "yes", "evidence": "s0.e0.b1" },
    { "text": "Kafka", "required": false, "match": "partial", "evidence": "s0.e1.b0" },
    { "text": "Go", "required": true, "match": "no", "evidence": null }
  ],
  "warnings": ["exige inglês avançado"],
  "summary": "Back-end Java em fintech, time de pagamentos."
}
```

**O score é calculado em código**, não pelo modelo. Requisitos obrigatórios pesam 3 e desejáveis pesam 1. `yes` vale 1, `partial` vale 0,5 e `no` vale 0. Alertas aplicam penalidades configuráveis. O resultado vai de 0 a 100. Assim o score é estável, explicável (você vê por que deu 72) e ajustável sem mudar o prompt. `evidence` aponta para um item do currículo mestre, o que permite conferir cada "sim"; um ID que não existe é descartado pelo código. `company` dá nome aos arquivos de saída, e `currency` existe porque vagas da América Latina pagam em várias moedas. Cada alerta tira `scoring.warning_penalty` pontos (5 por padrão, no perfil). Como o score é recalculado em código a partir da análise guardada, mudar a penalidade só refaz a conta, sem chamar o modelo.

**Como ficou na fase 2** (`analyze.py`, `jobhunt analyze`): a triagem manda o perfil compacto, que são as competências com anos e o mestre numerado com os bullets cortados em 140 caracteres (os mesmos IDs, então o `evidence` continua valendo). `jobhunt tailor` manda o mestre inteiro. Cada análise guarda `analysis_key`, um hash do texto da vaga, do prompt, do modelo, do effort e do perfil compacto: se qualquer um mudar (por exemplo, ao editar o mestre), a próxima `jobhunt analyze` refaz só as vagas afetadas. `--batch` usa a Batch API (metade do preço); o lote fica registrado em `batches`, e se a espera for interrompida, a próxima execução coleta o resultado antes de qualquer outra coisa. A vaga cujo idioma não tem mestre fica de fora, com aviso.

Medido com as 33 vagas aprovadas no filtro (LinkedIn e Glassdoor, Haiku 5.5 com effort `low`, Batch API): o lote terminou em 2 minutos, sem nenhuma falha, por **US$ 0,0225 no total (~US$ 0,0007 por vaga)**. A entrada ficou em ~7.200 tokens por vaga, bem acima dos 600–800 previstos para o perfil compacto, porque a descrição da vaga pesa mais que o perfil. Os scores ordenam bem as vagas (React, Java e full stack no topo; .NET e C# no fim), mas a fórmula tem uma fraqueza: quando a análise quebra a vaga em muitos requisitos pequenos, um obrigatório central que falta pesa pouco. Uma vaga de C#/.NET e Azure ficou com 74 porque o candidato atende a vários requisitos secundários. Correção feita: a análise marca como `core` de 1 a 3 requisitos que definem a vaga (a linguagem, o framework ou a plataforma principal), e quando um deles falta, o score fica limitado a `scoring.core_missing_cap` (50 por padrão). Um requisito central `partial` não limita. As análises feitas antes disso não têm `core` e são lidas como se nenhum requisito fosse central. Como o prompt mudou, a chave de cache delas também mudou; `jobhunt analyze --keep-old` aceita as análises atuais como estão, sem chamar o modelo, e só analisa as vagas novas.

### 5.4 Salário (sem modelo)

Em ordem, até encontrar um valor:

1. **Faixa publicada na vaga** (pela extração ou pelos campos do JobSpy). Confiança alta.
2. **Mediana do próprio banco**: vagas com faixa publicada e o mesmo cargo e senioridade (e região, se houver), quando houver pelo menos 5. O Glassdoor e o Indeed alimentam bem essa base. Melhora sozinha com o tempo. Confiança média.
3. **Tabela de referência** importada uma vez por ano em `data/salaries.csv`, a partir de guias salariais públicos (Robert Half, Michael Page, Hays) ou de dados do CAGED (salario.com.br). Confiança baixa a média.
4. Sem dados: "sem estimativa". **Não peça ao modelo para adivinhar salário.** Ele responde com confiança e sem base.

Tudo é normalizado para "CLT mensal equivalente", com o `pj_factor`. Quando o JobSpy marca `salary_source` como estimativa do site, e não como valor publicado, a confiança cai um nível.

**Como ficou na fase 2** (`salary.py`, funções puras): a faixa publicada vem primeiro dos campos do site e, se não houver, do que a análise leu no texto; PJ (pelo tipo de contrato do JobSpy, pelo texto ou pelo `contract` da análise) é dividido por `pj_factor`. A mediana do banco usa as vagas com salário em BRL da mesma família (full stack, back-end, front-end, mobile, dados, outro, pelo título) e da mesma senioridade, com pelo menos 5 vagas, e mostra o intervalo entre o 1º e o 3º quartil. A tabela fica em `data/salaries.csv` (`family,seniority,min,max,source`, mensal CLT em BRL), opcional. A primeira versão foi montada em nov/2026 como aproximação, a partir da tabela de cargos e salários de TI da Nerdin (2026), das medianas de relatos CLT da NaGringa e da faixa da Robert Half para full stack sênior; staff e liderança foram extrapolados da linha de Tech Lead. Ela não entra na mediana, que usa só vagas reais com salário publicado. Quando a vaga não diz a senioridade, a tabela usa a faixa dos níveis que o título cita ("Pleno/Sênior") ou, se ele não cita nenhum, dos níveis de `filters.seniority`, e a base da estimativa diz isso ("tabela, faixa de pleno a sênior"). A estimativa é calculada a cada `jobhunt review`, não guardada, para a mediana acompanhar o banco. Valores em outra moeda (vagas remotas para a América Latina, em USD) aparecem como publicados, sem conversão.

### 5.5 Revisar (você)

`jobhunt review` lista as analisadas em ordem de score: empresa, cargo, score, faixa salarial com a fonte, requisitos não atendidos e alertas. Você aprova ou rejeita cada uma. Uma alternativa é gerar um relatório HTML estático com Jinja (a mesma base de templates do resume-builder) e marcar as aprovadas na CLI.

Como ficou na fase 2: `jobhunt review` lista as vagas `analyzed` (com `--all`, também as aprovadas, rejeitadas e com currículo; `--min-score` e `--limit` recortam), com o link de cada uma. `jobhunt review --approve 31 12 --reject 7` muda o status; só vagas já analisadas podem ser revisadas. Depois, `jobhunt tailor --job 31` gera o currículo e marca a vaga aprovada como `tailored`.

### 5.6 Currículo sob medida

O modelo **não reescreve o currículo**. Ele devolve um **plano de seleção** que aponta itens do currículo mestre:

```json
{
  "headline": "Engenheira de Software Back-end · Java e AWS",
  "summary": "2–3 frases com o vocabulário da vaga.",
  "keep": [
    { "item": "s0.e0", "bullets": [1, 0, 3] },
    { "item": "s0.e1", "bullets": [0] },
    { "item": "s1.e0", "bullets": [] }
  ],
  "rewrite": [{ "bullet": "s0.e0.b1", "text": "Mesmo fato, com os termos que a vaga usa." }],
  "skills": ["s2.k0", "s2.k3", "s2.k1"]
}
```

`keep` lista os itens que ficam, com os bullets na ordem desejada; os itens ficam na ordem do mestre. Itens fora de `keep` saem, e uma seção sem nenhum item mantido some. `skills` escolhe e ordena as linhas das seções de competências, sem reescrever nenhuma; listas e textos curtos ficam inteiros. As competências entraram no plano depois do primeiro teste real: o mestre tem 13 linhas (~1.300 caracteres), e só os bullets cortados não bastavam para caber em uma página. `keep` e `rewrite` são listas, e não objetos com IDs como chave, porque os structured outputs exigem um schema com chaves fixas.

Depois, o código:
1. valida o plano: todo ID existe, sem itens, bullets nem linhas repetidos, só há reescrita de bullets mantidos, há limite de caracteres (título até 120, resumo até 600, reescrita até 1,25 × o original + 20) e um orçamento para caber em uma página: os bullets mantidos, já reescritos, somam no máximo 2.000 caracteres, e as linhas de competências, 600. Os valores vêm dos 24 currículos de uma página feitos à mão para candidaturas reais (5–8 bullets, até ~2.000 caracteres; ~6 linhas de competências), e o modelo vê o tamanho de cada bullet e de cada linha. Além disso, **todo número numa reescrita precisa aparecer no bullet original** (uma regex simples barra métricas inventadas; `5,3` e `5.3` contam como o mesmo número). Números no título e no resumo precisam existir em algum ponto do mestre. Se o plano for inválido, o modelo recebe a lista de erros e tem mais duas tentativas; depois disso, o comando para com os erros;
2. monta o recorte com `dataclasses.replace` sobre o `Resume` do currículo mestre e chama o `build_pdf()` que já existe, com o ajuste de páginas do `fit.py`;
3. salva `data/out/<vaga>.yaml`, `.pdf` e `.analysis.json` (a análise com o score), com o nome tirado da empresa e do cargo (`--name` troca). Nada é sobrescrito: uma segunda vaga com o mesmo nome vira `<vaga>-2`. O YAML pode ser editado à mão antes de reconstruir o PDF com `resume-builder build`; o comentário no topo do arquivo traz o comando.

Saída de ~500–800 tokens em vez de ~3.000 para um currículo inteiro, e nenhuma experiência inventada.

**Formato por site:**
- **LinkedIn (candidatura simplificada):** upload de PDF por candidatura (aceita PDF de até 2 MB). Os PDFs do resume-builder ficam bem abaixo disso.
- **Gupy:** não recebe PDF. O currículo é o seu **perfil estruturado**, compartilhado entre todas as candidaturas; reescrevê-lo a cada vaga não faz sentido e é arriscado. Mantenha o perfil da Gupy completo a partir do currículo mestre (a IA da Gupy ranqueia por ele). O que muda por vaga são as perguntas padrão ("já trabalhou nesta empresa?", disponibilidade, pretensão; §5.7) e um **campo de texto livre de até 1.500 caracteres**, que é o que a empresa lê no lugar do currículo.
- **Texto da candidatura (`pitch`):** sai no mesmo plano do currículo, na mesma chamada e com o mesmo prefixo em cache (~300 tokens de saída a mais). O modelo escreve em primeira pessoa, em 2 ou 3 parágrafos de texto simples, 150 a 190 palavras: quem é o candidato, as 2 ou 3 experiências do mestre que respondem aos requisitos principais da vaga e por que a vaga combina. Nunca cita um requisito que falta. O código confere o limite de 1.500 caracteres (a mensagem diz quanto cortar), a ausência de markdown e que todo número exista no mestre (ou no nome da empresa e do cargo, para nomes como "C6 Bank"). O texto vai para `data/out/<vaga>.txt`. Com `--site gupy`, ou quando o texto da vaga cita a Gupy, o comando não gera o PDF; o YAML continua salvo. Isso substitui a ideia de um `render_text(resume)`: despejar o currículo em texto não cabe em 1.500 caracteres nem fala com a vaga.

### 5.7 Candidatar (Playwright, assistido)

- **Sessão:** `launch_persistent_context(data/browser/)`. Você faz login à mão uma vez, e o sistema nunca guarda senha. Se aparecer captcha, você resolve.
- **Um adaptador por site** (`apply/linkedin.py`, `apply/gupy.py`), com seletores e passos fixos. Para cada campo, o adaptador extrai `{rótulo, tipo, opções, obrigatório}`, que é um texto compacto, sem screenshot, e resolve o valor nesta ordem:
  1. **dados do currículo mestre** (nome, e-mail, telefone, links);
  2. **regras determinísticas**, como "Quantos anos de experiência com X?" respondido com `skills[].years` (é a pergunta mais comum do LinkedIn) e "Já trabalhou nesta empresa?", respondido comparando a empresa da vaga com as empresas dos itens do mestre, palavra por palavra depois de `normalize` (`worked_at` em `tailor.py`, já usado pelo `jobhunt tailor`). Como um nome de grupo ("UOL") também casa com "Compass.UOL", e uma instituição de ensino também é um item, a resposta mostra os itens encontrados para você confirmar;
  3. **respostas salvas**: pergunta normalizada (minúsculas, sem acento nem pontuação, com `jobhunt.text.normalize`), igualdade exata e depois `difflib` com similaridade ≥ 0,9;
  4. **modelo**, só para perguntas novas. Ele recebe o perfil compacto e a pergunta e responde dentro das opções do campo. A resposta é salva com `reviewed = false`, e você a confirma na revisão.
- **Para antes de enviar** e mostra a tela de revisão. Você confere e clica. O sistema registra screenshot, PDF e respostas.
- **Gupy:** se houver testes (lógica, perfil, inglês) ou vídeo, o sistema para. Isso é com você, e automatizar essas etapas configura "fornecer informações falsas" nos termos.
- **Candidatura externa** (o botão do LinkedIn ou do Glassdoor leva para Workday, Greenhouse, Lever etc.): fora do escopo. O sistema abre a URL e entrega o PDF e as respostas prontas para colar.
- **`--submit` (opcional, desligado por padrão):** envia sozinho só quando todos os campos foram resolvidos pelos passos 1–3, sem nenhuma pergunta nova, com limite diário (por exemplo, 5) e intervalos humanos entre candidaturas. Mesmo assim, no LinkedIn isso viola os termos de uso. A decisão é sua.

**Como ficou na fase 4** (`answers.py`, `apply/linkedin.py`, `jobhunt apply` e `jobhunt answers`):

- `jobhunt tailor --job N` registra a candidatura em `applications` (YAML, PDF e texto). `jobhunt apply --job N` abre a vaga no Google Chrome instalado (Playwright com `channel="chrome"`, nenhum navegador é baixado), numa sessão própria em `data/browser/`. Na primeira vez, você faz login na janela e pressiona Enter no terminal.
- A cada etapa da candidatura simplificada, `parse_fields` lê os campos do HTML (rótulo, tipo, opções, obrigatório e o que o LinkedIn já preencheu, que fica como está). Cada campo é resolvido na ordem acima: dados do mestre (só quando o rótulo é o dado, como "Nome" ou "Perfil do LinkedIn", para "Qual o nome da sua escola?" não receber o seu nome), regras (anos por competência, "já trabalhou nesta empresa?"), respostas salvas (as do perfil e as confirmadas, igualdade e depois similaridade ≥ 0,9) e, para pergunta nova, o modelo (`models.answer`, Haiku 5.5). O modelo responde dentro das opções e diz quando o perfil não responde (pretensão salarial, disponibilidade, mudança, documentos); aí o campo fica para você. A resposta dele fica com `reviewed = false` e só é reaproveitada depois de `jobhunt answers --confirm N` (ou `--set N "texto"`).
- Campo obrigatório sem resposta: o comando lista o que falta e espera você preencher na janela. No botão de enviar, ele tira um screenshot (`data/out/candidatura-N.png`), **para** e pergunta no terminal se você enviou; a candidatura fica `filled` ou `submitted`. Não existe envio automático: o `--submit` acima não foi implementado.
- Vaga sem candidatura simplificada, ou de outro site: o comando mostra o link e os materiais (PDF, texto), sem automação.
- `parse_fields` é testado contra um HTML sintético no formato do formulário do LinkedIn; o HTML real de uma etapa só existe com a sessão logada e deve ser conferido no primeiro uso.

**Como ficou na fase 5** (`apply/gupy.py`, com o que é comum aos dois sites em `apply/forms.py`):

- `jobhunt apply --job N` de uma vaga da Gupy abre a vaga, clica em "Candidatar-se" e, se a Gupy pedir login, espera você entrar na janela. Daí em diante é o mesmo laço do LinkedIn, com os botões da Gupy ("Continuar", "Finalizar candidatura"), e para antes de enviar.
- O campo de texto livre ("fale sobre você", "por que você quer trabalhar aqui", "carta de apresentação") recebe o texto da candidatura que `jobhunt tailor` escreveu para a vaga, desde que caiba no `maxlength` do campo; se não couber, o campo fica para você, com o motivo. A regra vale para qualquer site.
- A etapa com teste (lógica, perfil, inglês, comportamental) ou vídeo para, com o aviso, e fica para você; o mesmo quando a Gupy diz que você já se candidatou.
- Os campos são encontrados por `id` ou, sem ele, por `name`, e os rótulos também podem envolver o campo, como formulários sem `id` costumam fazer.
- O laço é testado com as funções puras (`parse_fields`, `blocked_reason`, as respostas) e o comando com um navegador falso. O formulário real da Gupy só aparece com a sua sessão e deve ser conferido no primeiro uso.

**Ajustes depois do primeiro teste real** (27/11/2026). No LinkedIn, o navegador fechava antes do login: deslogado, o LinkedIn mostra a página pública da vaga (sem redirecionar para o login), o script não achava a candidatura simplificada e encerrava. Na Gupy, o login funcionou, mas nenhum campo foi preenchido e nenhum botão reconhecido: as perguntas ficam num parágrafo acima do campo (o parser lia o placeholder "Type your answer here") e a interface veio em inglês ("Save and continue"). E uma vaga de Angular, com score 38, chegou à candidatura porque foi escolhida entre as aprovadas no filtro, sem análise nem revisão. O que mudou:

- `jobhunt tailor` para depois da análise, antes do plano, quando o score fica abaixo de `scoring.min_apply_score` (60) ou falta um requisito central; `--force` segue mesmo assim. `jobhunt apply` só roda em vaga aprovada no `review` (`--force` para exceções).
- `jobhunt login linkedin|gupy` abre o site para o login uma vez; o `apply` percebe quando você está deslogado e pede o login em vez de fechar, e, quando a vaga não tem candidatura simplificada, deixa a janela aberta até você pressionar Enter.
- O Chrome abre com a sandbox ligada (sem a faixa de `--no-sandbox`) e em pt-BR; o aviso de cookies é respondido com "Rejeitar todos"; a saída do terminal sai em UTF-8.
- O parser lê como pergunta o texto logo antes do campo (além de `label`, `aria-labelledby`, `aria-label` e `legend`), ignorando blocos com outros campos e avisos como "Máx. 1000 caracteres", e tira a numeração e o ":" final. Os botões são reconhecidos em português e em inglês, e depois de avançar o laço espera a página ou o formulário mudar.
- O que você digita nos campos que o script deixou em branco (por exemplo, salário e benefícios atuais) vira resposta confirmada e é usado na próxima candidatura.
- `jobhunt apply --debug` guarda o HTML e um screenshot de cada etapa em `data/debug/vaga-N/`, fora do Git, para ajustar o parser contra páginas reais.
- O "Save and continue" da Gupy avisa que as respostas não podem ser editadas, mas recarregar a página refaz o fluxo; o laço continua avançando sozinho.

**Segundo teste real, no Linux, já com esses ajustes: não funcionou.** Nenhuma candidatura foi preenchida, nem no LinkedIn nem na Gupy. No LinkedIn, o login funcionou e a sessão continuou ativa, mas as perguntas não foram preenchidas. A causa ainda não foi investigada. O próximo passo é rodar `jobhunt apply --debug` numa vaga de cada site e comparar o HTML salvo com o que `parse_fields` e os botões esperam: até aqui, os testes automatizados só usam HTML sintético. Enquanto isso, a candidatura é manual, com o PDF e o texto gerados pelo `jobhunt tailor`.

## 6. Modelo e economia de tokens

### 6.1 Modelo por etapa

| Etapa | Modelo sugerido | Preço (US$ por 1M tokens, entrada / saída) | Por quê |
| --- | --- | --- | --- |
| Analisar | Claude Haiku 5.5 (`claude-haiku-5-5`), effort `low` | 0,10 / 0,50 | Extração com schema, alto volume |
| Currículo | Claude Sonnet 5.5 (`claude-sonnet-5-5`) | 2 / 10 | Precisa de julgamento sobre o que destacar |
| Perguntas novas | Claude Haiku 5.5 ou Sonnet 5.5 | — | Curtas e raras depois do primeiro mês |
| (alternativa) | Claude Opus 5.5 (`claude-opus-5-5`) | 4 / 20 | Se a qualidade do currículo com o Sonnet não bastar: cerca de 2× o custo |

O modelo de cada etapa fica no `profile.yaml` (chave `models`, a criar com a primeira etapa que usar o modelo). Antes de fixar as escolhas, rode 10 vagas reais em cada modelo e compare.

### 6.2 Custo estimado (cenário alto: 100 vagas analisadas/dia, 10 currículos/dia)

| Etapa | Tokens por item (entrada / saída) | Por item | Por mês |
| --- | --- | --- | --- |
| Analisar (Haiku, Batch API) | ~3.000 / ~500 | ~US$ 0,0003 | **~US$ 1** (3.000 vagas) |
| Currículo (Sonnet) | ~7.600 / ~2.300 | ~US$ 0,04 | **~US$ 11** (300 currículos) |
| Currículo (Opus, alternativa) | ~7.600 / ~2.300 | ~US$ 0,08 | ~US$ 23 |
| Perguntas novas | ~1.500 / ~300 | < US$ 0,01 | < US$ 2, caindo com o tempo |

Com 3 candidaturas por dia, o total fica em **~US$ 5/mês**. Para comparar: um agente de navegador movido a screenshots (computer use) gasta dezenas a centenas de milhares de tokens por candidatura, na ordem de **US$ 0,50–1 por candidatura**, e é mais lento e menos previsível que um adaptador Playwright.

As estimativas usam os preços da API em nov/2026 e incluem uma margem para tokens de raciocínio. Os valores reais ficam na tabela `model_usage`.

**Medido na fase 0** (10 vagas reais, 7 em português e 3 em inglês, effort `medium`, análise com Haiku 5.5 e plano com cada modelo):

| Plano com | Custo por vaga (com a análise) | Tempo do plano | Plano válido na 1ª tentativa | Cabe em 1 página | Bullets / fonte média |
| --- | --- | --- | --- | --- | --- |
| Sonnet 5.5 | ~US$ 0,034 | ~13 s | 0 de 10 (sempre estoura o orçamento de caracteres e acerta na 2ª) | 10 de 10 | 6,4 / 9,1 pt |
| Opus 5.5 | ~US$ 0,062 | ~19 s | 10 de 10 | 10 de 10 | 7,0 / 8,9 pt |

A análise custa ~US$ 0,0013 por vaga. Bem abaixo do previsto em §6.2: a saída por IDs e o cache de prompt reduzem a conta, e a segunda tentativa do Sonnet relê o prefixo do cache.

### 6.3 Táticas, por ordem de impacto

1. **Filtros antes do modelo** (§5.2): a vaga descartada não custa nada.
2. **Nunca reprocessar.** A análise fica guardada por hash do texto da vaga + versão do prompt + hash do perfil compacto.
3. **Texto limpo e perfil compacto** na triagem, em vez de HTML e currículo completo. A entrada fica várias vezes menor.
4. **Uma chamada por vaga** (extrai e avalia ao mesmo tempo), com saída em JSON com schema, enums e campos curtos. O score é calculado em código.
5. **Batch API na triagem diária:** 50% de desconto. O resultado é assíncrono, o que não faz diferença num cron.
6. **Plano de seleção por IDs** no currículo (§5.6): saída cerca de 5 vezes menor.
7. **Respostas salvas e regras** (§5.7): depois de algumas semanas, quase nenhuma pergunta chega ao modelo.
8. **Cache de prompt** no currículo: as instruções e o currículo mestre (~7 mil tokens) vêm primeiro e sem variação, então ao gerar vários currículos na mesma sessão a releitura custa 10% do preço. Na triagem, o prefixo é curto demais para o cache valer a pena, então não conte com ele ali.
9. **Orçamento:** cada chamada grava `usage` em `model_usage`, e a CLI aborta se passar do limite diário configurado.
10. **Sem agente de navegador por screenshot e sem web search do modelo para buscar vagas.** Os adaptadores HTTP e Playwright fazem isso de graça.

## 7. Tecnologias

**Em uso:**
- Python 3.11+ (3.12 no Docker e no CI). O resume-builder é usado como biblioteca (`load_resume`, `build_pdf`).
- `pydantic` para validar o perfil, com mensagens em português e o caminho exato do campo.
- `sqlite3` da biblioteca padrão, com migrações próprias.
- `ruff` (lint) e `pytest`, rodando no GitHub Actions a cada push.

**A seguir:**
- `python-jobspy` para LinkedIn, Indeed e Glassdoor; `httpx` para a API da Gupy.
- `anthropic`, o SDK oficial, com structured outputs (`output_config.format`), Batch API e cache de prompt.
- `playwright`, só no passo de candidatura e rodando na sua máquina, com navegador visível. Vai num extra separado (`apply`), porque é pesado.
- Cron, ou o Agendador de Tarefas no Windows, para `search → filter → analyze`. Essa parte pode rodar no Docker (`docker compose run --rm jobhunt ...`).

As dependências do `jobhunt` ficam em extras (`pip install -e ".[jobhunt]"`), para que o resume-builder continue leve.

**Não usar (por ora):** LangChain/LlamaIndex, banco vetorial ou embeddings (`difflib` resolve as respostas salvas), ORM, servidor web, fila, Redis, Kubernetes, agentes autônomos e computer use.

## 8. Estrutura de código

```
src/
├── resume_builder/          # existente
└── jobhunt/
    ├── cli.py               # init · check | search · filter · analyze · review · tailor · apply · usage
    ├── profile.py           # perfil validado (pydantic)
    ├── db.py                # SQLite: migrações e consultas
    ├── text.py              # normalização para comparar títulos, empresas e perguntas
    ├── templates/profile.yaml
    ├── sources/
    │   ├── jobspy.py        # LinkedIn, Indeed, Glassdoor → Posting
    │   └── gupy.py
    ├── filters.py           # regras determinísticas e deduplicação entre sites
    ├── analyze.py           # chamada de triagem + cálculo do score
    ├── salary.py
    ├── tailor.py            # numeração do currículo mestre, plano de seleção, validação, build
    ├── answers.py           # regras e respostas salvas
    ├── apply/
    │   ├── linkedin.py      # Playwright: candidatura simplificada
    │   └── gupy.py
    ├── llm.py               # cliente, batch, registro de uso, orçamento
    └── prompts/             # analyze.md, tailor.md, answer.md
data/                        # fora do Git: profile.yaml, master.yaml, jobhunt.db, salaries.csv, browser/, out/
```

Hoje existem `cli.py` (com `init`, `check`, `search`, `filter`, `analyze`, `review`, `tailor`, `apply` e `answers`), `profile.py`, `db.py`, `text.py`, `llm.py` (com a Batch API), `master.py` (mestres por idioma e numeração), `analyze.py`, `salary.py`, `tailor.py`, `answers.py`, `apply/linkedin.py`, `filters.py`, `sources/jobspy.py`, `sources/gupy.py`, os prompts `analyze.md`, `tailor.md` e `answer.md` e o modelo do perfil; o resto entra conforme o roteiro (§10). A estimativa é de 1.500 a 2.500 linhas no total, de duas a três vezes o resume-builder atual. Os testes ficam em `tests/jobhunt/`: as funções puras (filtros, score, salário, validação do plano, normalização) são testadas sem rede e sem modelo, e os adaptadores rodam contra respostas salvas.

## 9. Riscos e mitigação

| Risco | Mitigação |
| --- | --- |
| Restrição da conta no LinkedIn (os termos proíbem bots, extensões e automação) | Busca sem login (JobSpy); candidatura assistida com envio manual; baixo volume; sem VPN na sessão logada |
| Bloqueio de IP na busca (HTTP 429) | Volume baixo, buscas espaçadas; proxy só na busca, se precisar (§5.1) |
| JobSpy ou API da Gupy quebram | Versão fixada; um adaptador por fonte; testes com respostas salvas; plano B por e-mail de alerta |
| Suspensão na Gupy (uso "impróprio", agregação de conteúdo) | Baixo volume, uso pessoal, testes feitos por você, informações sempre verdadeiras |
| Mudança de layout quebra o adaptador de candidatura | Seletores por rótulo e papel (`get_by_role`, `get_by_label`) em vez de classes CSS; falha explícita com screenshot; testes com HTML salvo |
| Captcha ou verificação | Navegador visível; você resolve; o sistema espera |
| Currículo com informação falsa | Plano por IDs, validação de números e YAML editável antes do PDF |
| Resposta errada a uma pergunta com consequência (pretensão salarial, disponibilidade, "possui CNH?") | Respostas do modelo ficam `reviewed = false` e são confirmadas por você antes do envio |
| Candidatura em massa piora a taxa de retorno | Score mínimo, limite diário e revisão humana: menos candidaturas, melhores |
| Dados pessoais | Tudo local em `data/`, fora do Git; ao modelo vão só o perfil e o texto da vaga; a API não usa os dados para treino por padrão |

## 10. Estado e próximos passos

**Feito:**

- [x] Pacote `jobhunt` neste repositório, com extra próprio e o comando `jobhunt`
- [x] Perfil validado (`profile.py`) e modelo comentado em `templates/profile.yaml`
- [x] Banco com migrações e a tabela `jobs` (`db.py`), com `Posting` e `add_postings`
- [x] `jobhunt init` (cria `data/`, o perfil e o banco, sem sobrescrever nada) e `jobhunt check` (valida perfil e currículo mestre)
- [x] Lint (`ruff`) e testes no GitHub Actions
- [x] **Fase 0:** `jobhunt tailor --text vaga.txt` (`llm.py`, `tailor.py`, `prompts/`). Testada com uma vaga real da Gupy (V.tal, full stack pleno): 1 página, 7 bullets, ~US$ 0,05 por vaga com a nova tentativa. Gera também o texto da candidatura para a Gupy (§5.6), testado nas 7 vagas da Gupy de `data/vagas/`: textos de ~1.000 a 1.400 caracteres, sem PDF, e a resposta para "já trabalhou nesta empresa?". O plano tem até 3 tentativas (a primeira e mais duas com os erros), porque o modelo erra a conta de caracteres. Limitação conhecida: o Haiku às vezes repete nos alertas um requisito que já marcou como não atendido, o que tira 5 pontos a mais do score. Duas chamadas por vaga: a análise (§5.3, Haiku 5.5 com effort `low`, score calculado em código) e o plano de seleção (§5.6, Sonnet 5.5, com as instruções e o mestre numerado num prefixo com cache de prompt). Structured outputs nas duas, com o schema gerado dos modelos pydantic que validam a resposta. Sonnet e Opus usam o fallback no servidor (`fallbacks: "default"`) para o caso de recusa. Cada chamada grava tokens e custo em `model_usage` (migração 2), e a CLI para antes de passar de `models.daily_budget_usd`. A chave vem de `ANTHROPIC_API_KEY` ou de um `.env` (na pasta atual ou em `data/`), fora do Git. Um mestre por idioma (§4.1). Os testes usam um modelo falso, sem rede

- [x] **Fase 1:** `jobhunt search` (LinkedIn, Indeed e Glassdoor pelo JobSpy, fixado em 1.5.0 no extra `jobhunt`) e `jobhunt filter` (§5.1 e §5.2, com o que foi medido). `--sites`, `--terms` e `--limit` restringem a busca para testes. `jobhunt tailor --job N` gera o currículo de uma vaga do banco (sem PDF se ela for da Gupy). O adaptador é testado contra vagas fictícias no formato do JobSpy, em `tests/jobhunt/fixtures/`, e os filtros, sem rede

- [x] **Fase 2:** `jobhunt analyze` (análise com perfil compacto, chave de cache, Batch API com lote retomável) e `jobhunt review` (lista por score com faixa salarial, `--approve`/`--reject`), `salary.py` (§5.4) e `scoring.warning_penalty` no perfil. A análise e a numeração do mestre saíram de `tailor.py` para `analyze.py` e `master.py`

- [x] **Fase 3:** `sources/gupy.py` (§5.1): `jobhunt search --sites gupy` faz uma requisição anônima por termo ao endereço de `JOBHUNT_GUPY_SEARCH_URL` (no `.env`, fora do Git), e `jobhunt tailor --job N` de uma vaga da Gupy gera o texto da candidatura sem PDF. Testado contra vagas fictícias e com uma busca real (6 vagas; o filtro aprovou as 3 remotas ou híbridas em São Paulo)

- [ ] **Fase 4:** `answers.py`, `apply/linkedin.py`, `jobhunt apply --job N` e `jobhunt answers` (§5.7), com o Playwright no extra `apply`. Testado sem navegador (campos a partir de HTML, respostas, comando com um navegador falso). **Em desenvolvimento:** nos testes reais, o login funcionou e a sessão foi mantida, mas as perguntas não foram preenchidas (§5.7). Precisa de melhorias

- [ ] **Fase 5:** `apply/gupy.py` e a regra do texto da candidatura (§5.7). Testado sem navegador. **Em desenvolvimento:** os testes reais também não preencheram a candidatura (§5.7). Precisa de melhorias

**Pendências (TODO):**

- [ ] Duplicadas entre sites: o `dedup_key` junta empresa, título e local, mas cada site escreve o local de um jeito ("remoto" na Gupy, "Trabalho remoto, Brazil" no Glassdoor), então a mesma vaga publicada em dois sites passa duas vezes pelo filtro (visto com a Simples Dental). Usar só empresa e título resolve; a chave das vagas já guardadas precisaria ser recalculada.

**Roteiro:**

| Fase | Entrega | Complexidade | Esforço aproximado |
| --- | --- | --- | --- |
| 0 | ~~`llm.py` e `tailor.py`: `jobhunt tailor --text vaga.txt` gera análise e PDF sob medida a partir de uma vaga colada~~ | Baixa | feito |
| 1 | ~~`sources/jobspy.py` e `filters.py`: `jobhunt search` e `jobhunt filter` (LinkedIn, Indeed, Glassdoor)~~ | Média | feito |
| 2 | ~~`analyze.py`, `salary.py` e `jobhunt review`: triagem em lote, score e faixa salarial~~ | Média | feito |
| 3 | ~~`sources/gupy.py`~~ | Média | feito |
| 4 | `answers.py` e `apply/linkedin.py`: candidatura assistida no LinkedIn | Alta | em desenvolvimento, não funcionou nos testes reais |
| 5 | `apply/gupy.py`: candidatura assistida na Gupy | Alta | em desenvolvimento, não funcionou nos testes reais |
| — | ATS externos (Workday, Greenhouse, Lever…) | Muito alta | Fora do escopo |

A fase 0 sozinha já entrega boa parte do ganho e valida os prompts antes de qualquer scraping. A comparação entre Sonnet 5.5 e Opus 5.5 com 10 vagas reais está em §6.2 e na decisão 2 de §11, e o mestre em inglês (`data/master.en.yaml`) já existe. As fases 0 e 1 são independentes e podem ser feitas em qualquer ordem. As fases 4 e 5 valem a pena só se o volume de candidaturas justificar a manutenção.

## 11. Decisões

**Tomadas:**
- Mesmo repositório, pacote `jobhunt` com dependências opcionais.
- LinkedIn, Indeed e Glassdoor pelo JobSpy; Gupy por adaptador próprio; e-mails de alerta como plano B.
- Código e dados em inglês, interface e documentação em português (as mesmas convenções do resume-builder).

**Em aberto:**
1. Envio automático (`--submit`): fica como opção ou sai do projeto?
2. Modelo do currículo: Sonnet 5.5 ou Opus 5.5. O teste com 10 vagas foi feito (§6.2): os dois geraram currículos de uma página, sem fato nem número inventado, e com reescritas fiéis. O Opus acerta o plano na primeira tentativa, escolhe resumos mais concretos (cita a métrica de LCP onde o Sonnet diz "um MVP") e não exagera o título; o Sonnet, num caso, chamou o candidato de "Sênior" sem o mestre dizer isso (o prompt agora proíbe). Custa ~1,8× (US$ 0,062 contra US$ 0,034 por vaga, ~US$ 5,60 contra ~US$ 3,10 por mês com 3 candidaturas por dia). O padrão continua Sonnet até a decisão; para trocar, `models.tailor.model: claude-opus-5-5` no perfil.
3. **Licença.** Sem um arquivo `LICENSE`, o código não é aberto de fato: por padrão, todos os direitos ficam reservados. MIT é a opção mais simples; GPL-3.0 obriga quem distribuir versões modificadas a abrir o código.
4. VPN: a recomendação é não usar na busca enquanto o volume for baixo, e nunca na candidatura (§5.1).

## Fontes

- [Termos de uso da Gupy para pessoas candidatas](https://www.gupy.io/termos-de-uso-recrutamento-e-selecao-candidatos): condutas proibidas, suspensão de cadastro e uso de IA no ranqueamento.
- [LinkedIn: software e extensões proibidos](https://www.linkedin.com/help/linkedin/answer/a1341387) e [Automated activity on LinkedIn](https://www.linkedin.com/help/linkedin/answer/90586). O User Agreement (§8.2) proíbe bots e métodos automatizados não autorizados.
- [JobSpy (`python-jobspy`)](https://pypi.org/project/python-jobspy/): busca não oficial em LinkedIn, Indeed, Glassdoor e outros. A cobertura do Brasil foi conferida no código da versão 1.5.0.
- Preços da API Claude: [platform.claude.com/docs/en/about-claude/pricing](https://platform.claude.com/docs/en/about-claude/pricing) (valores de nov/2026).
