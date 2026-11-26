# Game Voiceovers

Плагин Decky Loader для установки русских озвучек на Steam Deck. На странице игры в библиотеке он показывает наличие озвучки, студию, версию и доступные варианты. Установленные озвучки можно удалить в меню Decky с восстановлением заменённых файлов.

[Сайт проекта](https://weslyg.github.io/decky-plugin-games-translation/) · [Прогресс](https://weslyg.github.io/decky-plugin-games-translation/progress/)

## Структура

- `main.py` — точка входа Decky Loader.
- `src/backend/` — установка, откат, загрузки и подключение внешнего каталога.
- `src/frontend/` — интерфейс плагина.

## Сборка

```sh
pnpm install --frozen-lockfile
pnpm typecheck
pnpm build
python -m unittest discover -s tests
python tools/build_package.py
```

Для установки озвучек подключите внешний совместимый каталог. Укажите его HTTPS-адрес в настройке `catalogUrl` файла `config.json` плагина или передайте `--catalog-url` упаковщику. Для локального тестирования можно указать путь к своему каталогу и папке с архивами через настройки `catalog` и `archives`. Публичная страница прогресса показывает статусы и служит справочником.

## Скриншоты

- [Озвучка на странице игры](screenshots/05-library-installed.png)
- [Загрузка](screenshots/03-network-install.png)
- [Менеджер озвучек](screenshots/06-installed-manager.png)
