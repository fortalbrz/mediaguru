# Guia Completo de Licenciamento Open Source no GitHub (Apache 2.0 + CC BY 4.0)

Este documento reúne o guia prático sobre licenças open source permissivas, a configuração de licenciamento duplo (código sob **Apache 2.0** e demais conteúdos sob **CC BY 4.0**) em repositórios GitHub e a automação de conformidade com **REUSE**, **GitHub Actions** e **pre-commit**.

---

## 1. Licenças Open Source Permissivas (Uso Comercial com Atribuição)

As licenças open source que permitem uso comercial (inclusive em software proprietário) exigindo basicamente a citação da origem são as **licenças permissivas** — com destaque para **MIT**, **Apache 2.0** e **BSD 3-Clause** (além da **ISC**, equivalente funcional simplificado da MIT).

### Comparativo das principais licenças

| Critério | MIT | Apache 2.0 | BSD 3-Clause |
| :--- | :--- | :--- | :--- |
| **Uso comercial** | Permitido | Permitido | Permitido |
| **Fechar código derivado** | Permitido | Permitido | Permitido |
| **Exigência de atribuição** | Copyright + texto da licença | Copyright + licença + log de alterações | Copyright + texto da licença |
| **Cláusula de patentes** | Não possui | **Concessão explícita** | Não possui |
| **Uso de marca / endosso** | Não trata | Proíbe uso de marca registrada | Proíbe usar nome para promoção |
| **Complexidade jurídica** | **Mínima (1 parágrafo)** | Alta (texto extenso) | Baixa (3 cláusulas) |

> **Resumo:** Escolha **MIT** pela simplicidade, **Apache 2.0** pela proteção explícita de patentes ou **BSD 3-Clause** para impedir uso do nome do autor em marketing.

### Detalhes importantes na prática

* **Como cumprir a "citação da origem":** não basta apenas mencionar o nome do projeto em uma página de marketing. É obrigatório redistribuir o **aviso de copyright original** e o **texto integral da licença** junto ao produto (por exemplo, em um arquivo `THIRD_PARTY_LICENSES.txt`, na tela *Sobre / Licenças* de um aplicativo ou na documentação). Na **Apache 2.0**, se o projeto original incluir um arquivo `NOTICE`, você também precisa preservá-lo e indicar quais arquivos foram modificados.
* **Cuidado com licenças *copyleft* (GPLv3, AGPLv3):** pela definição da OSI (Open Source Initiative), toda licença open source permite uso comercial e exige atribuição — inclusive a GPL. A diferença é que licenças *copyleft* impõem uma obrigação adicional: ao distribuir uma obra derivada (ou oferecê-la como serviço em rede, no caso da AGPL), você precisa disponibilizar o código-fonte do seu software sob a mesma licença. A **LGPL** ameniza isso, exigindo a abertura apenas de alterações feitas na biblioteca em si, desde que ela seja vinculada dinamicamente.
* **Quando o material não é código-fonte:** para textos, documentação, datasets, imagens ou áudios, as licenças de software acima não são ideais. O equivalente direto que permite uso comercial mediante atribuição é a **Creative Commons Atribuição 4.0 (CC BY 4.0)**.

---

## 2. Como Usar Apache 2.0 para Código e CC BY 4.0 para o Resto no GitHub

A forma mais limpa e juridicamente clara no GitHub é manter **dois arquivos de licença separados na raiz** do repositório, declarar o escopo exato de cada um no `README.md` e adicionar metadados **SPDX / REUSE** para compatibilidade total com scanners automatizados.

> **Nota sobre o GitHub:** se você criar um arquivo chamado apenas `LICENSE` com o texto da Apache 2.0, o detector automático da plataforma exibirá o selo *"Apache-2.0 license"* na barra lateral e induzirá visitantes a achar que o repositório inteiro é Apache 2.0. Ao usar nomes com sufixo (`LICENSE-APACHE` e `LICENSE-CC-BY`), o GitHub reconhece múltiplos arquivos de licença na raiz e exibe um seletor na barra lateral **About**.

### Passo 1: Adicione os dois arquivos de licença na raiz

Coloque o texto integral oficial de cada licença em arquivos separados na raiz do repositório:

```text
meu-repositorio/
├── LICENSE-APACHE      # Texto integral da Apache License 2.0
├── LICENSE-CC-BY       # Texto integral (legalcode) da CC BY 4.0
├── NOTICE              # Aviso de atribuição (Seção 4d da Apache 2.0)
├── README.md           # Regras claras de qual licença cobre o quê
├── src/                # Código-fonte (Apache 2.0)
└── docs/               # Documentação, imagens, dados (CC BY 4.0)
```

* Baixe os textos oficiais em texto puro sem alterá-los: `apache.org/licenses/LICENSE-2.0.txt` e `creativecommons.org/licenses/by/4.0/legalcode.txt`.
* Não junte as duas licenças em um único arquivo `LICENSE`: isso quebra a detecção automática de ferramentas de inventário (SBOM) e confunde o parser do GitHub.

### Passo 2: Crie um arquivo `NOTICE` (recomendado)

A Seção 4(d) da Apache 2.0 determina que, se o projeto incluir um arquivo `NOTICE` na raiz, qualquer pessoa que redistribuir o software (mesmo compilado e fechado) **precisa preservar esse aviso**. Crie um `NOTICE` enxuto:

```text
Nome do Projeto
Copyright 2026 [Seu Nome ou Organização]

Este produto inclui software desenvolvido por [Seu Nome]
(https://github.com/[usuario]/[repositorio]).
```

### Passo 3: Declare o escopo no `README.md`

Inclua uma seção **Licença** explícita no `README.md` sem margem para ambiguidade — inclusive esclarecendo como ficam exemplos de código dentro da documentação:

```markdown
## Licença

Este repositório utiliza licenciamento separado por tipo de arquivo:

- **Código-fonte** (incluindo scripts, arquivos de build/CI e trechos de código
  na documentação): licenciado sob a [Apache License 2.0](LICENSE-APACHE).
- **Demais conteúdos** (documentação, textos, diagramas, imagens, áudios e
  conjuntos de dados): licenciados sob a
  [Creative Commons Attribution 4.0 International (CC BY 4.0)](LICENSE-CC-BY).

Ao reutilizar ou redistribuir este projeto, mantenha os avisos de copyright,
o arquivo [NOTICE](NOTICE) e a atribuição de autoria com link para este
repositório.
```

### Passo 4: Padronize para scanners automatizados (SPDX e REUSE)

Para que ferramentas de compliance e IA leiam automaticamente qual licença vale para cada arquivo sem precisar colocar cabeçalhos em imagens ou binários, adote a **Especificação REUSE**:

1. Mantenha cópias das licenças em `LICENSES/Apache-2.0.txt` e `LICENSES/CC-BY-4.0.txt` (usando os identificadores oficiais SPDX).
2. Crie um arquivo `REUSE.toml` na raiz mapeando caminhos sem sobreposição:

```toml
version = 1

[[annotations]]
path = [".github/**", "src/**", "tests/**", "scripts/**", "*.py", "*.sh", "pyproject.toml"]
SPDX-FileCopyrightText = "2026 [Seu Nome]"
SPDX-License-Identifier = "Apache-2.0"

[[annotations]]
path = ["docs/**", "assets/**", "data/**", "README.md", "NOTICE"]
SPDX-FileCopyrightText = "2026 [Seu Nome]"
SPDX-License-Identifier = "CC-BY-4.0"
```

3. Valide a conformidade localmente com a CLI oficial (`reuse lint`), que verifica se 100% dos arquivos do repositório estão cobertos por licença e copyright.

### Pontos de atenção

* **Arquivos de configuração (`.yml`, `.toml`, `.json`, `Dockerfile`):** inclua-os na lista da Apache 2.0 no `REUSE.toml` (ou marque-os como `CC0-1.0` se forem triviais como `.gitignore`) para não ficarem sem cobertura.
* **Trechos de código em arquivos Markdown:** a Creative Commons desaconselha CC BY 4.0 para código executável. Deixar a exceção expressa no `README.md` garante que quem copiar um exemplo da documentação não enfrente conflito de licenças.
* **Repositórios internacionais:** se o público-alvo for global, escreva a seção do `README.md` e o `NOTICE` em inglês para evitar dúvidas jurídicas sobre termos traduzidos.

---

## 3. Automação com GitHub Actions (`reuse lint` + Política de Licenças)

O workflow abaixo executa duas verificações complementares em todo `push` e `pull_request`:

1. **`reuse lint`**: valida que 100% dos arquivos versionados possuem copyright e licença válidos (via cabeçalho SPDX ou `REUSE.toml`) e que todas as licenças referenciadas existem em `LICENSES/`.
2. **Validação de lista permitida (Python)**: impede que qualquer licença fora de `Apache-2.0` e `CC-BY-4.0` seja adicionada à pasta `LICENSES/`.

### Arquivo `.github/workflows/reuse.yml` (versão standalone)

```yaml
name: REUSE License Compliance

on:
  push:
  pull_request:
  workflow_dispatch:

permissions:
  contents: read

jobs:
  reuse-lint:
    name: Verificar licenças (Apache-2.0 / CC-BY-4.0)
    runs-on: ubuntu-latest

    steps:
      - name: Checkout do repositório
        uses: actions/checkout@v4

      - name: Configurar Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.12"

      - name: Instalar ferramenta REUSE
        run: python3 -m pip install --upgrade reuse

      - name: Rodar reuse lint
        run: reuse lint

      - name: Garantir apenas Apache-2.0 e CC-BY-4.0 em LICENSES/
        run: |
          python3 - <<'EOF'
          from pathlib import Path
          import sys

          allowed = {"Apache-2.0.txt", "CC-BY-4.0.txt"}
          licenses_dir = Path("LICENSES")

          if not licenses_dir.is_dir():
              print("Erro: diretório LICENSES/ não encontrado.", file=sys.stderr)
              sys.exit(1)

          found = {p.name for p in licenses_dir.iterdir() if p.is_file()}
          unexpected = sorted(found - allowed)

          if unexpected:
              print(
                  f"Erro: licenças fora da política encontradas em LICENSES/: {', '.join(unexpected)}",
                  file=sys.stderr,
              )
              sys.exit(1)

          if not found:
              print("Erro: nenhum arquivo de licença encontrado em LICENSES/.", file=sys.stderr)
              sys.exit(1)

          print(f"OK: licenças autorizadas em uso: {', '.join(sorted(found))}")
          EOF
```

### Preparação necessária no repositório

1. **Baixe os textos oficiais na pasta `LICENSES/`** usando a CLI localmente:
   ```bash
   reuse download Apache-2.0 CC-BY-4.0
   ```
   Isso cria exatamente `LICENSES/Apache-2.0.txt` e `LICENSES/CC-BY-4.0.txt`.
2. **Cubra arquivos de metadados no `REUSE.toml`**: lembre-se de cobrir `.github/workflows/reuse.yml`, `.gitignore`, `NOTICE` e eventuais `LICENSE-APACHE` / `LICENSE-CC-BY` na raiz (ou use symlinks apontando para `LICENSES/Apache-2.0.txt` e `LICENSES/CC-BY-4.0.txt`).
3. **Bloqueie merges com falha no GitHub**: em **Settings → Rules → Rulesets** (ou **Branch protection rules**) da branch `main`, marque **Require status checks to pass** e selecione `Verificar licenças (Apache-2.0 / CC-BY-4.0)`.

### Ajustes opcionais

* **Permitir `CC0-1.0` para arquivos triviais:** rode `reuse download CC0-1.0` e adicione `"CC0-1.0.txt"` ao conjunto de licenças permitidas.
* **Usar a Action oficial da FSFE:** é possível substituir os passos de Python + `reuse lint` pela action oficial `fsfe/reuse-action`, mantendo o passo de validação da pasta `LICENSES/` separado.

---

## 4. Hook Local com `pre-commit` (Alinhado ao GitHub Actions)

Para manter a validação local idêntica à do GitHub Actions sem duplicar lógica, combine o hook oficial do `reuse-tool` com um script Python compartilhado.

### 1. Script de validação (`scripts/check_licenses.py`)

```python
# SPDX-FileCopyrightText: 2026 [Seu Nome]
# SPDX-License-Identifier: Apache-2.0

from pathlib import Path
import sys

ALLOWED_LICENSES = frozenset({"Apache-2.0.txt", "CC-BY-4.0.txt"})
LICENSES_DIR = Path("LICENSES")


def main() -> int:
    if not LICENSES_DIR.is_dir():
        print("Erro: diretório LICENSES/ não encontrado.", file=sys.stderr)
        return 1

    found = {p.name for p in LICENSES_DIR.iterdir() if p.is_file()}
    if not found:
        print("Erro: nenhum arquivo de licença encontrado em LICENSES/.", file=sys.stderr)
        return 1

    unexpected = sorted(found - ALLOWED_LICENSES)
    if unexpected:
        print(
            f"Erro: licenças fora da política em LICENSES/: {', '.join(unexpected)}",
            file=sys.stderr,
        )
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

### 2. Configuração do `.pre-commit-config.yaml`

Crie o arquivo `.pre-commit-config.yaml` na raiz do repositório:

```yaml
# SPDX-FileCopyrightText: 2026 [Seu Nome]
# SPDX-License-Identifier: Apache-2.0

repos:
  - repo: https://github.com/fsfe/reuse-tool
    rev: v5.0.2  # Rode `pre-commit autoupdate` para atualizar para a tag mais recente
    hooks:
      - id: reuse

  - repo: local
    hooks:
      - id: check-allowed-licenses
        name: Garantir apenas Apache-2.0 e CC-BY-4.0 em LICENSES/
        entry: python scripts/check_licenses.py
        language: python
        pass_filenames: false
        always_run: true
```

* **`id: reuse`**: executa `reuse lint` no repositório inteiro antes do commit.
* **`language: python` + `entry: python ...`**: evita conflitos entre `python` e `python3` no Windows e no Linux.
* **`pass_filenames: false` e `always_run: true`**: garante que a pasta `LICENSES/` seja verificada mesmo quando o commit altera apenas código ou documentação.

### 3. Alinhamento com o GitHub Actions

No `.github/workflows/reuse.yml`, substitua o bloco inline do último passo pela chamada ao mesmo script:

```yaml
      - name: Garantir apenas Apache-2.0 e CC-BY-4.0 em LICENSES/
        run: python3 scripts/check_licenses.py
```

Assim, qualquer atualização na lista de licenças permitidas (como liberar `CC0-1.0`) precisa ser feita apenas em `scripts/check_licenses.py`.

### 4. Ativação local

Na raiz do repositório, instale o `pre-commit` (ex.: `uv tool install pre-commit` ou `pip install pre-commit`) e execute:

```bash
pre-commit autoupdate
pre-commit install
pre-commit run --all-files
```

* `pre-commit autoupdate` atualiza `v5.0.2` para a versão mais recente publicada em `fsfe/reuse-tool`.
* `pre-commit install` registra o hook em `.git/hooks/pre-commit`.
* `pre-commit run --all-files` valida imediatamente todos os arquivos já existentes no repositório.