# Редакция в GitHub Actions, состояние в хранилище

[Конечные сроки и переходы материалов](MATERIAL_LIFECYCLE.md) проверяются только
внутри канонического писателя после CAS; предпросмотр остаётся без записи.

Целевой runtime — GitHub-hosted Actions. Сервер допустим только как хранилище
состояния, без редакционных вычислений. [SSH backend и переключение](ACTIONS_SSH_STORAGE.md)
используют существующую SQLite и тот же workflow; ниже описан backend Google Drive.

Добавлен переносимый адаптер существующей редакции. Facts/utility review, evidence,
source policy, freshness, high-risk owner review и delivery guards не заменяются.
`systemd` не является зависимостью hosted runner. Telegram остаётся интерфейсом
предложки/ревью/доставки; Pages получает только прежнюю публичную проекцию.

## Текущий предел готовности

Канонический указатель содержит закрытые эксплуатационные сведения и квитанции.
Ветка `editorial-state` в публичном репозитории не является закрытым хранилищем.
Перед чтением и каждой записью указателя runtime проверяет через GitHub API,
что именно целевой репозиторий имеет `private=true`; неизвестный статус и ошибка API
блокируют операцию. Bootstrap проверяет это до доступа к Drive и повторяет проверку
до создания ветки и записи состояния. Код не меняет видимость репозитория.
Публичный репозиторий кода может использовать отдельный существующий приватный
репозиторий только для того же CAS-указателя: Actions variable
`EDITORIAL_STATE_REPOSITORY=owner/name` передаётся как `GH_STATE_REPOSITORY`,
а secret `EDITORIAL_STATE_TOKEN` — как `GH_STATE_TOKEN`. Нужен отдельный scoped
PAT/App token с Metadata read и Contents read/write именно к выбранному control
репозиторию. Обычный `GITHUB_TOKEN` репозитория кода не получает эти права автоматически.
Если переменная не задана, сохраняется прежний адрес репозитория кода; если отдельного
секрета нет, workflow использует `github.token`, и отсутствие доступа блокирует запуск.
Никаких репозиториев, секретов или второй БД код не создаёт. Bootstrap создаёт только
ветку состояния в уже инициализированном приватном репозитории от его default branch.
Код исполняется из прежнего `main`, проверка CI относится к репозиторию кода, а Pages
по-прежнему получает только публичный JSON в его `newsroom-data`. State token и имя
control repository не передаются редакционному дочернему процессу.
Исторический preview из Drive не записывает указатель и остаётся отдельным read-only
путём. Проверка API не предотвращает последующую административную смену видимости;
репозиторий с каноническим состоянием должен оставаться приватным.

Облачные URL-кандидаты принимаются через mode=discovery в том же workflow и той же
SQLite; формат и квитанции описаны в [CLOUD_DISCOVERY.md](CLOUD_DISCOVERY.md).
Этот вход не включает runtime и не изменяет условия переключения ниже.

Наличие workflow в main не означает выполненное переключение. Расписание выключено,
пока `ACTIONS_EDITORIAL_ENABLED` не равно `true`; отправка по умолчанию выключена.
Состояние старого сервера, остановка всех писателей и авторизация Drive из Actions
должны быть проверены отдельно. Подключение Google Drive к ChatGPT не передаёт
учётные данные на GitHub runner.

Исторический снимок Drive можно показать на Pages, но `observed_at` берётся из его
проверенного манифеста. Время сборки сайта не делает старую копию актуальной. Нельзя
использовать историческую копию для рабочего переключения или восстановления busy.

## Жизненный цикл

1. Все режимы рабочего процесса используют общую блокировку задания
   `canonical-editorial-state`, `cancel-in-progress: false`. На уровне запуска
   цепочка `auto`, выпуск сводки и предпросмотр сводки ждут в отдельных группах.
   Повторный `auto` не вытесняет ожидающую сводку или её предпросмотр. Нет PR/push-триггеров редакции.
   Пауза перед повтором выполняется в `editorial-retry.yml` вне очереди записи.
   Новая заявка на повтор заменяет предыдущую паузу. Для успеха пауза две минуты,
   для ошибки десять минут. При обновлении `main` старый таймер завершается.
   Актуальную версию запускают успешный CI и плановые слоты.
2. Перед открытием хранилища workflow требует актуальный main и успешный push CI
   на точном SHA. Если версия сменилась в очереди или CI ещё идёт, отдельное
   задание ждёт проверку текущего main до шести минут вне очереди записи.
   Для режимов `auto`, `editorial`, `intake` и `digest` оно один раз ставит
   прежний режим в очередь, если на этом SHA он ещё не запланирован через
   `workflow_dispatch`. Провал CI останавливает запуск. При прерывании после
   начала записи действует восстановление из контрольной точки.
3. `editorial-state/state/current.json` в выбранном приватном control repository —
   единственный канонический указатель: поколение,
   checksum/размер/версия SQLite, Drive file ID, состояние ready/busy и retry budget intake.
   Код из ветки данных никогда не исполняется. Отсутствие указателя — ошибка.
4. Runner скачивает указанный файл, проверяет SHA256, размер, SQLite schema/integrity
   существующим restore. Новая пустая БД не создаётся, миграций нет.
5. До любых Telegram-операций Contents API с ожидаемым blob SHA сохраняет busy.
   Конфликт останавливает проигравший процесс до побочных эффектов. Busy не истекает.
6. Запускается прежний server_runtime или переносимый intake_batch. Внешние статусы
   sending/uncertain/sent и Telegram offsets остаются в той же SQLite. Retry budget
   intake сохраняется отдельно в указателе; он не сбрасывается между runner-ами.
7. После завершения создаётся проверенный SQLite backup. Изменённая копия загружается
   новым файлом в закрытую папку Drive; полное скачивание подтверждает SHA256. Если байты
   не изменились, прежний immutable файл используется снова. Старые копии не удаляются.
8. Готовится публичная проекция. Intake-only обновление сохраняет последний редакционный
   отчёт/модели; новый submissions-only прогон заменяет его своим наблюдением.
9. Только после подтверждения Drive CAS меняет busy → ready с новым указателем.
   До успешного ready CAS проекция находится только в приватном рабочем каталоге,
   вне `_site`; после CAS она атомарно устанавливается в публичный каталог.
   Даже принудительная остановка до CAS не оставляет публикуемый JSON новой очереди.
10. Санитизированный JSON сохраняется в newsroom-data и размещается в том же Actions
    workflow. Обычного GITHUB_TOKEN достаточно: не требуется запускать push-workflow
    от собственного push. Ошибка Pages не запускает редакцию повторно. Отдельный
    Newsroom Pages может перечитать последний снимок без редакционного прогона.

## Обновление Python-зависимостей

CI, редакция и проверка источников используют `.github/actions/install-python`.
Он устанавливает инструменты сборки и зависимости из `requirements/*.lock` с
`--require-hashes`. CI использует профиль `dev`, рабочие запуски и Docker — `runtime`.
Оба профиля содержат одни и те же версии общих пакетов. Проект и исходные архивы
собираются установленным набором инструментов, без изолированной установки
других версий. Кэш pip привязан к lock-файлам.

Изменяйте диапазоны в `pyproject.toml` и `requirements/build.in` отдельным PR.
Сгенерируйте все три файла командой `python scripts/lock_python.py` с `uv` в `PATH`.
Для планового обновления в пределах диапазонов добавьте `--upgrade`. Сначала
генерируется рабочий профиль, затем тестовый профиль использует его версии как
ограничения. Проверьте diff, GitHub CI, сборку Docker и рабочий `preview`. Для
локальной проверки через чистое окружение выполните `python scripts/install_python.py dev`.

## Однократное переключение

Job имеет `actions: read` для проверки CI на точном main. После обычного завершения
и ошибки runtime отдельный `last_attempt` отражает outcome, режим, время и ссылку
на Actions run. Без подтверждённого checkpoint используется только прежняя публичная
проекция из `newsroom-data` или реестр без данных; рабочая SQLite не читается этим
fallback и busy не снимается. При отмене job, потере runner или недоступности
GitHub/Pages обновление витрины не гарантировано.

Это эксплуатационная операция над текущим писателем, не результат merge:

- Отключить **и запретить повторное включение** старых editorial/intake services/timers
  и deploy service/timer. Deploy watcher способен снова включить редакционные таймеры.
  Не убивать активную отправку: сначала дождаться завершения процессов и освобождения lock.
- Отключить внешние ChatGPT-процессы, меняющие ту же очередь/получающие updates.
- После остановки создать финальную проверенную пару SQLite/manifest и сохранить её
  в Drive; манифест дополнить фактическим `drive_file_id`. Перенести также существующий
  `intake-batch-state.json`. Убедиться, что offsets/квитанции не отстают от Telegram.
- Установить отдельную авторизацию для runner. `DRIVE_CREDENTIALS_JSON` — секрет Actions
  с Google ADC JSON, для личного My Drive обычно `authorized_user` с OAuth refresh token.
  Допустимы ADC/WIF при корректной настройке. Авторизация должна разрешать чтение финальной
  копии и запись в выбранную закрытую папку; код запрашивает `drive.file`.
  Для новой OAuth app этот scope может не давать доступа к старым файлам: доступ к конкретным
  файлам/папке нужно предоставить этой app. Service account не получает доступ к личной папке
  автоматически; не предполагать наличие quota/shared-drive/delegation. Секреты не коммитить.
- Подготовить переменные Actions: `DRIVE_STATE_FOLDER_ID`, `GEMINI_MODEL`,
  `EDITORIAL_OWNER_USER_ID`, `EDITORIAL_OWNER_CHAT_ID`; секреты `GEMINI_API_KEY`,
  `TELEGRAM_BOT_TOKEN` и при включённом Jev `TYPESAFE_API_KEY`. Существующие production
  секреты автоматически не создаются/не изменяются.
- Необязательная переменная `GEMINI_MODEL_SELECTION` задаёт модель для сравнения
  пачки (`batch_preselect`) и оценки одной новости (`rank`). Извлечение утверждений,
  проверка фактов и аудит отказов остаются на `GEMINI_MODEL`. Выбор модели резерва GPT
  не меняется. Для черновика и правок служит `GEMINI_MODEL_DRAFT`, для двух
  независимых ревью — `GEMINI_MODEL_REVIEW`. Пустые значения означают
  `GEMINI_MODEL` для всех ролей, ключ кэша подготовки тогда не меняется. Модель каждого
  вызова пишется в `ai-calls.jsonl`. Смена модели меняет стоимость вызовов и решается
  владельцем.
- В доверенной среде с ADC и GitHub Contents write выполнить однократный bootstrap:

```sh
python -m relocant_media.ops.actions_bootstrap \
  --final-manifest /secure/final-manifest.json \
  --intake-state /secure/intake-batch-state.json \
  --work /secure/new-cutover-check \
  --confirm-all-former-writers-fenced
```

`GH_STATE_REPOSITORY` выбирает тот же приватный control repository, что настроен
в Actions; `GH_STATE_TOKEN` берётся из защищённого окружения и имеет доступ именно к нему.
Bootstrap требует копию не старше
часа, проверяет восстановление и никогда не перезаписывает существующее состояние.
Флаг — явное подтверждение фактически выполненного fencing, а не его замена.
Bootstrap не включает расписание и не вызывает Telegram.

- Для проверки авторизации до cutover можно задать `DRIVE_PREVIEW_MANIFEST_ID` —
  точный ID исторического JSON-манифеста в Drive, содержащего `drive_database_file_id`.
  Ручной mode=preview проверит checksum/restore и покажет прежнее время наблюдения,
  не создавая каноническую очередь и не вызывая Telegram. После bootstrap переменную
  удалить: mode=preview будет читать канонический указатель.
- Запустить `Editorial Actions` вручную с mode=preview: это только чтение/проекция.
- После подтверждённого cutover установить `ACTIONS_CUTOVER_CONFIRMED=true` и
  `ACTIONS_EDITORIAL_ENABLED=true`. `ACTIONS_SEND_ENABLED`,
  `ACTIONS_PRIVATE_INTAKE_ENABLED`, `ACTIONS_PRIVATE_FEEDBACK_ENABLED`,
  `ACTIONS_OWNER_REVIEW_ENABLED` включаются явно согласно прежним настройкам.
  В инженерной проверке не включать реальную отправку.

Расписания: editorial каждый час в :17 UTC; intake примерно каждые пять минут.
Пятиминутная сетка пропускает :17, чтобы не ставить оба режима на одну минуту.
Цель — давать возможность выпустить полезный проверенный материал примерно каждые
1–2 часа при наличии кандидатов. Это частота попыток, не квота на публикации:
source/freshness/dedup/high-risk и оба ревью остаются обязательными.
За основной проход по-прежнему готовятся максимум два новых события; доставка
ограничена двумя постами. Все режимы используют единственного канонического писателя,
поэтому долгий проход или ожидание intake может отложить следующий запуск.
Изменение cron не включает runtime, отправку или второй серверный контур.
GitHub cron не гарантирует точный момент запуска. Сохраняется ограничение нагрузки
существующего цикла; расходы Actions и рост Drive нужно наблюдать после включения.

## Сбой и восстановление

При раннем сбое до создания каталога цикла Actions извлекает из JSON-отчёта
дочернего процесса только status, error_type, error_site и backup_error_type.
Обрабатывается хвост не более 64 КиБ; полный stdout хранится во временном закрытом
файле только на время процесса и удаляется при завершении. Произвольный текст,
сообщения исключений и stderr не публикуются. Отсутствие координат не означает
успешный проход: код завершения остаётся обязательным показателем.

Busy после timeout/cancel/сбоя загрузки/конфликта нельзя автоматически снимать.
Следующий запуск прекращается до Telegram. Повтор запуска того же workflow также
блокируется. Любой неизвестный исход доставки остаётся неопределённым.

Не сбрасывать busy в ready на старую копию и не использовать bootstrap для recovery:
между старой копией и аварией Telegram мог принять публикации, ответы и getUpdates.
Нужно сверить отправки/DM/callbacks и подтверждённые offsets; восстановить более новое
проверенное состояние либо явно пометить неопределённые операции, сохранив audit trail.
При полной потере runner локальные данные могут быть недоступны; блокировка сохраняет
безопасность, но не обещает автоматического восстановления/непрерывной работы.

SQLite/сырые логи/private intake/credentials никогда не входят в Pages artifacts.
Actions загружает только `_site`. Не удалять старый сервер до подтверждённого переноса;
при rollback нельзя включать его старую базу параллельно новой.

## Проверенные API

- [Drive binary download](https://developers.google.com/workspace/drive/api/guides/manage-downloads)
- [Drive multipart upload](https://developers.google.com/workspace/drive/api/guides/manage-uploads)
- [GitHub Contents SHA precondition](https://docs.github.com/en/rest/repos/contents#create-or-update-file-contents)
- [GITHUB_TOKEN event behavior](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow)


## Диагностика частичного прохода

В полном проходе поле `editorial_cycle_observation.source_counts` разделяет
ошибки ленты и отдельных страниц. Для СМИ `articles` считает все полученные
статьи, включая уже известные, `deferred` показывает отсев по актуальности,
`article_errors` отражает ошибки отдельных страниц, а `media_failed` означает
сбой при обработке источника. В сборщике `venue_feed` счётчик `beyond_limit`
показывает количество разных ссылок, оставшихся за пределами первых 20.
Они могут повторяться между проходами. Число новых поступлений проверяется
отдельно по сохранённым материалам.

Для городских списков ошибка извлечения (`invalid_article`) или ответ 404
либо 410 (`removed_article`) оставляет соседние карточки доступными.
Ошибки всего списка, включая ограничение частоты и ошибки сервера, учитываются
в `list_failed`. В открытый журнал попадают только имена из реестра и числа.
Проходы приёма обращений и дополнительного разбора не опрашивают ленты.

`last_cycle.processing_error_count` и `fallback_required` сохраняются в публичной
проекции и каноническом указателе. Отсутствующие значения остаются `null`, а не
превращаются в отсутствие ошибок. `PRIMARY_PARTIAL` с ненулевым счётчиком требует
разбора. Закрытый отчёт `processing_errors` дополнительно хранит только basename
файла и номер строки `error_site`, без текста исключения, полного пути или locals.


## Живая перепроверка RTS

Для `media_rts` RSS служит обнаружению; полный текст всегда перечитывается со
страницы из `#story-text` вместе с лидом `.storyMainLead`. Исходное время берётся
только из первой даты/времени `.storyInfo .storyDate` в `Europe/Belgrade`.
Время после стрелки обозначает обновление и не заменяет публикацию; отсутствующая
или некорректная исходная дата блокирует извлечение, даже при наличии даты RSS.
Это сохраняет одинаковый evidence при сборе и живой перепроверке после исчезновения
статьи из RSS. Две независимые проверки и остальные guards не изменены.
Структура покрыта синтетической HTML-фикстурой; это не подтверждение успешного
production-прохода после установки исправления.

## Gemini deadlines

HTTP requests allow 300 seconds, without SDK retries. The isolated subprocess
has a 330-second hard limit, including 30 seconds for startup and cleanup.
Shorter explicit subprocess deadlines also bound HTTP. The validator permits
at most 330 seconds. The whole worker budget remains 4100 seconds within the
85-minute Actions job: not every call is guaranteed its full five minutes.
Batch sizes, scheduling and cycle retries are unchanged.

The Interactions API additionally receives numeric `create(timeout=300)` so its
automatic continuation hops share a single SDK call budget; client HTTP timeout
alone only limits each hop. Only status=completed is accepted as a structured
result. The 330-second subprocess deadline remains the final kill boundary.
This fixes missing SDK-level bounds; it does not establish why the remote model
needed continuation or where a previously killed request was waiting.

## Owner-review timeout containment

The whole owner-review child remains bounded by 900 seconds, independently of
the per-call Gemini deadline. Preparation may review up to five packages with
multiple model calls; a timeout does not identify a single hung model request.
Timeout/interrupt kills and reaps the complete child process group on Linux
before intake can snapshot. Only fixed prepare/actions/queue phase names are
retained from private diagnostics; prompts and raw stderr are never projected.
These phase markers localize future failures, not historical ones. The batch
budget still needs live operational assessment; no timeout increase is introduced.

## Independent SDK watchdog

The numeric Interactions budget only checks continuation boundaries and supplies
HTTPX timeouts to the current hop. HTTPX read timeouts measure inactivity, not
total elapsed request time. A Linux worker now arms ITIMER_REAL for the SDK
initialization/call budget independently of those SDK checks. The 330-second
parent kill remains a final boundary, including import/close failures. Fixed
import_sdk/initialize_client/sdk_call/close_client markers identify the phase
of future failures without exposing SDK stderr, prompts or credentials.
Historical external kills have no saved inner phase and cannot be attributed
to HTTP, model inference, continuation, or client cleanup from elapsed time alone.

## Transport phase coordinates

HTTPX request hooks attach an HTTP-core trace callback to the same client used
by Interactions. The callback reads only the event name and emits fixed phases:
http_request, http_connect, http_tls, http_send, http_wait_headers,
http_read_body, http_body_received. Trace info, URLs, headers, bodies, exceptions
and timing payloads are never inspected or emitted. Both canonical projection
filters use the same fixed phase allowlist as the worker. An offline real-SDK
MockTransport test forbids socket connections and verifies this route.
A phase localizes the last observed transport event, not the remote reason for
a slow response. Existing sdk_call failures cannot be retroactively subdivided.

## Interactions retry normalization defect

In google-genai 2.34.0 the parent client normalizes attempts=0 to one attempt,
then the Interactions bridge interprets that value as one retry. An offline
429/503 response with Retry-After:600 therefore enters a 600-second sleep after
reading the HTTP body. This mechanism is reproduced with MockTransport and an
intercepted sleep; it does not prove historical responses had those statuses.
The worker response hook now rejects HTTP errors before SDK retry handling,
using a content-free exception and fixed http_error_429/4xx/5xx phases. No
response body, headers, Retry-After value or URL is logged. Successful HTTP
responses and continuation behavior are untouched. This enforces the intended
single-attempt failure policy without changing watchdogs or scheduling.

На уровне редакционного разбора для первой попытки `claims` разрешено
использовать существующее место исправления цитат при быстром временном сбое.
Встроенные повторы SDK выключены. Дочерний процесс передаёт только логический
признак допустимости повтора. Наличие `Retry-After` или `Retry-After-Ms`
исключает повтор независимо от значения. Правила проверки журнала и продолжения
очереди приведены в [аудите покрытия](DAILY_COVERAGE_AUDIT.md).

При отдельной проверке восстановления Gemini тот же признак позволяет
один раз повторить быстрое неудачное сравнение группы. Для ответа с ошибкой
формата также разрешён один повтор. В сумме не более двух вызовов сравнения
внутри одного прохода. Ограничения квоты и проверка результата сохраняются.

## Quota evidence and local cooldown

HTTP 429 alone does not establish RPM, input TPM, RPD, tier or an exact project
limit. Read at most 32 KiB of the existing 429 response, with a two-second Linux
diagnostic deadline; this never creates a new request. Retain only structured
QuotaFailure metric/value/period and RetryInfo or numeric Retry-After seconds.
Error message, project IDs, dimensions, quota IDs, headers and body text are
discarded. Unknown limits remain absent, including when parsing fails. Apply
the same sanitizer before private worker transfer and AI records. Quota reports
are retained only in last_quota_observation in the private pointer, with run/time
attribution; the public projection deliberately excludes quota details.

An explicit positive server retry delay blocks additional requests from that
provider instance until its monotonic deadline. It does not sleep, reset a
retry budget, persist state, alter a schedule, switch keys/models or modify
billing. Without a server delay no cooldown duration is invented. Other
runners are not coordinated: cross-cycle cooldown would require a separate
reviewed canonical-state design. Actual project limits still require server
evidence or authorized inspection of that project in Google AI Studio.

Local blocks use phase=quota_cooldown and GeminiQuotaCooldown, so they cannot
be counted as newly observed HTTP429 responses. Their quota coordinates refer
to the previously received server response, not a fresh request.


### Snapshot capacity preflight

Drive and SSH transfers are limited to 256 MiB. With the matching SSH helper,
SQLite snapshots approaching that limit are stored losslessly in gzip-v1. The
manifest records the exact size and SHA-256 of both representations. Restore and
recovery validate the decoded SQLite database before using it. The same capacity
rules apply to the ordinary worker and confirmed text corrections.

The writer switches to compression at 224 MiB. Before claiming `busy`, it checks
16 MiB of headroom against both the encoded 256 MiB limit and the decoded 1 GiB
limit. Legacy endpoints and the Drive backend use the existing raw 256 MiB limit.
The SSH helper protects compressed snapshots in the same cleanup and recovery
rules as legacy SQLite files.


### Private SSH recovery checkpoint

Before transferring the final SQLite snapshot, the SSH runtime uploads and reads
back an immutable JSON recovery envelope whose snapshot ID is derived from the
local bytes. The Actions log contains only
`recovery_checkpoint_sha256`; the private blob contains the exact busy CAS digest,
snapshot manifest, known child exit code and intake retry budget. SQLite and this
envelope must never be uploaded as public GitHub artifacts (this repository is public).
The watchdog confirms the referenced snapshot and its SQLite integrity before using
the checkpoint. The checkpoint alone is insufficient to release the writer.
Projection failure now commits verified runtime state and fails the projection without
leaving busy solely because rendering failed. A failed final CAS remains fail-closed.

Recovery is explicit, never based on marker age. Fence every writer, fetch the current
pointer, recovery envelope digest from the failed run log, and referenced SQLite blob
using existing storage access. Run `python -m relocant_media.ops.recovery_checkpoint`
with `--checkpoint`, `--busy-state`, `--snapshot`, a new `--output` directory, and
`--writers-fenced` only after independently verifying fencing. It checks the exact
pointer digest, run/attempt identity, nonnegative known child exit, retry budget and
restored SQLite integrity/schema/foreign keys. Review `request.json` and `audit.json`.
The tool does not apply changes or contact Telegram. Re-read the pointer immediately
before submitting the generated single-shot `write_state` request to the helper;
verify pointer and snapshot readback afterwards. Never retry an uncertain CAS blindly.

This checkpoint covers a lost upload response after persistence and final CAS
or projection failures. The hosted runner reuses authenticated SSH connections
and backs off for transient connection failures before retrying immutable operations.
A missing snapshot, hard kill before the checkpoint or unknown child exit still
requires reconciliation.

For an interrupted SSH run that logged a checkpoint digest, dispatch
`editorial-actions.yml` on CI-green main with `mode=recovery`,
`recovery_run_id=<interrupted run>` and `recovery_checkpoint=<logged SHA256>`.
The recovery job holds the canonical writer concurrency group, verifies the
interrupted main run is stopped and matches the current busy attempt, validates the
saved SQLite and uses a single CAS followed by readback. The private checkpoint and
database stay on the runner and storage. Dispatch an editorial cycle separately
after recovery succeeds. The Actions log includes a limited decision summary
from the committed snapshot to help verify publication and formatting.
The ephemeral runner cannot guarantee retention during a total storage outage.
A second independently authorized private storage destination would be needed for
that guarantee. Existing historical attempts cannot acquire missing receipts from
this change. Explicit owner acceptance of duplicate risk permits an audited rollback,
but does not justify invented delivery receipts or guessed child exit codes.

### Монитор редакции

`Editorial Watchdog` запускается отдельно от редакционной очереди примерно раз в
10 минут. Он сообщает в личный чат владельца об ошибке SSH, остановившемся запуске
или отсутствии сохранённого редакционного цикла больше часа. Он отправляет одно
уведомление при смене состояния и сообщение после восстановления. Если GitHub
удалит кэш уведомлений, при продолжающемся инциденте сообщение может повториться.

Автовосстановление использует только проверенный снимок остановившегося запуска.
Монитор получает контрольную запись из журнала конкретной попытки, проверяет
снимок, сохраняет состояние одной атомарной записью и проверяет его повторным
чтением. Если контрольной записи нет или проверки не пройдены, очередь ждёт
ручного разбора. Для проверки доступа запустите `Editorial Watchdog` с
`dry_run=true`. Такой запуск читает состояние и журнал, пропускает запись в
очередь и отправку уведомлений.
