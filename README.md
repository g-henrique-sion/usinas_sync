# usinas_sync

Serviço Python de sincronização entre ClickUp, Google Sheets, Google Drive e
PowerRev. O processo executa um full sync inicial, deltas periódicos e um novo
full diário.

## Execução local

1. Crie um ambiente virtual e instale `requirements.txt`.
2. Copie `.env.example` para `.env`.
3. Preencha as variáveis com os identificadores e credenciais do ambiente.
4. Execute:

```powershell
python .\main.py
```

Para executar um único full sync:

```powershell
python .\main.py --once
```

Para consultar e calcular sem escrever nas planilhas:

```powershell
python .\main.py --dry-run
```

## Deploy no Railway

O arquivo `railway.toml` configura o projeto como um worker, usando
`python main.py` como comando de inicialização. O serviço não precisa expor uma
porta HTTP.

No Railway:

1. conecte este repositório ao serviço;
2. cadastre todas as variáveis de `.env.example`;
3. informe `GOOGLE_SERVICE_ACCOUNT_JSON` como o JSON completo da conta de
   serviço, em uma única variável;
4. crie um Volume e monte-o em `/data`;
5. configure `DATA_DIR=/data` para preservar cache, estado do delta e snapshots
   entre deploys.

Sem um Volume, o serviço continua funcional, mas perde o cache e o estado local
quando uma instância é recriada.

## Segurança

- Nunca versione `.env`, tokens OAuth, chaves de conta de serviço ou arquivos de
  credenciais.
- IDs de planilhas, pastas e listas devem ser configurados somente nas variáveis
  do ambiente.
- Relatórios e documentação operacional local são ignorados pelo Git.
- Antes de publicar, confira o conjunto exato com `git status --short` e
  `git diff --cached`.

O `.gitignore` bloqueia os principais formatos de credenciais, caches, estado de
execução, arquivos de IDE e dados operacionais.
