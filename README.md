# Objetivo

criar um frontend, seguindo o blueprint desta imagem. Neste estilo e com essas cores. Os dados lidos não virão de um banco de dados real neste momento mas sim de um CSV em uma dada pasta local. o frontend deve operar localmente e se sediar em uma porta local que possa ser exposta através de um tunel cloudflare.

This project was originally built with [Lovable](https://lovable.dev).

further updated by hand and with help of Chatgpt Codex

## Build with Lovable

Continue developing this project.

- **Ship faster**: describe what you want to build and Lovable handles the code.
- **Stay in sync**: every change made in Lovable is committed straight to this repository.
- **Full ownership**: this code is yours. Push to `main` on GitHub and your changes sync back into Lovable, ready for your next prompt.

## Dados (CSV)

Os dados exibidos vêm de arquivos `.csv` na pasta `data/` (um por operação).
O formato completo das colunas está em [`docs/FORMATO-CSV.md`](docs/FORMATO-CSV.md).

Para gerar um CSV completo (simulado ou a partir de tópicos ROS2):

```sh
python tools/ros2_to_csv.py --mission-id OP-20260601 --duracao 5h --intervalo 60s
```

### Frames da câmera

Cada linha do CSV pode apontar para imagens de vante e de ré nas colunas `frame_v` e
`frame_r` (`frames/<mission_id>/<HHMMSS>.jpg` ou uma URL). A coluna antiga `frame`
continua aceita como imagem de vante. Os arquivos são servidos por
`src/routes/api/public/frames/$.ts`. Quando uma imagem não existe, o cartão sinaliza a
câmera como `OFF` e exibe um placeholder.

## Development

Prefer working locally? You need Node.js and npm — [install with nvm](https://github.com/nvm-sh/nvm#installing-and-updating).

```sh
git clone <this-repository-url>
cd <repository-name>
npm i
npm run dev
cloudflared tunnel --url http://localhost:8080
```

## Converter MCAPs do Innoboat

Instale as dependências em um ambiente virtual (não precisa instalar ROS2):

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r tools/requirements-mcap.txt
```

Converta todos os segmentos de **uma mesma missão** na pasta `avulso/`:

```sh
.venv/bin/python tools/mcap_to_csv.py \
  --mcap-path avulso \
  --mission-id MISSAO-09 \
  --intervalo 5s
```

A saída é `data/missao-MISSAO-09.csv`, com imagens JPEG em
`data/frames/MISSAO-09/`, pronta para a aplicação local. `--mcap-path` também
aceita um único `.mcap`; prefira a pasta completa para manter a continuidade do
vídeo entre segmentos. Não misture missões diferentes na mesma pasta de entrada.
Se cancelar antes de concluir, execute o mesmo comando novamente: o script
reinicia a conversão e regrava os frames parciais. O CSV só é publicado ao terminar.
Se o CSV final já existir, use outro `--mission-id` ou `--out-dir` para uma nova
conversão. Durante o processamento, uma mensagem de progresso aparece a cada 10 segundos.

O campo `local` é identificado automaticamente pelo **primeiro GPS válido**;
o conversor MCAP não tem parâmetro `--local`. Uma consulta envia essas coordenadas
ao [Photon](https://github.com/komoot/photon), com dados de
[© colaboradores do OpenStreetMap](https://www.openstreetmap.org/copyright), para
obter a região próxima (até 5 km). Em áreas aquáticas, o resultado pode ser um
bairro ou município próximo, sem o nome exato da baía/enseada.
O resultado é reutilizado de `data/.geocoding-cache/`. Sem internet, sem resultado
ou após timeout de 5 segundos, o campo recebe `GPS: latitude, longitude`.
O servidor público Photon é destinado a consultas ocasionais; para uso frequente,
configure uma instância própria pela variável `PHOTON_REVERSE_URL` (URL de `/reverse`).

Mapeamento padrão dos tópicos:

| Tópico | Colunas |
| --- | --- |
| `/nav/fix` | `lat`, `lon` (somente fixes válidos) |
| `/sonda` | `ph`, `oxigenio_dissolvido`, `temperatura`, `turbidez`, `salinidade` |
| `/altimetro` | `mono_p`, distância medida em metros |
| `/camera_1/video` | `frame_v` (convenção padrão: vante) |
| `/camera_2/video` | `frame_r` (convenção padrão: ré) |

Se a instalação das câmeras for inversa, passe
`--topic-image-front /camera_2/video --topic-image-back /camera_1/video`.
Os vídeos H.264/H.265 são decodificados para JPEG. Use `--no-frames` para converter
apenas telemetria. Os outros tópicos também podem ser alterados; consulte `--help`.

As linhas usam o horário de **gravação no MCAP**, em ordem cronológica, no fuso
`America/Sao_Paulo` (alterável com `--timezone`). Cada novo GPS válido pode gerar
uma linha, respeitando o intervalo mínimo. Sensores e imagens usam o último dado
recebido e decodificado até aquele instante, com idade máxima de 5 segundos
(alterável com `--max-age`); não representam captura simultânea exata.
Dados ausentes, inválidos ou antigos ficam vazios; `multi_p` não é preenchido.
O altímetro fornece distância ao alvo, sem correção de profundidade/calado.
Nos três arquivos de `avulso/` inspecionados, `/sonda` tem zero mensagens:
os campos de qualidade da água ficam vazios.
