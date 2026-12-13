# Backend: accounts, MFA and assignments

Стадия локального врачебного v1. FastAPI, SQLAlchemy/Alembic, PostgreSQL. Реальные медицинские данные и production подключения запрещены. Основной сервис теперь содержит локальный synthetic imaging: импорт в карантин, worker, подтверждение сотрудником, защищённый DICOMweb/OHIF и скачивание оригиналов. Ограничения и команды — [PROTECTED_IMAGING.md](../../familydent_imaging_codex/docs/PROTECTED_IMAGING.md).

## Запуск из корня репозитория

Требуются Python3.12+, uv, Node24 и Docker Compose.

```sh
python3 infra/local/init_env.py
docker compose -f infra/local/compose.yaml up -d --wait db
cd services/api
uv sync --frozen
uv run python -m app.manage migrate
uv run python -m app.manage bootstrap-admin
uv run python -m app.runtime
```

init_env.py создаёт случайные локальные ключи и пароли в infra/local/.env с правами0600, никогда не перезаписывает существующий файл и не печатает секреты. При повторном запуске пропустить его. Миграция запускается отдельно административной DB-ролью; API использует familydent_app без superuser/DDL прав. Веб-приложение никогда не мигрирует БД автоматически. Dev PG привязан к127.0.0.1:55432, API к127.0.0.1:8100.

В отдельном терминале из apps/web: `npm ci` и `npm run dev`. Открыть http://127.0.0.1:5173. Vite проксирует /api в backend. По умолчанию требуется настоящий вход; старые fixtures доступны только на /demo. Нет fallback к demo при сбое API.

Вместо bootstrap-admin можно **только на пустой локальной DB** выполнить `uv run python -m app.manage seed-demo`. Это создаёт admin/staff/doctor/other@example.test. Случайные начальные пароли записываются только в игнорируемый infra/local/.demo-credentials (0600), не в stdout. Не публиковать этот файл. При первом входе добавить показанный ключ в приложение-аутентификатор (TOTP6digits/30sec) и подтвердить кодом. Admin создаёт клиники и staff; staff создаёт проверенных врачей, регистрирует пациента по внутреннему ID, study и назначение. Admin не видит medical list по своей роли.

Не удалять .env при существующем dev volume: смена DB-паролей или TOTP_KEY не обновляет старую БД и делает старые TOTP недоступными. Это ещё не реализация secret rotation. TestDB отделена, tmpfs на127.0.0.1:55433; dev DB сохраняется в собственном Docker volume, без NAS/mount медицинских каталогов.

## Пароль и потеря телефона

**Смена пароля** доступна в шапке каждого кабинета. Укажите текущий пароль и дважды новый (12–128 символов). После сохранения все сеансы и начатые входы отзываются. Войдите заново с новым паролем и прежним аутентификатором. Начальный пароль из локального файла после смены перестаёт действовать.

**Замена аутентификатора врача или сотрудника**

1. Владелец аккаунта приходит к администратору с новым телефоном. Администратор лично проверяет его личность и находит нужную запись в «Команда и доступы». При совпадении имён обязательно сверить адрес электронной почты.
2. Администратор выбирает «Сбросить TOTP», подтверждает проверку и вводит свежий код своего аутентификатора. Если текущий код уже использован для входа, нужно дождаться следующего. После выдачи кода все сеансы и начатые входы владельца прекращаются, старый ключ удаляется. Пароль, членство в клинике и назначения сохраняются.
3. Администратор передаёт одноразовый код лично и закрывает окно. Код показан один раз, срок действия 15 минут. Не отправлять его по почте или в чате, не сохранять скриншоты. Сервер хранит только HMAC кода. В журнале фиксируются участники операции, результат и время.
4. Владелец вводит почту и свой пароль, затем код восстановления. В том же браузере он сканирует новый QR и подтверждает вход шестизначным кодом. Завершить нужно за 5 минут после проверки пароля и до истечения кода восстановления.
5. Если код утрачен, истёк или привязка прервалась, администратор повторяет проверку и выбирает «Выдать новый код». Это отменяет прежний код и начатую привязку. Состояние «Ждёт TOTP» сохраняется до подтверждения нового ключа либо отключения аккаунта.

У администратора нет возможности сбросить TOTP себе или другому администратору. Для потери администраторского устройства и забытого пароля до пилота нужно согласовать отдельный регламент. Проверка личности в интерфейсе подтверждается сотрудником, копии документов не загружаются.

Перед запуском применить миграцию `0009` при остановленном API. Во время восстановления нельзя смешивать версии API. Ограничение БД запрещает сохранять постоянный TOTP при незавершённом восстановлении. Откат схемы блокируется до завершения восстановления. Не сбрасывать поля вручную.

## Контракты

- POST /api/auth/password → HttpOnly challenge-cookie и один из шагов `enroll_totp`, `verify_totp`, `recovery`. Пароль сам по себе не даёт прав.
- `POST /api/auth/password/change` принимает текущий и новый пароли, требует сессию и CSRF.
- `POST /api/admin/users/{user_id}/reset-totp` требует сессию администратора, CSRF, подтверждение проверки и свежий TOTP. `POST /api/auth/totp/recover` принимает одноразовый код и требует действующую cookie после проверки пароля.
- `POST /api/staff/studies/search` ищет по ФИО, номеру анкеты, названию или типу исследования. `POST /api/admin/users/search` ищет по ФИО или почте. Оба запроса требуют CSRF, получают `q` в теле, `limit` и `offset` в URL. В интерфейсе по 25 записей на страницу.
- POST /api/auth/totp/enroll → setup key/URI лишь для нового MFA после проверки пароля; существующий ключ повторно не выдаётся.
- POST /api/auth/totp → одноразовое потребление challenge, новая opaque session cookie и инвалидирование прежней сессии этого браузера.
- GET /api/auth/me → account/role и CSRF token; POST /api/auth/logout отзывает сессию.
- GET /api/doctor/studies?q=&limit=&offset= и /{id}: только active explicit assignment + active membership/clinic/doctor. Search/count scoped, неизвестный/чужой study дают одинаковый404.
- Сотрудник создаёт анкету через `POST /api/staff/patients` с обязательными display_name и birth_date. Сервер генерирует номер анкеты. Поиск по ФИО или номеру через `POST /api/staff/patients/search` принимает q в теле запроса. Для истории используйте `GET /api/staff/studies?patient_id=<uuid>`. Сотрудник добавляет исследования из анкеты и назначает каждое врачу отдельно. Совпадение ФИО и даты рождения не объединяет записи и не даёт прав на другие исследования.
- В анкете STAFF дату вводят в формате ДД.ММ.ГГГГ или восемью цифрами, сервер получает ISO-дату. Телефон и направивший врач необязательны. Телефон хранится без разделителей (7–15 цифр, допускается начальный `+`). Его нельзя использовать для входа или идентификации. Телефон доступен сотруднику в открытой анкете через `GET /api/staff/patients/{id}` и при сохранении. Поиск и списки исследований его не содержат.
- Через `PUT /api/staff/patients/{id}/contacts` сотрудник заменяет телефон и пару направивший врач / клиника, передавая null для очистки. Прежние назначения не меняются. Флажок при регистрации исследования по умолчанию снят. Если он установлен, сервер проверяет совпадение `assign_referral` с текущей анкетой и действующее членство врача. Исследование и назначение сохраняются в одной транзакции. Миграция 0006 оставляет поля пустыми для прежних анкет и запрещает их удаление при наличии данных.
- Миграция 0005 сохраняет привязки имеющихся записей и блокирует откат при наличии новых анкет, чтобы не потерять даты рождения и подтверждённые PatientID. [Проверка с синтетическими снимками](../../familydent_imaging_codex/docs/PROTECTED_IMAGING.md).
- Admin: create clinic/accounts, disable account, revoke membership. Staff может создать doctor, но не staff/admin. Public registration и role selection при входе отсутствуют.

OpenAPI snapshot: packages/contracts/openapi.json. `uv run python export_openapi.py` обновляет, `--check` проверяет. Никаких реальных DB/секретов при экспорте.

## Безопасность и audit

Argon2id password hashes, Fernet encryption TOTP, keyed digests для cookie/challenge/rate-limit keys. Ключи отдельно от БД; API их не возвращает. TOTP pending секрет выдаётся только в enrollment response; не в URL/cookie/localStorage/log. Каждый TOTP проверяется с окном±1step и сохранением принятого счётчика под блокировкой User. Повтор кода и параллельный double redemption отвергаются. Общий порядок MFA/disable locks: User → challenge/session, совместимый с disable. User блокируется через NO KEY UPDATE, чтобы audit FK KEY SHARE не создавал цикл с session lock.

Предварительные параметры: challenge5мин/5ошибок, password5неудач/account/15мин,30password requests/IP/15мин, TOTP5неудач/account/15мин; successful authentication сбрасывает account failure counter. Session idle30мин, absolute8ч. Account.active проверяется на каждом запросе; disable отзывает sessions/challenges/assignments. Membership/assignment revoke немедленно меняет последующие scoped queries. Уже полученные данные вернуть невозможно.

Все mutations требуют точный Origin. После MFA дополнительно требуется X-CSRF-Token. Cookie HttpOnly/SameSite=strict, Secure по умолчанию. DEVELOPMENT=true разрешён только для loopback origin и снимает Secure ради локального HTTP; production config требует HTTPS. Origin, proxy trust и лимиты перед пилотом пересмотреть; X-Forwarded-For сейчас не доверяем, поэтому dev proxy разделяет один IP-limit.

Аудит транзакционный, timestamps UTC, actor/target identifiers/request_id/action/result, без ФИО, паролей, кодов и cookie. App DB-role может audit SELECT/INSERT, не UPDATE/DELETE/TRUNCATE/DDL. Изменения assignments содержат assignment/doctor/clinic/study IDs; account/membership changes — target IDs. Staff/doctor чтения study-list отражаются в audit. Migration role существует отдельно и не используется API.

## Проверки

```sh
# Из корня, только для disposable synthetic testdb:
docker compose -f infra/local/compose.yaml --profile test up -d --wait testdb
# Далее из services/api:
uv run pytest -q
uv run ruff check app tests browser_check.py export_openapi.py
uv run mypy app
uv run python export_openapi.py --check
uv run pip-audit --disable-pip --require-hashes -r requirements.txt
uv run playwright install --with-deps chromium
uv run python browser_check.py
```

**Не запускать pytest и browser_check.py параллельно:** оба очищают только familydent_test. Test fixture отказывается очищать другую DB; .env содержит отдельные TEST URLs. Dev DB и demo accounts тестами не затрагиваются.

Для отдельного тестового экземпляра Orthanc укажите `TEST_ORTHANC_URL` на loopback для обоих прогонов. Для браузера можно задать `TEST_VIEWER_ORIGIN` с адресом отдельного локального прокси, направленного на порт 8101. По умолчанию используются порты 8044 и 8091. Запускайте только с изолированным синтетическим архивом.

Тесты PostgreSQL проверяют MFA, конкурирующее использование одного кода, отзыв сессий, права доступа, поиск и миграции. Браузерный сценарий включает импорт, назначение, просмотр, отзыв доступа, переход между страницами, восстановление TOTP и смену пароля. Скриншоты только синтетические в `test-results/`, без ключей и кодов. Для отдельной проверки выбора исследования выполните `uv run python context_selection_check.py`.

Dependencies pinned в uv.lock и requirements*.txt с hashes. Regenerate: `uv export --frozen --no-dev --format requirements-txt > requirements.txt`, `uv export --frozen --all-groups --format requirements-txt > requirements-test.txt`. CI ставит их с --require-hashes. Gitleaks сканирует Git history с --redact; отчёт не содержит исходных секретов.

## Открытые ограничения

До пилота нужно определить ротацию ключей и очистку таблиц аутентификации. Клиники входят в справочник одного оператора FamilyDent. При первичной настройке QR строится локально в браузере из provisioning URI; ручной ключ доступен как fallback. При обычном входе QR и ключ не показываются. Imaging работает только в local development с отдельной READY/PUBLISHED policy и свежей проверкой assignment/session. Production streaming/deployment не разрешены. Этот этап не делает портал production-ready.

## Данные для ручной проверки

После `seed-demo` выполнить из services/api:

```sh
uv run python -m app.manage seed-studies
```

Команда разрешена только для loopback familydent_dev и существующих активных SYNTHETIC аккаунтов. Добавляет 8 пациентов SYN-DEMO-001…008 и 12 исследований с явными тестовыми подписями. Набор: doctor@example.test видит5 исследований; other@example.test —3; staff видит все12, в том числе2 неназначенных,1 заблокированное и1 с отозванным назначением. У одного пациента есть исследования разных врачей — история по пациенту не расширяет права.

Повторный запуск не создаёт дубли и не восстанавливает отозванные доступы, не меняет existing patients, статусы studies, пароли, TOTP или сессии. Коллизия внутреннего ID прекращает транзакцию без перезаписи. Это metadata REGISTERED/BLOCKED, **не DICOM-файлы**. Для этих записей можно сгенерировать геометрический ZIP и загрузить через новый диалог импорта; готовые снимки не создаются seed-studies автоматически. Никаких migrations/удалений/сбросов для заполнения не требуется.

Актуально18 PostgreSQL tests, включая idempotent seed, разные doctor scopes и сохранность MFA/session/revocations.

Browser E2E декодирует QR в памяти (включая mobile390px), сверяет secret/issuer, входит кодом из QR и проверяет исчезновение QR после настройки и при повторном входе. Изображения enrollment QR не записываются в test artifacts; ошибки browser-check не печатают sensitive aria snapshots.
