# Устройство и проверка Krita Boost

Целевая сборка — [Krita 5.3.5 x64 Portable](https://download.kde.org/stable/krita/5.3.5/krita-x64-5.3.5.zip.mirrorlist), 227826063 байта. Проверенная SHA-256 `9a14d5c6330516d803f8a67c7edde50a49261064ec1e0f8318c75f35dfcf3e50`. В процессе API вернуло 5.3.5 (git 1706bc8). Общий тег KDE [v6.0.5, CMakeLists.txt, строки 131–148](https://invent.kde.org/graphics/krita/-/blob/v6.0.5/CMakeLists.txt#L131) выбирает версию 5.3.5 для Qt5. В Portable используется Qt 5.15.7. Исходные фрагменты для сверки находятся в локальной папке reference. Сборка не использует её во время работы.

## Границы компонентов

- src/kritaboost.desktop сообщает менеджеру ServiceTypes и X-KDE-Library. __init__.py регистрирует DockWidgetFactory с идентификатором KritaBoost. panel.py содержит интерфейс, таймер, подтверждения и QLockFile. Взаимодействие с API Krita идёт в GUI-потоке.
- core.py рассчитывает предложение, проверяет белый список и диапазоны, сохраняет версионный журнал в UTF-8. Операции используют временный файл рядом с целевым, flush, fsync, os.replace. Переходы при применении pending → active, при откате restoring → closed. Незавершённое намерение блокирует следующий профиль. Атомарен файл журнала. У Krita отсутствует общая транзакция на несколько writeSetting. При ошибке откат предлагается пользователю, без автоматического изменения параметров.
- metrics.py использует Win32 GlobalMemoryStatusEx, GetSystemTimes, EnumDisplayDevicesW, GetDiskFreeSpaceExW и строку модели CPU из реестра только для чтения. Нет внешних процессов, телеметрии и фонового сканирования слоёв.
- На диске остаются локальные history-v1.json и test-v1.json. ZIP включает только каталог модуля с четырьмя Python-файлами и дескриптор. Каталог записан явно для get_source_module в штатном импортёре.

## Проверенные параметры

[Krita.cpp, строки 374–384](https://invent.kde.org/graphics/krita/-/blob/v6.0.5/libs/libkis/Krita.cpp#L374) определяет readSetting и writeSetting через KSharedConfig. [kis_image_config.cpp](https://invent.kde.org/graphics/krita/-/blob/v6.0.5/libs/image/kis_image_config.cpp) и [kis_config.cc](https://invent.kde.org/graphics/krita/-/blob/v6.0.5/libs/ui/kis_config.cc) используют пустую группу. [PerformanceTab](https://invent.kde.org/graphics/krita/-/blob/v6.0.5/libs/ui/dialogs/kis_dlg_preferences.cc#L1750) задаёт диапазоны и преобразования.

| Ключ пустой группы | Диапазон или тип | Умолчание | Действие |
|---|---|---|---|
| memoryHardLimitPercent | 1–100%, вещественное | 50 | профиль |
| maxNumberOfThreads | 1…QThread.idealThreadCount() | idealThreadCount | профиль |
| frameRenderingClones | 1…число потоков | max(1, потоки div 2) | только при конфликте |
| calculateAnimationCacheInBackground | bool | true | профиль |
| useAnimationCacheFrameSizeLimit | bool | true | профиль |
| animationCacheFrameSizeLimit | 256–10000 px | 2500 | профиль |
| maxSwapSize | 1–64 ГиБ в UI, хранится в МиБ | 4096 МиБ | чтение |
| swaplocation, animationCacheDir | путь | QDir.tempPath() на Windows | чтение |
| useOnDiskAnimationCacheSwapping | bool | true | чтение |

Ограничение памяти и доля пула вычисляются в kis_image_config.cpp, строки 172–220. Настройки потоков и кадров находятся в строках 570–665. Для calculateAnimationCacheInBackground см. kis_config.cc, строки 2720–2728. Отдельный файл kritadisplayrc, ключ OpenGLRenderer, читается через QSettings в режиме IniFormat, по умолчанию auto. См. kis_config.cc, строка 1027. Плагин в этот файл не пишет. Имена настроек не являются стабильным контрактом. При переносе на другую версию проверьте их заново.

## Метод измерения

[Krita.createDocument](https://invent.kde.org/graphics/krita/-/blob/v6.0.5/libs/libkis/Krita.cpp#L317) создаёт отдельный документ RGBA U8 384×384 без добавления вида. На его растровом слое чередуются две константные заливки через Node.setPixelData. Каждая из четырёх записей серии сопровождается refreshProjection и waitForDone. Одна серия прогрева, затем медиана пяти серий в миллисекундах по perf_counter. Время создания и закрытия исключено. Хранятся отдельные замеры, версия приложения, идентификатор методики и UTC. При менее чем 768 МиБ доступной памяти замер запрещён. Лимит 4 с проверяется между операциями. Длительный вызов C++ нельзя принудительно прервать. В finally снимается флаг изменения и закрывается только созданный тестовый документ. См. [Document.cpp](https://invent.kde.org/graphics/krita/-/blob/v6.0.5/libs/libkis/Document.cpp#L486).

## Фактическая проверка

12 автономных тестов охватывают пределы профилей, пропуск чужих правок, устаревшие подтверждения, ошибку атомарного сохранения, прерванные запись и откат, повреждение журнала, ограничение памяти, закрытие тестового документа и отсутствие доступа к пикселям рабочего документа.

В реальном процессе Portable менеджер Python загрузил панель. При скрытии таймер выключился. Добавлен отдельный пустой контрольный документ 128×96. Проверены анализ, отмена, подтверждение, восстановление и обе кнопки теста. Для испытания writeSetting использовалась группа KritaBoostSmoke вместо рабочих ключей. Изменённый вручную предел 1536 px сохранился после отката. Рабочие ключи остались прежними, контрольный документ остался единственным и активным с тем же флагом модификации. Тестовые конфигурации сохранены отдельно, обработчик теста исключён из поставки. Сравнение исходников с установленной панелью и распакованным официальным импортёром ZIP прошло для всех пяти файлов.

Два замера последнего прогона составили 11,48 и 9,53 мс при одинаковых реальных настройках. Это проверка сценария и естественного разброса. Изменение реальной производительности после применения профиля и перезапуска на пользовательских рисунках не измерялось.
