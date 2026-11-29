# Дообучение под номера РК на открытых датасетах

Все датасеты ниже — открытые, с лицензиями, разрешающими бесплатное использование
и дообучение Заказчиком.

## Датасеты

1. **Central Asia vehicle number plate (включает Казахстан)**
   Mendeley Data, DOI `10.17632/4c5z833m6m`.
   Формат KZ: 3 цифры + 3 буквы + регион. Содержит аннотации боксов пластин.

2. **KZ ALPR** — Roboflow Universe (`kz-numberplate-k9plo/kz-alpr`).
   Специфично для Казахстана; экспорт в формат YOLO прямо с Roboflow.

3. **CCPD** — Chinese City Parking Dataset (~250k изображений).
   Для методологии и общего дообучения детектора пластин.

4. **Roboflow license-plate (CC BY 4.0)** — множество наборов детекции пластин.

## Шаги дообучения детектора пластин (YOLO)

```bash
# 1. Экспортировать датасет в формат YOLO (images/ + labels/ + data.yaml)
#    (с Roboflow — кнопка Export → YOLOv8)

# 2. Дообучить
yolo detect train model=yolo11n.pt data=plate_kz.yaml epochs=80 imgsz=640 batch=16

# 3. Валидация
yolo detect val model=runs/detect/train/weights/best.pt data=plate_kz.yaml
```

## Дообучение OCR (fast-plate-ocr)

```bash
# fast-plate-ocr поддерживает fine-tune под алфавит/регион.
# Алфавит РК: ABCEHKMOPTXY + 0-9 (см. backend/app/pipeline/kz_plate.py)
# Обучающие кадры: вырезы пластин + корректные строки (в т.ч. операторские правки
# из таблицы corrections — экспорт через backend/app/learning/retrain.py).
```

## Самообучение в эксплуатации

Операторские правки ГРНЗ копятся в таблице `corrections`. Скрипт
`backend/app/learning/retrain.py` экспортирует их в обучающий формат, смешивает с
открытыми датасетами и запускает дообучение на GPU-сервере Заказчика с безопасным
выкатом (только при приросте метрики). Приоритет отдаётся примерам у границы
уверенности (active learning) — они дают наибольший прирост качества.
```
