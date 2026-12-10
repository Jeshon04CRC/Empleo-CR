# 🤖 Bot de empleos tech junior en Costa Rica → Telegram

Todos los días a las **06:00, 12:00 y 18:00, hora de Costa Rica**, busca empleos en Costa Rica publicados en las **últimas 24 horas**. Envía a Telegram los puestos con **0 a 1 año de experiencia** y pone primero los anuncios en español que no exigen otro idioma.
Corre en **GitHub Actions** (gratis, en la nube): funciona aunque tu compu esté apagada.

**Fuentes:**

- **LinkedIn**: búsquedas por palabras clave tech y por empresa para vacantes de nivel de entrada.
- **Portales de empleo de Costa Rica**:
  - Computrabajo (categoría Informática)
  - elempleo
  - Tecoloco (categorías de TI)
  - Get on Board (puestos remotos abiertos a Costa Rica)
- **Portales directos de empresas** (unas 45, todas probadas):
  - **BAC**: su portal propio de Cornerstone, que se consulta para vacantes de cualquier área en Costa Rica.
  - **Amazon**: su API propia.
  - **Workday**: Intel, HP, Workday, Johnson Controls, Edwards, Medtronic, Equifax y más.
  - **Greenhouse, Lever, Ashby y SmartRecruiters**: Databricks, Experian, ServiceNow, Bosch, Penumbra, Critical Mass y más.

Podés agregar cualquier empresa en `config.yaml`.

Cada oferta llega con título, empresa, ubicación, fecha, hashtags (#Intel, #LinkedIn…) y un botón **Ver oferta**.
El bot nunca repite ofertas: guarda las que ya mandó en `seen.json`.

---

## Instalación (10 minutos)

### 1. Crear el bot en Telegram
1. En Telegram abrí **@BotFather** y mandá `/newbot`.
2. Ponele un nombre (ej. `Empleos CR`) y un usuario que termine en `bot` (ej. `empleos_cr_jefferson_bot`).
3. Copiá el **token** que te da (algo como `7123456789:AAH...`). **No lo compartás con nadie.**

### 2. Crear el grupo y agregar el bot
- **Grupo:** creá un grupo y agregá al bot como miembro.
- **Canal** (alternativa, si querés que sea solo lectura): creá el canal y agregá al bot como **administrador** con permiso para publicar.

### 3. Sacar el ID del grupo
1. Mandá cualquier mensaje en el grupo (por ejemplo, `hola`).
2. En el navegador abrí la siguiente dirección, cambiando `<TOKEN>` por tu token:
   `https://api.telegram.org/bot<TOKEN>/getUpdates`
3. Buscá `"chat":{"id":-100xxxxxxxxxx`. Ese número negativo, **con el signo menos**, es tu `TELEGRAM_CHAT_ID`.
   - Si la respuesta sale vacía (`"result":[]`), sacá al bot del grupo, volvé a agregarlo y recargá la página.

### 4. Subir el código a GitHub
1. En github.com creá un repo nuevo (ej. `empleos-cr-bot`).
   - **Público (recomendado):** los minutos de Actions son ilimitados. El código no tiene ningún secreto, porque el token va en los *Secrets*.
   - **Privado:** tenés 2000 min/mes gratis, que alcanzan de sobra para 3 corridas al día.
2. Subí los archivos de este zip. La opción más fácil es con git:
   ```bash
   cd empleos-cr-bot
   git init && git add . && git commit -m "bot de empleos"
   git branch -M main
   git remote add origin https://github.com/TU_USUARIO/empleos-cr-bot.git
   git push -u origin main
   ```
   ⚠️ Si lo subís arrastrando archivos en la web, la carpeta oculta `.github` a veces no se sube.
   Revisá que exista `.github/workflows/ofertas.yml`. Si no está, creala con **Add file → Create new file**, escribiendo esa ruta exacta, y pegá el contenido.

### 5. Guardar los secrets
En el repo andá a **Settings → Secrets and variables → Actions → New repository secret** y creá estos dos:

| Nombre | Valor |
|---|---|
| `TELEGRAM_BOT_TOKEN` | el token de BotFather |
| `TELEGRAM_CHAT_ID` | el id del grupo (ej. `-1001234567890`) |

### 6. Encenderlo
1. Abrí la pestaña **Actions**. Si te lo pide, dale **"I understand my workflows, enable them"**.
2. Entrá a **Ofertas de empleo CR → Run workflow**, marcá ✅ *Solo mandar un mensaje de prueba* y dale **Run**.
   En el grupo te tiene que llegar "✅ Bot de empleos CR conectado".
3. Volvé a dar **Run workflow**, esta vez sin marcar la casilla. Esa es la primera corrida real:
   - Revisa las publicaciones de las últimas 24 horas y te manda las vacantes que cumplen los requisitos.
   - Desde ahí, 3 veces al día llegan las nuevas.

Listo. Ya no necesitás la compu.

---

## Personalizar
Todo se cambia en **`config.yaml`**. Lo podés editar directo en GitHub con el lápiz.

- **Palabras clave de LinkedIn:** agregá o quitá en `linkedin.keywords`.
- **Buscar en una empresa por fuera del área tech.** Tenés dos formas.
  - Ponele `all: true` a la empresa en su sección (`workday`, `greenhouse`, `cornerstone`, etc.).
  - Agregala en `linkedin.companies`, igual que BAC.

  Los filtros de experiencia, títulos excluidos y antigüedad también se aplican a esas ofertas.
- **Más empresas:**
  - Si la página de empleos de la empresa es `xxx.wd5.myworkdayjobs.com/...`, agregala en `workday`.
  - Si es `boards.greenhouse.io/<slug>`, `jobs.lever.co/<slug>`, `jobs.ashbyhq.com/<slug>` o `jobs.smartrecruiters.com/<slug>`, agregala en la sección que corresponde con su `slug`.
- **Filtrar:**
  - `exclude_title` bloquea palabras en el título (ej. `senior`, si solo querés puestos junior).
  - `exclude_company` bloquea empresas.
- **Volumen:** `max_per_run` limita cuántas ofertas se mandan por corrida.

## Junior, fechas, prioridad y horario

- **Experiencia.** El anuncio debe indicar que acepta personas sin experiencia o pide hasta 1 año. Se descartan pasantías, jefaturas y otros títulos de `junior.excluir`.
- **Antigüedad.** `ventana_horas: 24` aplica a la fecha original que publica la fuente. Cuando una fecha es aproximada, la oferta pasa solo si esa información basta para ubicarla dentro de la ventana.
- **Idioma.** Los anuncios en español que no exigen otro idioma salen primero. Dentro de cada grupo se aplica la prioridad de empresas, seguida de la antigüedad.
- **Horario.** El cron de `.github/workflows/ofertas.yml` usa `00:00`, `12:00` y `18:00` UTC, que equivalen a `18:00`, `06:00` y `12:00` en Costa Rica. GitHub Actions puede iniciar una corrida después de la hora programada.

## Si algo falla
- **Ver qué pasó:** en Actions → la corrida → *Buscar y enviar ofertas*, el log muestra cuántas ofertas trajo cada fuente.
  Si una fuente falla (por ejemplo, una URL de Workday que cambió), solo se salta; las demás siguen funcionando.
- **Aviso automático:** si **todas** las fuentes fallan, el bot te manda un aviso ⚠️ al grupo (máximo uno por día).
- **Error `Token o TELEGRAM_CHAT_ID incorrectos`:** revisá los secrets y que el bot siga en el grupo.
- **El push de `seen.json` falla por permisos:** andá a Settings → Actions → General → *Workflow permissions* y elegí **Read and write**.
- **LinkedIn devuelve 429:** a veces limita las búsquedas. Es temporal y en la siguiente corrida se recupera.
- **GitHub pausa los cron en repos sin actividad por 60 días:** el bot commitea `seen.json` cuando hay ofertas nuevas, así que se mantiene activo. Si alguna vez se pausa, se reactiva desde la pestaña Actions.

## Probar en tu compu (opcional)
```bash
pip install -r requirements.txt
DRY_RUN=1 python bot.py      # imprime las ofertas en consola, no manda nada
```
