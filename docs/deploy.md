# Перенос на сервер

Схема: сервис стоит на VPS **в РФ**, поэтому сайт открывается из России без VPN. Запросы к API WB идут
напрямую. Запросы к ИИ (OpenRouter → Claude) из РФ не проходят, поэтому они идут через **сервер-посредник за
границей**: сервис держит до него SSH-туннель (контейнер `tunnel`). На посреднике ничего ставить не нужно,
достаточно SSH-доступа по ключу. Подойдёт самый дешёвый VPS в Европе, Казахстане и т. п.

```
браузер (РФ) ──HTTPS──► VPS в РФ: caddy → app ──► API WB (напрямую)
                                        └──SOCKS5──► tunnel ──SSH──► посредник ──► openrouter.ai
```

Если VPS, наоборот, за границей, туннель для ИИ не нужен (`LLM_PROXY` пустой). Но тогда сайт может плохо
открываться из РФ, а WB может отвечать 403 — для этого есть `WB_PROXY`.

## 1. Подготовить сервер (один раз)

```bash
ssh root@IP_СЕРВЕРА
curl -fsSL https://get.docker.com | sh          # Docker и docker compose
git clone https://github.com/goncharovanton-pixel/wb-ads-ai.git && cd wb-ads-ai
git checkout claude/youthful-hypatia-b7eca3     # или main после слияния
```

Репозиторий закрытый: для `git clone` нужен токен GitHub или deploy key. Можно и проще — скопировать папку
проекта с Mac: `scp -r ~/путь/к/wb-ads-ai root@IP_СЕРВЕРА:~/`.

## 2. Перенести базу и настройки с Mac

В базе лежат токен WB (зашифрован), себестоимость, налоги и история. **SECRET_KEY должен быть тот же, что на
Mac**, иначе сохранённый токен WB не расшифруется: тогда придётся ввести его заново в «Настройках».

На Mac, в папке проекта (сначала остановите сервис на Mac, чтобы оба не работали с одним кабинетом):

```bash
scp .env root@IP_СЕРВЕРА:~/wb-ads-ai/.env
ssh root@IP_СЕРВЕРА mkdir -p wb-ads-ai/data
scp wbads.db root@IP_СЕРВЕРА:~/wb-ads-ai/data/wbads.db
```

На сервере допишите в `.env` блок «сервер» из `.env.example` (домен, посредник).

## 3. Домен и HTTPS

Заведите домен (или поддомен) и A-запись на IP сервера, затем в `.env` укажите `SITE_ADDRESS=ads.ваш-домен.ru`.
Caddy сам получит сертификат. Без домена: `SITE_ADDRESS=:80` — сайт откроется по `http://IP`, но пароль будет
передаваться открытым текстом.

## 4. Посредник для ИИ

На сервере создайте ключ и положите его на посредник:

```bash
ssh-keygen -t ed25519 -N "" -f deploy/tunnel/key
ssh-copy-id -i deploy/tunnel/key.pub root@IP_ПОСРЕДНИКА
```

В `.env`:

```
PROXY_HOST=IP_ПОСРЕДНИКА
PROXY_USER=root
LLM_PROXY=socks5://tunnel:1080
```

## 5. Запуск

```bash
docker compose --profile tunnel up -d --build    # без посредника: docker compose up -d --build
docker compose logs -f app                        # ошибки запуска
docker compose logs tunnel                        # «Туннель до …» и тишина — туннель работает
```

Проверка посредника: в панели «ИИ-менеджер» задайте вопрос. Если посредник не отвечает, ошибка так и скажет.

Проверка WB с сервера: `docker compose exec app python -m app.check`.

Проверка черновиков поставок (создаёт черновик на 1 шт. и сразу удаляет; с `--keep` — оставляет, чтобы
посмотреть в кабинете): `docker compose exec app python -m app.supply_test`.

## Обновление версии

```bash
cd wb-ads-ai && git pull && docker compose --profile tunnel up -d --build
```

Копия базы делается при каждом запуске и раз в сутки в `data/backups/` (хранится 14 дней). Время от времени
забирайте копию к себе: `scp root@IP_СЕРВЕРА:~/wb-ads-ai/data/backups/* .`
