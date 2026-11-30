# Развёртывание и подключение

Для тестов бот можно запустить на своём компьютере (раздел 0), для настоящих клиентов нужен хостинг (разделы 1–4).
Секреты вводятся только в `.env` на своём компьютере или в Variables на Railway. Никогда не пересылайте их в чаты
(Telegram, мессенджеры, переписку с Claude): если секрет туда попал, отключите его и создайте новый.

## 0. Запуск на своём компьютере

Нужны Python 3.11+ (https://www.python.org/downloads/) и git.

```bash
git clone https://github.com/ideaadsstudio-code/agent_gubska.git
```

```bash
cd agent_gubska
```

```bash
git checkout claude/bold-sagan-5oza0q
```

```bash
python -m venv .venv
```

Активировать окружение: на macOS и Linux `source .venv/bin/activate`, на Windows `.venv\Scripts\activate`.

```bash
pip install -r requirements.txt
```

Скопируйте `.env.example` в `.env` и заполните минимум:
`ANTHROPIC_API_KEY` (ключ из https://platform.claude.com), `PLAYGROUND_TOKEN` (любой пароль), `STUDIO_NAME`.
Файл `.env` не попадает в git.

```bash
uvicorn app.main:create_app --factory --port 8000
```

Тестовый чат: http://localhost:8000/playground?token=<PLAYGROUND_TOKEN>. Остановить сервер: Ctrl+C.

### Telegram и Instagram локально: туннель

Telegram и Meta должны достучаться до компьютера из интернета. Для этого нужен туннель с публичным HTTPS-адресом.

1. Зарегистрируйтесь на https://ngrok.com, установите ngrok и возьмите бесплатный постоянный домен
   (Dashboard → Domains).
2. Запустите в отдельном окне терминала, сервер при этом должен работать:

```bash
ngrok http 8000 --url=https://<ваш-домен>.ngrok-free.app
```

3. В `.env` добавьте `PUBLIC_URL=https://<ваш-домен>.ngrok-free.app`, а также переменные Telegram из раздела 2
   и Instagram из раздела 4. Перезапустите сервер: webhook поставятся сами.
4. В Meta используйте этот адрес вместо адреса Railway.

Бот работает, только пока включены компьютер, сервер и ngrok. Для настоящих клиентов переходите на Railway (раздел 1):
код менять не нужно, переменные из `.env` переносятся в Variables.


## 1. Railway (около 30 минут)

1. Зарегистрируйтесь на https://railway.com через GitHub и включите тариф **Hobby** ($5 в месяц).
2. **New Project → Deploy from GitHub repo →** репозиторий `agent_gubska`, ветка с ботом.
   Railway сам найдёт `requirements.txt` и `railway.json` (команда запуска, проверка `/health`, одна копия сервиса).
3. **Диск для базы:** в сервисе → **Volumes → New Volume**, путь монтирования (Mount path) **ровно `/data`**.
   Вместе с `DB_PATH=/data/agent.db` это обязательно: иначе база стирается при каждом деплое.
   Если что-то не так, сервер при старте пришлёт в Telegram предупреждение.
4. **Публичный адрес:** Settings → Networking → **Generate Domain**. Получится `https://<имя>.up.railway.app`.
   Сервер сам узнаёт его из `RAILWAY_PUBLIC_DOMAIN`. Рабочий адрес сервиса — свой домен `https://app.ideaads.com`
   (см. раздел 7); тогда в Variables обязательно `PUBLIC_URL=https://app.ideaads.com`.
5. **Variables** (пока без Instagram):

   | Переменная | Значение |
   |---|---|
   | `DB_PATH` | `/data/agent.db` |
   | `ANTHROPIC_API_KEY` | ключ из https://platform.claude.com (Settings → API keys) |
   | `TELEGRAM_BOT_TOKEN` | токен от @BotFather (шаг 2) |
   | `TELEGRAM_WEBHOOK_SECRET` | случайная строка 30–40 символов, **только латинские буквы и цифры** (Telegram не принимает спецсимволы) |
   | `IG_VERIFY_TOKEN` | ещё одна такая же строка из букв и цифр (понадобится в Meta) |
   | `PLAYGROUND_TOKEN` | пароль тестового чата, только буквы и цифры: он вставляется в адрес страницы |
   | `STUDIO_NAME` | название студии в подсказках бота |
   | `BOT_NAME` | необязательно, по умолчанию `IdeAAds`: название сервиса в админке, Telegram и /privacy |
   | `PRIVACY_CONTACT` | почта для запросов по данным |
   | `APPROVAL_MODE` | `true` |
   | `BOT_LAUNCH_DATE` | дата запуска бота, например `2026-11-26`: переписка до неё остаётся мастеру |

6. Проверьте в браузере: `https://<адрес>/health` отвечает `{"ok":true,...}`, открываются `/privacy` и `/data-deletion`.

Сервис должен работать в **одной копии**: база SQLite и очередь диалогов живут внутри одного процесса.

## 2. Telegram (15 минут)

1. В Telegram откройте **@BotFather** → `/newbot`, задайте имя. Токен вставьте в `TELEGRAM_BOT_TOKEN` на Railway.
2. Создайте группу с менеджером и добавьте туда бота.
3. Railway перезапустит сервис, и при старте бот сам поставит свой webhook.
4. Напишите в группе `/chatid`. Бот ответит числом вида `-100…`. Вставьте его в `TELEGRAM_CHAT_ID`.
5. После перезапуска в группе начнут работать кнопки и команды:
   - `/personal @ник`: бот никогда не трогает этот контакт;
   - `/bot @ник`: отдать боту диалог, который фильтр оставил мастеру;
   - `/forget @ник`: удалить все данные клиента по его просьбе.

## 3. Тестовый чат (сразу после шагов 1–2)

Откройте `https://<адрес>/playground?token=<PLAYGROUND_TOKEN>` с телефона или компьютера и пишите как клиент.
Бот отвечает настоящей моделью с текущей базой знаний, карточки «менеджеру» показываются прямо в чате.
В Instagram и Telegram ничего не уходит, расход попадает в общую сводку.

## 4. Meta: подключение через вход Facebook (1–2 часа)

Новые приложения Meta (с конца октября 2026) не могут подключаться через вход Instagram. Используем
**API setup with Facebook login**: Instagram мастера привязан к Facebook-странице, бот работает от имени страницы.
Нужны права администратора этой страницы, мастеру ничего делать не нужно.

Перед началом:
- в Instagram мастера: Настройки → Сообщения и ответы на истории → Управление сообщениями →
  **Подключённые инструменты → «Разрешить доступ к сообщениям»** включено;
- **ManyChat** (или другой сервис) отключён от страницы и Instagram, либо наше приложение назначено основным в
  Business Suite → Настройки → **Расширенные настройки сообщений → Маршрутизация переписки** (Conversation routing).
  Иначе сообщения будут уходить ManyChat, а наш бот их не увидит.

1. Приложение → **Use cases → Instagram API → Customize → API setup with Facebook login**.
2. **Permissions and features:** добавьте `instagram_basic`, `instagram_manage_messages`, `pages_show_list`,
   `pages_manage_metadata`, а если страница в бизнес-портфолио, то и `business_management`.
3. **Generate access tokens:** войдите своим Facebook (администратор страницы), выберите страницу,
   к которой привязан tattoo.by.gubska, и нажмите **Generate token**.
   Проверьте токен в https://developers.facebook.com/tools/debug/accesstoken: должно быть **Expires: Never**.
4. **App settings → Basic → App secret** (секрет самого приложения Facebook).
5. **Railway → Variables:**
   ```
   IG_API_MODE=facebook
   IG_ACCESS_TOKEN=<токен страницы>
   IG_APP_SECRET=<App secret из шага 4>
   BOT_LAUNCH_DATE=<сегодняшняя дата, например 2026-11-26>
   ```
   Deploy. В логах должна появиться строка `instagram account subscribed to webhooks`.
   Если вместо неё алерт «Не удалось подписать аккаунт», пришлите его текст.
6. **Webhooks** (на той же странице «Configure webhooks» или в продукте Webhooks → объект **Instagram**):
   Callback URL `https://<адрес>/webhooks/instagram`, Verify token = `IG_VERIFY_TOKEN` → **Verify and save**,
   подпишитесь на поля `messages` и `messaging_referral`.
7. **App settings → Basic:** Privacy Policy URL `https://<адрес>/privacy`, Data deletion instructions URL
   `https://<адрес>/data-deletion`, иконка 1024×1024, категория. Сохранить.
8. Переключите приложение в **Live**.

### Проверка, нужны ли App Review и верификация бизнеса

1. Напишите мастеру с **тестового аккаунта**, который раньше ей не писал, вопрос про тату. Бот должен прислать черновик в Telegram.
2. Напишите с **аккаунта без роли** в приложении, например попросите знакомого.
   - Черновик пришёл: Standard Access хватает, App Review и верификация не нужны.
   - Ничего не пришло: нужен App Review (Advanced Access для `instagram_business_manage_messages`),
     а для него верификация бизнеса. Тогда готовим заявку.
   - Meta не даёт включить Live без верификации: начинаем с неё.

## 5. Анализ старой переписки

На своём компьютере, с Python 3.11+ и ключом API в переменной `ANTHROPIC_API_KEY`:

```bash
pip install -r requirements.txt
python scripts/analyze_export.py путь/к/instagram-export.zip --dry-run
python scripts/analyze_export.py путь/к/instagram-export.zip --yes
```

`--dry-run` ничего не отправляет в API и показывает объём и оценку стоимости. Результат появляется в `analysis_out/`:
черновик базы знаний, стиль мастера, тестовые вопросы и список возможных личных контактов для `/personal`.
После переноса нужного в `knowledge/knowledge_base.md` удалите архив и `analysis_out/`.
Архив можно и загрузить в чат с Claude Code: тогда анализ запущу я.

## 6. Несколько студий: подключение страниц и панель аккаунтов

Подключает страницы сотрудник агентства своим Facebook (администратор страниц студий). Мастерам ничего делать не нужно.

**Один раз в Meta:**
1. Приложение → **Facebook Login for Business → Configurations → Create configuration**:
   - Login variation: General; Access token: **User access token**;
   - Assets: **Pages** и **Instagram accounts**;
   - Permissions: `pages_show_list`, `pages_manage_metadata`, `pages_read_engagement`, `instagram_basic`,
     `instagram_manage_messages`, `business_management`.
   Скопируйте **Configuration ID**.
2. **Facebook Login for Business → Settings → Valid OAuth Redirect URIs:** добавьте
   `https://<адрес>/connect/callback` и сохраните.
3. **Railway → Variables:**
   ```
   META_APP_ID=<App ID приложения, например 1204090178622340>
   FB_LOGIN_CONFIG_ID=<Configuration ID из шага 1>
   ```
   (`IG_APP_SECRET` — App secret того же приложения, уже задан.)

**Подключение:**
1. Откройте `https://<адрес>/admin/accounts?token=<PLAYGROUND_TOKEN>` → **+ Подключить страницы** →
   **Continue with Facebook** → отметьте страницы студий → «Сохранить».
2. Каждая страница с привязанным Instagram становится аккаунтом в режиме **«Только статистика»**
   и сразу подписывается на сообщения. Повторное подключение обновляет токены, режим не сбрасывается.
3. Для каждой студии в панели: Telegram-группа (добавьте бота в группу студии, напишите `/chatid`),
   база знаний (кнопка «редактировать»), затем режим **«Бот отвечает»**.

**Режимы:** «Выключен» — события не обрабатываются; «Только статистика» — бот считает, кто и когда писал
(без текста), и не отвечает; «Бот отвечает» — всё как у Губской. Черновики и карточки идут в группу студии,
сводки и технические алерты — в общую группу (`TELEGRAM_CHAT_ID`). Команды `/personal`, `/bot`, `/learn`,
`/rules` в группе студии действуют только на эту студию.

**Важно до App Review:** при стандартном доступе Meta сообщения обычных клиентов не доставляются и не
отправляются (работают только аккаунты с ролью в приложении). Статистика по новым студиям начнёт
наполняться после одобрения Advanced Access.

## 7. Свой домен app.ideaads.com

1. Railway → сервис → Settings → Networking → **Custom Domain** → `app.ideaads.com`, порт тот, что предложит Railway.
   Railway покажет запись CNAME (и иногда TXT для проверки).
2. У регистратора домена ideaads.com → DNS: запись **CNAME**, имя `app`, значение из Railway; TXT — если Railway её показал.
   В Cloudflare облако у этой записи серое (DNS only), пока Railway не выпустит сертификат.
3. Дождаться в Railway зелёной галочки (сертификат выпущен), проверить `https://app.ideaads.com/health`.
4. Railway → Variables: `PUBLIC_URL=https://app.ideaads.com`. После деплоя сервер сам переставит webhook Telegram.
5. Meta: Webhooks (Instagram) → Callback URL `https://app.ideaads.com/webhooks/instagram`, тот же Verify token;
   Facebook Login for Business → Settings → Valid OAuth Redirect URIs `https://app.ideaads.com/connect/callback`;
   App settings → Basic → App domains `app.ideaads.com`, Privacy Policy URL и Data deletion URL на новом домене.
6. Старый адрес `*.up.railway.app` оставить до конца проверки: он продолжает работать.
