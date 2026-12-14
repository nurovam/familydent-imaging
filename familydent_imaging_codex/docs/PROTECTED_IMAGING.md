# Защищённый imaging — локальная проверка

Только synthetic development на Linux. Совместимость с клиническими экспортами Romexis и диагностическая пригодность не подтверждены. Реальные DICOM, NAS, SMTP и production не подключать.

## Запуск

Из корня, существующий infra/local/.env сохранять:

```sh
docker compose -f infra/local/compose.yaml --profile imaging up -d --wait db orthanc ohif viewer
cd services/api
uv sync --frozen
uv run python -m app.manage migrate
uv run python -m app.runtime
```

Отдельные терминалы: из services/api `uv run python -m app.worker`, из apps/web `npm run dev`. Основной портал http://127.0.0.1:5173; просмотрщик http://127.0.0.1:8091. Вход и TOTP прежние. Сервисы dev используют существующую БД и не сбрасывают аккаунты, MFA, сессии или назначения.

Linux host-network adapter нужен лишь для соединения контейнерного Nginx с API, запущенным на host loopback. Все listener привязаны к127.0.0.1: API8100, Orthanc8044, OHIF8092, viewer gateway8091. Orthanc REST без browser-auth доступен локальным процессам разработчика; это **не** допустимая production topology. Не публиковать порты. Production требует private network и API/worker внутри сети без host REST ports. OHIF получает снимки через /api/imaging/dicom-web, не напрямую от Orthanc; cookie передаётся same-host между локальными портами. Использовать именно127.0.0.1, не смешивать localhost. Доступ к медицинским данным каждый раз проверяет backend.

## Ручной сценарий

1. В кабинете сотрудника выберите «Новый пациент». Введите синтетические ФИО «Тестовый Пациент» и дату рождения 15.03.2000. Сохраните анкету, нажмите «Добавить исследование», введите название и выберите CBCT. При повторном визите откройте ту же анкету через «Пациенты» и создайте в ней новое исследование.
2. Выполните `uv run python -m app.synthetic_dicom` из services/api. Команда генерирует восемь геометрических CT-срезов в игнорируемом infra/local/synthetic-upload.zip. Каждый запуск создаёт исследование с новым UID для одного и того же синтетического пациента. Только для прежних демо-анкет из seed-studies можно передать исходный идентификатор, например `--patient-id SYN-DEMO-001`.
3. Сотрудник открывает исследование → «Импорт DICOM» → выбирает ZIP → «Загрузить на проверку». Браузер сверяет контрольные суммы и отправляет части по 4 МиБ. После обрыва снова выберите тот же файл под тем же сотрудником и нажмите «Продолжить загрузку». После последней части worker переводит QUEUED → REVIEW либо FAILED с безопасным кодом.
4. Сверьте анкету, направление, исследование, UID и количество файлов. Если видите «Нужна ручная сверка», дополнительно проверьте принадлежность в исходной системе и отдельно подтвердите эту проверку. При сомнениях нажмите «Отклонить импорт». После сверки отметьте флажок о направлении и нажмите «Подтвердить исследование». Только после этого исследование переходит в READY, а импорт в PUBLISHED.
5. Назначить врачу через существующий диалог. Врач открывает исследование → «Открыть просмотр» либо «Скачать DICOM». ZIP содержит только неизменённые оригиналы, без Romexis Viewer, DICOMDIR и дополнительных документов.
6. Отозвать назначение сотрудником: следующие metadata/frame/HEAD/Range/download запросы закрываются. Данные, уже полученные браузером или сохранённые врачом, отозвать невозможно.

Для проверки ручного сценария запустите из services/api команду `uv run python -m app.synthetic_dicom --manual-review`. Вместо обычного примера используйте infra/local/synthetic-review.zip с восемью геометрическими срезами без PatientID, ФИО и даты рождения. Проверьте, что при одном флажке публикация недоступна, а после двух доступна. Подтверждение сохраняется в аудите и не меняет PatientID анкеты. Подробные [правила сверки](DICOM_CAPACITY.md#сверка-пациента).

## Контракт и защита

- Браузер использует [возобновляемые загрузки](DICOM_CAPACITY.md).
- POST /api/staff/studies/{id}/imports — совместимость со старым клиентом до 32 МиБ, raw body application/dicom или application/zip, origin+CSRF+MFA, роль imaging_staff, один активный импорт на REGISTERED study. Filename не сохраняется и не участвует в пути.
- GET .../{id}/imports — состояния/безопасный error_code/UID/count. Это staff-only, не отдельное право врача на job.
- POST .../{id}/imports/{job}/reject — отказ сотрудника от REVIEW с записью в аудит. Освобождает UID и позволяет повторить импорт. Опубликованные исследования недоступны для этой операции.
- POST .../{id}/imports/{job}/publish {confirmed:true} — точная связь job/study, REVIEW и повторная проверка REGISTERED. Worker не публикует самостоятельно.
- GET /api/doctor/studies/{id}/imaging — только READY+PUBLISHED и действующее явное назначение, membership, clinic, doctor и MFA session. Admin по роли снимков не видит.
- /api/imaging/dicom-web/... — только GET/HEAD whitelist конкретного Study/Series/SOP из опубликованного индекса. Global QIDO, patient-history, WADO-URI, STOW, BulkDataURI и произвольные URLs закрыты. Range здесь намеренно400; resumable поддерживается только для оригиналов.
- /api/doctor/studies/{id}/originals и /instances/{instance}/original — GET/HEAD, SHA256-проверка перед ответом, single-range206/416, ETag/If-Range, no-store. На каждом запросе и между64KiB chunks проверяются свежие права/сессия. При отзыве поток обрывается; audit result aborted. Первоначальная DB-транзакция не удерживается во время скачивания.
- PG job queue переживает перезапуск. Один local worker через advisory lock, отдельный child на job, wall 600 с, CPU 240 с, память 768 МиБ. Crash не создаёт READY; повтор QUEUED возможен без overwrite Orthanc, с byte-exact readback SHA256. Входные ZIP и неиндексированные crash leftovers остаются приватными; автоматического удаления медицинских файлов нет.
- Аудит: import queued/validated/failed/published, imaging open, dicom read, download started/finished плюс текущие auth/assignment события. Ни filenames, parser exception text, payload, credentials, cookie или OTP не логируются.

## Ограничения этапа

Актуальные [профили DICOM, лимиты, восстановление, замеры и проверка Romexis](DICOM_CAPACITY.md). В браузере ZIP до 1 ГиБ и один DICOM до 512 МиБ. Только синтетические данные. Проверка структуры и размеров не подтверждает диагностическую пригодность. Production, NAS и автоматическое удаление выключены.

## Проверки

Из корня перед тестами:

```sh
IMAGING_API_PORT=8101 docker compose -f infra/local/compose.yaml --profile test --profile imaging up -d --wait testdb orthanc ohif viewer
cd services/api
uv run pytest -q
uv run python browser_check.py
uv run python context_selection_check.py
```

Команды последовательны: обе очищают только familydent_test, не familydent_dev. Browser создаёт временный каталог synthetic imports и удаляет только его. Не запускать dev worker с TEST_DATABASE_URL. После теста восстановить dev viewer upstream командой из корня:

```sh
docker compose -f infra/local/compose.yaml --profile imaging up -d viewer
```

Обязательный backend CI запускает реальные PostgreSQL/Orthanc/OHIF и тот же browser scenario; requirements с hashes, снимки только synthetic, retention7days. Старый spike остаётся отдельным regression job. Публикация образов/deployment выключены.

## История проверок

Исходный сценарий PR #5 проверял однокадровый CT, ручную публикацию, OHIF, скачивание, изоляцию и отзыв. Ограничения на форматы, размер и повторные попытки пересмотрены в [следующем этапе](DICOM_CAPACITY.md). Для рабочего запуска по-прежнему нужны изолированная сеть, защита процессов, проверка клинической совместимости, испытания при потере питания, backup/restore и эксплуатационная приёмка. Данные, уже переданные в браузер, отозвать невозможно.
