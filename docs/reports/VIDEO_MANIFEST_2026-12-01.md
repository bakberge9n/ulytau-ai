# Видеосценарии Yellow Line Guard

Все шесть файлов полностью декодированы FFmpeg и воспроизведены в Edge. MP4 H.264, 1280 × 720. Публичное кадрирование MEVA сохраняет область наблюдения. Снимки остальных экранов получены на изолированных данных.

Код прогонов основан на `534b77d68fae` с локальными изменениями ветки. Модели для MEVA: YOLO11n, YOLOv9-t LP и CCT XS v2 Global. Публичные главы не используют поток заказчика.

| Ссылка | Режим и источник | Секунды | Проверено | Воспроизведение и ограничение | SHA-256 |
| --- | --- | ---: | --- | --- | --- |
| [Длительная остановка](https://yellow-line-guard-ulytau-demo.baqbergen-7062.chatgpt.site/media/fixed.mp4) | РЕАЛЬНАЯ ЗАПИСЬ · ОБРАБОТКА ФАЙЛА — MEVA G300, открытая камера записи | 24.92 | 2 fixed 120/60, 4 JPEG | replay.py fixed. Номер не читается. кадры обрезаны до зоны | `64de14d9ad6d1d00d58fcf30d72f1ff52c3864516a317247735a4a6975a258bd` |
| [Проезд](https://yellow-line-guard-ulytau-demo.baqbergen-7062.chatgpt.site/media/passing.mp4) | РЕАЛЬНАЯ ЗАПИСЬ · ОБРАБОТКА ФАЙЛА — MEVA G341, 02:30–02:50 | 30.00 | 0 violations, 1 departed, 9.5 sec, 2 JPEG | replay.py passing. На опубликованной копии изменено кадрирование | `aa6be962f50566537ff507533f941b9e60569bae5e428987f8c3248c7e2532bb` |
| [Сбой и восстановление](https://yellow-line-guard-ulytau-demo.baqbergen-7062.chatgpt.site/media/outage.mp4) | ТЕСТОВЫЙ ВИДЕОПОТОК · ЛОКАЛЬНЫЙ СТЕНД — Локальный тестовый MJPEG и Edge | 28.00 | Инцидент 1, перезапуск, закрытие, отдельный инцидент 2 | scripts/check_camera_recovery_live.py. Без CV и внешней отправки | `1461794f40c361d7e16df161bbb7c9c8986486b6ab7c4d3e6070e2bee39e50f0` |
| [Две камеры](https://yellow-line-guard-ulytau-demo.baqbergen-7062.chatgpt.site/media/cameras.mp4) | ПРОГРАММНАЯ СИМУЛЯЦИЯ · ИЗОЛИРОВАННАЯ БАЗА — Изолированные тестовые записи и Edge | 21.00 | 2 фиксации, 1 сводная карточка | scripts/check_fleet_ui.py. Без реальных камер и межкамерного CV | `0f972012c6c230af4c07555676fe3129431b947e4324b9c9b57615d4cf19dd28` |
| [Три роли](https://yellow-line-guard-ulytau-demo.baqbergen-7062.chatgpt.site/media/roles.mp4) | ПРОГРАММНАЯ СИМУЛЯЦИЯ · ИЗОЛИРОВАННАЯ БАЗА — Изолированные роли и Edge | 24.00 | Проверены оператор, проверяющий и администратор | scripts/check_live_ui.py, scripts/check_accounts_ui.py, scripts/check_fleet_ui.py. Испытательные учётные записи | `d7e38587c04a9eacd43f50c6f3c477543b3912559f942bf1b26c2182b3795873` |
| [Обзор](https://yellow-line-guard-ulytau-demo.baqbergen-7062.chatgpt.site/media/overview.mp4) | Монтаж результатов; режим на каждом фрагменте — Предыдущие пять сценариев | 132.92 | Все пять сценариев | Последовательная сборка глав. Не является прямой трансляцией | `2aa96c1e85b56aa0e33949bbb2850daa8a76585251f8157a925433a95d2cedd7` |

Источник MEVA: Kitware / IARPA, [CC BY 4.0](https://mevadata.org/resources/MEVA-data-license.txt). Подписи, кадрирование и сокращение ожидания явно указаны.
